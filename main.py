"""批量下载 CNU(cnu.cc)收藏夹中的作品图片。

流程:用 Playwright 打开网站并复用 Cookie(失效时引导微信扫码),遍历收藏列表
分页,进入每个作品页读取内嵌的图片 JSON,再通过 aiohttp 并发下载到本地目录。

用法示例:
    python main.py                                   # 默认保存到 ./CNU_Download
    python main.py --download-dir ~/Pictures/CNU     # 自定义保存目录
    python main.py --concurrency 8                   # 提高单作品内下载并发数
    python main.py --dry-run                         # 仅预览收藏列表,不下载图片
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlparse

import aiohttp
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)
from rich.console import Console
from rich.logging import RichHandler
from rich.markup import escape
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.table import Table

logger = logging.getLogger("cnu")
console = Console()

# --------------------------------------------------------------------------- #
# 常量与配置
# --------------------------------------------------------------------------- #

SITE_BASE = "http://www.cnu.cc/"
MAIN_PAGE = "http://cnu.cc"
WECHAT_LOGIN_URL = "http://www.cnu.cc/auth/wechat-login/%7BisLogin%7D"
FAVORITES_URL = SITE_BASE + "users/favorites?page={page}"
IMG_OSS_BASE = "http://imgoss.cnu.cc"

COOKIE_FILE = Path("auth_storage.json")        # 登录态缓存,首次扫码成功后自动生成
DEFAULT_DOWNLOAD_DIR = Path("./CNU_Download")  # 默认图片保存目录

USER_NAV_SELECTOR = "#userNav"                 # 登录后才会出现的元素
LOGIN_CHECK_TIMEOUT_MS = 10_000                # Cookie 有效性检查等待时间
QR_SCAN_TIMEOUT_MS = 120_000                   # 扫码登录最长等待时间
CONTENT_TIMEOUT_MS = 10_000                    # 页面元素等待时间

DOWNLOAD_RETRIES = 3                           # 单张图片下载重试次数
HTTP_TOTAL_TIMEOUT_S = 300                     # aiohttp 整体超时(秒)
HTTP_CONNECT_TIMEOUT_S = 15                    # aiohttp 连接超时(秒)

_ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_KNOWN_IMAGE_EXT = re.compile(r"\.[a-z0-9]{1,5}", re.IGNORECASE)


class ImageDownloadError(Exception):
    """图片下载失败(HTTP 状态异常或空响应)。"""


@dataclass(frozen=True)
class Post:
    """收藏列表中的单个作品条目。"""

    title: str
    url: str


@dataclass
class Stats:
    """一次运行的下载统计。"""

    posts_total: int = 0
    posts_failed: int = 0
    images_downloaded: int = 0
    images_skipped: int = 0
    images_failed: int = 0
    failed_posts: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

def sanitize_dirname(name: str, max_length: int = 80) -> str:
    """把作品标题转换为安全的目录名,非法字符一律替换为下划线。"""
    cleaned = _ILLEGAL_FILENAME_CHARS.sub("_", (name or "").strip())
    return cleaned[:max_length].rstrip(" .") or "untitled"


def build_img_url(img_path: str) -> str:
    """根据 imgs_json 中的相对路径拼接 OSS 原图 URL。"""
    return f"{IMG_OSS_BASE}/{img_path.lstrip('/')}?x-oss-process=style/content"


def image_extension(img_path: str) -> str:
    """提取文件扩展名(忽略查询参数),无法识别时回退为 .jpg。"""
    suffix = Path(urlparse(img_path).path).suffix.lower()
    return suffix if _KNOWN_IMAGE_EXT.fullmatch(suffix) else ".jpg"


def truncate(text: str, width: int = 24) -> str:
    """截断过长文本用于进度条展示(标题等用户内容需先经 escape 处理)。"""
    return text if len(text) <= width else text[: width - 1] + "…"


def create_http_session() -> aiohttp.ClientSession:
    """创建下载专用的 HTTP 会话,整个运行期间复用(连接复用,优于每作品新建)。"""
    timeout = aiohttp.ClientTimeout(
        total=HTTP_TOTAL_TIMEOUT_S, connect=HTTP_CONNECT_TIMEOUT_S
    )
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Referer": SITE_BASE,
    }
    return aiohttp.ClientSession(timeout=timeout, headers=headers)


# --------------------------------------------------------------------------- #
# 登录
# --------------------------------------------------------------------------- #

async def _wait_logged_in(page: Page, timeout_ms: int) -> bool:
    try:
        await page.wait_for_selector(
            USER_NAV_SELECTOR, timeout=timeout_ms, state="visible"
        )
        return True
    except PlaywrightTimeoutError:
        return False


async def open_context(browser: Browser) -> BrowserContext:
    """创建浏览器上下文,存在已保存的 Cookie 时自动复用。"""
    if COOKIE_FILE.exists():
        logger.info("已加载保存的 Cookie 登录状态")
        return await browser.new_context(
            locale="zh-CN", storage_state=str(COOKIE_FILE)
        )

    logger.info("未找到 Cookie,需要扫码登录(浏览器窗口将保持可见)")
    return await browser.new_context(locale="zh-CN")


async def ensure_login(context: BrowserContext, page: Page) -> bool:
    """校验登录态;无效时引导扫码(终端显示剩余时间倒计时),成功后持久化新 Cookie。"""
    await page.goto(MAIN_PAGE, wait_until="domcontentloaded")

    with console.status("[cyan]正在检查登录状态…[/]"):
        logged_in = await _wait_logged_in(page, LOGIN_CHECK_TIMEOUT_MS)

    if logged_in:
        logger.info("已登录(Cookie 有效)")
        return True

    logger.warning("Cookie 无效或未登录,进入扫码登录流程")
    await page.goto(WECHAT_LOGIN_URL, wait_until="domcontentloaded")
    console.print("[bold yellow]请在弹出的浏览器窗口中使用微信扫码[/]")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + QR_SCAN_TIMEOUT_MS / 1000
    logged_in = False
    with console.status("[cyan]等待扫码…[/]") as status:
        while not logged_in:
            remaining_ms = int((deadline - loop.time()) * 1000)
            if remaining_ms <= 0:
                break
            status.update(f"[cyan]等待扫码…(剩余 {remaining_ms // 1000}s)[/]")
            logged_in = await _wait_logged_in(page, min(remaining_ms, 1_000))

    if not logged_in:
        logger.error("登录超时,未能完成扫码")
        return False

    logger.info("登录成功,保存 Cookie..")
    await context.storage_state(path=str(COOKIE_FILE))
    return True


# --------------------------------------------------------------------------- #
# 收藏列表抓取
# --------------------------------------------------------------------------- #

_POSTS_JS = """() => Array.from(
    document.querySelectorAll('.work-thumbnail a.thumbnail'),
    (a) => ({
        title: (a.querySelector('.title')?.textContent ?? '').trim(),
        href: a.getAttribute('href') ?? '',
    }),
)"""

_MAX_PAGE_JS = """() => {
    const pages = Array.from(document.querySelectorAll('.pagination a[href*="page="]'))
        .map((a) => {
            try { return Number(new URL(a.href).searchParams.get('page')); }
            catch { return NaN; }
        })
        .filter(Number.isFinite);
    return pages.length ? Math.max(...pages) : 1;
}"""


async def extract_posts(page: Page) -> list[Post]:
    """一次性提取当前页全部作品链接(单次 DOM 往返,替代逐项查询)。"""
    try:
        await page.wait_for_selector(".work-thumbnail", timeout=CONTENT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        logger.warning("本页未发现收藏作品,跳过")
        return []

    raw_items = await page.evaluate(_POSTS_JS)
    posts: list[Post] = []
    for item in raw_items:
        href = (item.get("href") or "").strip()
        if not href or href == "#":
            continue
        title = (item.get("title") or "").strip() or "(无标题)"
        posts.append(Post(title=title, url=urljoin(SITE_BASE, href)))

    logger.debug("本页共有 %d 个收藏作品", len(posts))
    return posts


async def get_total_pages(page: Page) -> int:
    """从分页控件解析最大页码(取所有 ?page= 链接的最大值,不依赖 li 数量启发式)。"""
    try:
        await page.wait_for_selector("ul.pagination", timeout=CONTENT_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        logger.warning("未找到分页控件,按单页处理")
        return 1

    total = int(await page.evaluate(_MAX_PAGE_JS))
    return max(total, 1)


# --------------------------------------------------------------------------- #
# 图片下载
# --------------------------------------------------------------------------- #

_IMGS_JSON_JS = "document.getElementById('imgs_json')?.innerText ?? null"


async def fetch_post_images(page: Page, post_url: str) -> list[str]:
    """打开作品页并返回原图相对路径列表;无数据时返回空列表。"""
    await page.goto(post_url, wait_until="domcontentloaded")

    img_json = await page.evaluate(_IMGS_JSON_JS)
    if img_json is None:
        # imgs_json 可能依赖懒加载:滚动触发一次后短暂等待,替代固定 sleep(2)
        logger.debug("imgs_json 尚未出现,滚动页面触发懒加载..")
        await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        try:
            await page.wait_for_function(
                "() => !!document.getElementById('imgs_json')", timeout=5_000
            )
            img_json = await page.evaluate(_IMGS_JSON_JS)
        except PlaywrightTimeoutError:
            logger.warning("无法找到图片 JSON 数据,跳过该作品")
            return []

    try:
        entries = json.loads(img_json) if img_json else []
    except (json.JSONDecodeError, TypeError) as exc:
        logger.error("JSON 解码失败: %s", exc)
        return []

    return [e["img"] for e in entries if isinstance(e, dict) and e.get("img")]


async def download_one(
    session: aiohttp.ClientSession,
    semaphore: asyncio.Semaphore,
    img_url: str,
    dest: Path,
) -> str:
    """下载单张图片(带重试与退避);返回 'downloaded' / 'skipped' / 'failed'。"""
    if dest.exists() and dest.stat().st_size > 0:
        return "skipped"

    tmp = dest.with_name(dest.name + ".part")
    for attempt in range(1, DOWNLOAD_RETRIES + 1):
        try:
            async with semaphore:
                async with session.get(img_url) as resp:
                    if resp.status != 200:
                        raise ImageDownloadError(f"HTTP {resp.status}")
                    data = await resp.read()
                    if not data:
                        raise ImageDownloadError("空响应")

            # 先写 .part,成功后原子改名;半成品文件不会被误认为已完成
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            return "downloaded"
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ImageDownloadError) as exc:
            if attempt < DOWNLOAD_RETRIES:
                logger.warning(
                    "下载失败,稍后重试(%d/%d): %s - %s",
                    attempt, DOWNLOAD_RETRIES, img_url, exc,
                )
                await asyncio.sleep(min(2 ** (attempt - 1), 8))
            else:
                logger.error("多次尝试后仍失败,放弃: %s (%s)", img_url, exc)
                tmp.unlink(missing_ok=True)
                return "failed"

    return "failed"  # 防御性兜底,正常不会到达


async def process_post(
    page: Page,
    session: aiohttp.ClientSession,
    post: Post,
    download_dir: Path,
    semaphore: asyncio.Semaphore,
    progress: Progress,
    post_task: TaskID,
) -> Counter:
    """下载单个作品的全部图片(作品内并发),并实时刷新进度条;返回该作品的结果统计。"""
    img_paths = await fetch_post_images(page, post.url)
    if not img_paths:
        return Counter()

    save_path = download_dir / sanitize_dirname(post.title)
    save_path.mkdir(parents=True, exist_ok=True)

    progress.update(
        post_task, description=truncate(escape(post.title)),
        total=len(img_paths), completed=0,
    )

    counts: Counter = Counter()
    for coro in asyncio.as_completed([
        download_one(
            session, semaphore, build_img_url(p),
            save_path / f"{idx + 1}{image_extension(p)}",
        )
        for idx, p in enumerate(img_paths)
    ]):
        counts[await coro] += 1
        progress.update(post_task, advance=1)

    return counts


async def process_favorites(
    page: Page,
    session: aiohttp.ClientSession,
    download_dir: Path,
    concurrency: int,
    stats: Stats,
    *,
    dry_run: bool = False,
) -> None:
    """遍历全部收藏分页,逐个作品下载图片;dry-run 模式仅收集并展示列表。"""
    semaphore = asyncio.Semaphore(concurrency)

    logger.info("正在获取收藏列表..")
    await page.goto(FAVORITES_URL.format(page=1), wait_until="domcontentloaded")
    total_pages = await get_total_pages(page)
    logger.info("收藏夹共有 %d 页", total_pages)

    all_posts: list[Post] = []

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}[/]"),
        BarColumn(bar_width=24),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    )
    with progress:
        page_task = progress.add_task("收藏分页", total=total_pages)
        post_task = progress.add_task("[dim]当前作品[/]", total=None)

        for page_num in range(1, total_pages + 1):
            if page_num > 1:
                await page.goto(
                    FAVORITES_URL.format(page=page_num), wait_until="domcontentloaded"
                )

            posts: list[Post] = []
            try:
                posts = await extract_posts(page)
            except Exception:  # noqa: BLE001 - 单页失败不应中断整个任务
                logger.exception("解析收藏第 %d 页失败,跳过该页", page_num)
                progress.advance(page_task)
                continue

            if dry_run:
                all_posts.extend(posts)
                progress.advance(page_task)
                continue

            for post in posts:
                stats.posts_total += 1
                try:
                    counts = await process_post(
                        page, session, post, download_dir, semaphore,
                        progress, post_task,
                    )
                except Exception:  # noqa: BLE001 - 单个作品失败不应中断整个任务
                    stats.posts_failed += 1
                    stats.failed_posts.append(post.title)
                    logger.exception("处理作品失败: %s", post.url)
                    continue

                stats.images_downloaded += counts["downloaded"]
                stats.images_skipped += counts["skipped"]
                stats.images_failed += counts["failed"]

            progress.advance(page_task)

    if dry_run:
        render_posts_table(all_posts)


def show_summary(stats: Stats, *, interrupted: bool = False) -> None:
    """打印最终汇总;interrupted=True 时展示 Ctrl+C 中断前的部分结果。"""
    title = "[yellow]已中断 · 部分结果[/]" if interrupted else "[green]全部完成[/]"
    border = "yellow" if interrupted else "green"

    lines = [
        f"作品:共处理 {stats.posts_total} 个(失败 [red]{stats.posts_failed}[/])",
        f"图片:下载 [green]{stats.images_downloaded}[/] · "
        f"跳过 [dim]{stats.images_skipped}[/] · 失败 [red]{stats.images_failed}[/]",
    ]
    if stats.failed_posts:
        shown = stats.failed_posts[:10]
        lines.append("失败的作品:")
        lines.extend(f"  • {escape(t)}" for t in shown)
        if len(stats.failed_posts) > len(shown):
            lines.append(f"  … 等共 {len(stats.failed_posts)} 个")

    console.print(Panel("\n".join(lines), title=title, border_style=border))


def render_posts_table(posts: list[Post]) -> None:
    """dry-run 模式下展示收藏作品清单。"""
    table = Table(title=f"收藏作品共 {len(posts)} 个", header_style="bold")
    table.add_column("#", justify="right", style="dim")
    table.add_column("标题", max_width=40)
    table.add_column("链接", style="blue", overflow="ellipsis", max_width=60)

    for idx, post in enumerate(posts, start=1):
        table.add_row(str(idx), escape(post.title), escape(post.url))

    console.print(table)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

async def run(args: argparse.Namespace) -> int:
    download_dir = args.download_dir.expanduser()

    # 扫码登录需要可见窗口:无 Cookie 时自动启用有头模式
    headful = args.headful or not COOKIE_FILE.exists()

    stats = Stats()  # 在外部创建,Ctrl+C 中断时仍可展示部分结果

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=not headful)
        try:
            context = await open_context(browser)
            page = await context.new_page()

            if not await ensure_login(context, page):
                return 1

            session = create_http_session()
            try:
                await process_favorites(
                    page, session, download_dir, max(1, args.concurrency), stats,
                    dry_run=args.dry_run,
                )
            finally:
                await session.close()
        except KeyboardInterrupt:
            show_summary(stats, interrupted=True)
            return 130
        finally:
            await browser.close()

    if not args.dry_run:
        show_summary(stats)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="批量下载 CNU (cnu.cc) 收藏夹中的作品图片"
    )
    parser.add_argument(
        "--download-dir", type=Path, default=DEFAULT_DOWNLOAD_DIR,
        help="图片保存目录,支持 ~ (默认: %(default)s)",
    )
    parser.add_argument(
        "--concurrency", type=int, default=6,
        help="单个作品内的最大并发下载数 (默认: %(default)s)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="仅列出收藏的作品清单,不下载任何图片",
    )
    parser.add_argument(
        "--headful", action="store_true", help="强制显示浏览器窗口(调试用)"
    )
    return parser.parse_args(argv)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        handlers=[RichHandler(console=console, rich_tracebacks=True, show_path=False)],
    )
    try:
        return asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        console.print("[yellow]已手动中断[/]")
        return 130


if __name__ == "__main__":
    sys.exit(main())
