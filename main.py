"""批量下载 CNU(cnu.cc)收藏夹中的作品图片。

流程分两个阶段,尽量脱离浏览器以获得高吞吐:
  1. 登录/列表:优先用已保存 Cookie 直接 HTTP 抓取收藏分页并解析作品链接;
     结果不可信(页面结构变化、Cookie 失效等)时自动回退到 Playwright,
     必要时引导微信扫码(Cookie 过期会升级为有头窗口以便扫码)。
  2. 下载:作品页为公开页面且图片数据服务端内嵌,全程纯 aiohttp ——
     多作品并行抓页、全局并发下图,此阶段浏览器完全退出。

下载进度与结果记录在 <download-dir>/.cnu_manifest.json,支持整作品级跳过、
断点续传与 --retry-failed 只重试失败项(无需重新扫描收藏)。

用法示例:
    python main.py                                   # 默认保存到 ./CNU_Download
    python main.py --download-dir ~/Pictures/CNU     # 自定义保存目录
    python main.py --concurrency 12                  # 提高全局图片下载并发数
    python main.py --post-concurrency 4              # 同时处理更多作品
    python main.py --dry-run                         # 仅预览收藏列表,不下载图片
    python main.py --retry-failed                    # 只重试 manifest 中未完成的作品
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import random
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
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
WORK_FETCH_RETRIES = 2                         # 作品页抓取重试次数
HTTP_TOTAL_TIMEOUT_S = 300                     # aiohttp 整体超时(秒)
HTTP_CONNECT_TIMEOUT_S = 15                    # aiohttp 连接超时(秒)

MANIFEST_NAME = ".cnu_manifest.json"           # 下载状态文件(存于下载目录内)
MANIFEST_VERSION = 1
PAGE_DELAY_RANGE_S = (0.3, 0.8)                # HTTP 抓取分页之间的礼貌间隔

_ILLEGAL_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_KNOWN_IMAGE_EXT = re.compile(r"\.[a-z0-9]{1,5}", re.IGNORECASE)


class ImageDownloadError(Exception):
    """图片下载失败(HTTP 状态异常或空响应);status/retry_after 供退避决策。"""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after: float | None = None


@dataclass(frozen=True)
class Post:
    """收藏列表中的单个作品条目。"""

    title: str
    url: str

    @property
    def work_id(self) -> str:
        """从 URL 提取数字作品 ID(如 /works/684526 -> '684526')。"""
        match = re.search(r"/works/(\d+)", self.url)
        return match.group(1) if match else ""


@dataclass
class Stats:
    """一次运行的下载统计。"""

    posts_total: int = 0
    posts_skipped: int = 0      # manifest 判定已完成、整作品跳过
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


def short_hash(text: str) -> str:
    """对 URL 等内容取 6 位短哈希,作为目录名冲突时的兜底后缀。"""
    return hashlib.blake2b(text.encode("utf-8"), digest_size=3).hexdigest()


def jittered_backoff(attempt: int, cap: float = 8.0) -> float:
    """指数退避 + 随机抖动,避免并发失败时形成同步重试风暴。"""
    return min(2.0 ** (attempt - 1), cap) * (0.5 + random.random())


def is_retryable_status(status: int) -> bool:
    """仅对限流与服务端错误重试;4xx(如作品已删除)快速失败。"""
    return status == 429 or status >= 500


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
# manifest:下载状态记录(整作品跳过 / 断点续传 / --retry-failed)
# --------------------------------------------------------------------------- #

def manifest_path(download_dir: Path) -> Path:
    return download_dir / MANIFEST_NAME


def load_manifest(path: Path) -> dict:
    """读取 manifest;文件缺失返回空结构,损坏时备份为 .corrupt 后重新开始。"""
    empty = {"version": MANIFEST_VERSION, "posts": {}}
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        posts = data.get("posts")
        if not isinstance(posts, dict):
            raise ValueError("posts 字段不是对象")
        return {"version": MANIFEST_VERSION, "posts": posts}
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        backup = path.with_name(path.name + ".corrupt")
        try:
            os.replace(path, backup)
            logger.warning("manifest 损坏(%s),已备份为 %s,重新开始记录", exc, backup.name)
        except OSError:
            logger.warning("manifest 损坏且无法备份(%s),重新开始记录", exc)
        return empty


def save_manifest(path: Path, data: dict) -> None:
    """原子写入 manifest(先写临时文件再改名),中断不会留下半成品。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def is_entry_complete(entry: object, download_dir: Path) -> bool:
    """manifest 条目是否已完成且全部图片文件都在磁盘上(用于整作品跳过)。"""
    if not isinstance(entry, dict):
        return False
    dirname = entry.get("dir")
    files = entry.get("files")
    if not dirname or not isinstance(files, list) or entry.get("status") != "done":
        return False
    work_dir = download_dir / str(dirname)
    if not work_dir.is_dir():
        return False
    for name in files:
        f = work_dir / str(name)
        try:
            if not (f.is_file() and f.stat().st_size > 0):
                return False
        except OSError:
            return False
    return True


def assign_dirnames(posts: list[Post], manifest_posts: dict) -> dict[str, str]:
    """为每个作品确定存放目录名。

    规则:manifest 中已有记录的作品沿用旧目录(保证历史库与续传稳定);
    新作品用标题生成目录名,若与其他作品(含 manifest 里已卸载的旧作)冲突,
    则追加作品 ID / URL 短哈希后缀 —— 修复同名作品图片互相覆盖的问题。
    """
    owner: dict[str, str] = {}  # 目录名 -> 拥有它的作品 URL
    for url, entry in manifest_posts.items():
        dirname = entry.get("dir") if isinstance(entry, dict) else None
        if dirname:
            owner.setdefault(str(dirname), str(url))

    result: dict[str, str] = {}
    for post in posts:
        entry = manifest_posts.get(post.url)
        stored = entry.get("dir") if isinstance(entry, dict) else None
        if stored and owner.get(str(stored), post.url) == post.url:
            result[post.url] = str(stored)
            continue

        def taken(name: str) -> bool:
            return owner.get(name, post.url) != post.url

        candidate = sanitize_dirname(post.title)
        if not taken(candidate):
            unique = candidate
        else:
            suffix = f"_{post.work_id}" if post.work_id else ""
            unique = (candidate + suffix)[:80].rstrip(" .") if suffix else candidate
            if taken(unique):  # ID 后缀仍冲突(理论上罕见):换 URL 短哈希
                unique = f"{candidate}_{short_hash(post.url)}"[:80].rstrip(" .")
            base = unique[:72].rstrip(" .")
            seq = 2
            while taken(unique):  # 兜底序号,保证必然终止
                unique = f"{base}_{seq}"
                seq += 1

        owner[unique] = post.url
        result[post.url] = unique
    return result


# --------------------------------------------------------------------------- #
# HTML 解析(纯函数,便于单测;站点结构变化时这里最先失效并触发浏览器回退)
# --------------------------------------------------------------------------- #

_IMGS_JSON_RE = re.compile(r"""id=['"]imgs_json['"][^>]*>(.*?)</div>""", re.S)
_ANCHOR_RE = re.compile(r"<a\s+([^>]*)>(.*?)</a>", re.S)
_TITLE_EL_RE = re.compile(r"<\w+[^>]*class=['\"]([^'\"]*)['\"][^>]*>([^<]*)<")
_PAGE_NUM_RE = re.compile(r"[?&]page=(\d+)")


def _attr(attrs: str, name: str) -> str | None:
    # 要求属性名前是空白或行首,避免 data-class 之类的子串误匹配
    match = re.search(rf"""(?:^|(?<=\s)){name}=['"]([^'"]*)['"]""", attrs, re.I)
    return match.group(1) if match else None


def dedupe_posts(posts: list[Post]) -> list[Post]:
    """按 URL 去重且保持顺序(防御站点异常返回重复分页)。"""
    seen: set[str] = set()
    result: list[Post] = []
    for post in posts:
        if post.url not in seen:
            seen.add(post.url)
            result.append(post)
    return result


def parse_imgs_json(html: str) -> str | None:
    """从作品页 HTML 中提取 imgs_json 隐藏节点的原始文本;不存在时返回 None。"""
    match = _IMGS_JSON_RE.search(html)
    return match.group(1).strip() if match else None


def extract_img_paths(img_json: str | None) -> list[str] | None:
    """解析 imgs_json 文本,返回图片相对路径列表。

    JSON 非法或结构异常时返回 None(视为抓取失败);合法但无图时返回空列表。
    """
    if img_json is None:
        return None
    try:
        entries = json.loads(img_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(entries, list):
        return None
    return [e["img"] for e in entries if isinstance(e, dict) and e.get("img")]


def parse_favorites_posts(html: str) -> list[Post]:
    """从收藏列表页 HTML 提取作品链接(镜像 .work-thumbnail a.thumbnail 语义)。"""
    posts: list[Post] = []
    for attrs, inner in _ANCHOR_RE.findall(html):
        classes = (_attr(attrs, "class") or "").split()
        if "thumbnail" not in classes:
            continue
        href = (_attr(attrs, "href") or "").strip()
        if not href or href == "#":
            continue
        title = ""
        for class_attr, text in _TITLE_EL_RE.findall(inner):
            if "title" in class_attr.split():
                title = text.strip()
                break
        posts.append(Post(title=title or "(无标题)", url=urljoin(SITE_BASE, href)))
    return posts


def parse_max_page(html: str) -> int:
    """从分页链接中提取最大页码(与浏览器端 JS 启发式一致);无分页时返回 1。"""
    numbers = [int(n) for n in _PAGE_NUM_RE.findall(html)]
    return max(numbers) if numbers else 1


# --------------------------------------------------------------------------- #
# Cookie 加载与 Playwright 回退路径(仅 Cookie 失效 / HTTP 解析失败时动用)
# --------------------------------------------------------------------------- #

def load_cookie_header(cookie_file: Path) -> str | None:
    """从 Playwright storage_state 文件构造 cnu.cc 相关的 Cookie 请求头。"""
    if not cookie_file.exists():
        return None
    try:
        state = json.loads(cookie_file.read_text(encoding="utf-8"))
        pairs = [
            f"{c['name']}={c['value']}"
            for c in state.get("cookies", [])
            if "cnu.cc" in (c.get("domain") or "") and c.get("name")
        ]
    except (json.JSONDecodeError, KeyError, OSError, AttributeError):
        return None
    return "; ".join(pairs) if pairs else None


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


async def _qr_login(context: BrowserContext, page: Page) -> bool:
    """引导微信扫码登录(终端显示倒计时),成功后持久化新 Cookie。"""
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
    try:  # Cookie 含登录凭据,收紧文件权限(仅 POSIX 生效)
        COOKIE_FILE.chmod(0o600)
    except OSError:
        pass
    return True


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


async def collect_posts_http(
    session: aiohttp.ClientSession, cookie_header: str
) -> list[Post] | None:
    """用已保存 Cookie 直接 HTTP 抓取收藏列表;结果不可信时返回 None 触发回退。"""

    async def fetch_page(page_num: int) -> str | None:
        try:
            async with session.get(
                FAVORITES_URL.format(page=page_num),
                headers={"Cookie": cookie_header},
            ) as resp:
                if resp.status != 200:
                    logger.debug("收藏第 %d 页 HTTP %d", page_num, resp.status)
                    return None
                return await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.debug("收藏第 %d 页请求失败: %s", page_num, exc)
            return None

    with console.status("[cyan]正在获取收藏列表(HTTP)…[/]"):
        html = await fetch_page(1)
        if html is None:
            return None

        posts = parse_favorites_posts(html)
        # 解析不出带作品 ID 的链接:可能是页面结构变化,也可能收藏为空 —— 交给浏览器复核
        if not any(p.work_id for p in posts):
            logger.debug("HTTP 路径未解析出收藏作品,回退浏览器抓取")
            return None

        total_pages = max(parse_max_page(html), 1)
        for page_num in range(2, total_pages + 1):
            await asyncio.sleep(random.uniform(*PAGE_DELAY_RANGE_S))
            html = await fetch_page(page_num)
            if html is None:
                logger.warning("收藏第 %d 页抓取失败,列表可能不完整", page_num)
                continue
            page_posts = parse_favorites_posts(html)
            if not page_posts:
                break  # 已到列表末尾
            posts.extend(page_posts)

        posts = dedupe_posts(posts)
        if not posts:
            # 收藏可能确实为空,也可能解析/会话出了问题 —— 交给浏览器复核更稳妥
            logger.debug("HTTP 路径未获得任何作品,回退浏览器抓取")
            return None

    logger.info("收藏列表获取完成(HTTP 直连):%d 个作品 / %d 页", len(posts), total_pages)
    return posts


async def collect_posts_browser(headful: bool) -> list[Post] | None:
    """Playwright 路径:确保登录后逐页抓取;登录失败返回 None。"""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=not headful)
        try:
            context = await open_context(browser)
            page = await context.new_page()

            await page.goto(MAIN_PAGE, wait_until="domcontentloaded")
            logged_in = await _wait_logged_in(page, LOGIN_CHECK_TIMEOUT_MS)

            if not logged_in:
                if not headful and COOKIE_FILE.exists():
                    # 无头窗口看不到二维码:Cookie 已失效,升级为有头浏览器重新扫码
                    logger.info("Cookie 已失效,改用有头浏览器扫码登录")
                    await browser.close()
                    browser = await playwright.chromium.launch(headless=False)
                context = await open_context(browser)
                page = await context.new_page()
                if not await _qr_login(context, page):
                    return None
            else:
                logger.info("已登录(Cookie 有效)")

            logger.info("正在获取收藏列表..")
            await page.goto(FAVORITES_URL.format(page=1), wait_until="domcontentloaded")
            total_pages = await get_total_pages(page)
            logger.info("收藏夹共有 %d 页", total_pages)

            posts: list[Post] = []
            for page_num in range(1, total_pages + 1):
                if page_num > 1:
                    await page.goto(
                        FAVORITES_URL.format(page=page_num), wait_until="domcontentloaded"
                    )

                try:
                    page_posts = await extract_posts(page)
                except Exception:  # noqa: BLE001 - 单页失败不应中断整个任务
                    logger.exception("解析收藏第 %d 页失败,跳过该页", page_num)
                    continue

                if not page_posts and not await _wait_logged_in(page, 3_000):
                    # 既没有作品、登录标记也消失 —— 会话中途失效,继续跑只会空转
                    logger.error("登录状态在抓取过程中失效,请重新运行以再次扫码")
                    return None

                posts.extend(page_posts)

            logger.info("收藏列表获取完成(浏览器):%d 个作品", len(posts))
            return posts
        finally:
            await browser.close()


async def acquire_posts(
    session: aiohttp.ClientSession, args: argparse.Namespace
) -> list[Post] | None:
    """获取全部收藏作品:HTTP 优先,失败自动回退浏览器;彻底失败返回 None。"""
    cookie_header = load_cookie_header(COOKIE_FILE)
    if cookie_header:
        posts = await collect_posts_http(session, cookie_header)
        if posts is not None:
            return posts
        logger.info("改用浏览器抓取收藏列表")

    headful = args.headful or not COOKIE_FILE.exists()
    return await collect_posts_browser(headful)


# --------------------------------------------------------------------------- #
# 图片下载(纯 aiohttp,多作品并行)
# --------------------------------------------------------------------------- #

async def fetch_work_images(
    session: aiohttp.ClientSession, post_url: str
) -> list[str] | None:
    """HTTP 抓取作品页并返回原图相对路径列表。

    抓取/解析失败返回 None(计入失败作品);确认无图时返回空列表。
    """
    html: str | None = None
    for attempt in range(1, WORK_FETCH_RETRIES + 1):
        try:
            async with session.get(post_url) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    break
                if not is_retryable_status(resp.status):
                    logger.warning("作品页 HTTP %d,跳过: %s", resp.status, post_url)
                    return None
                raise ImageDownloadError(f"HTTP {resp.status}")
        except (aiohttp.ClientError, asyncio.TimeoutError, ImageDownloadError) as exc:
            if attempt < WORK_FETCH_RETRIES:
                await asyncio.sleep(jittered_backoff(attempt))
                continue
            logger.error("作品页抓取失败,跳过: %s (%s)", post_url, exc)
            return None

    raw = parse_imgs_json(html or "")
    paths = extract_img_paths(raw)
    if paths is None:
        logger.warning("图片 JSON 数据缺失或格式异常,跳过该作品: %s", post_url)
        return None
    if not paths:
        logger.debug("该作品暂无图片: %s", post_url)
    return paths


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
                        err = ImageDownloadError(f"HTTP {resp.status}", status=resp.status)
                        if resp.status == 429:
                            # 遵循服务端给出的 Retry-After(上限 30s)
                            try:
                                err.retry_after = min(
                                    float(resp.headers.get("Retry-After", 0)) or None, 30.0
                                )
                            except (TypeError, ValueError):
                                pass
                        raise err
                    data = await resp.read()
                    if not data:
                        raise ImageDownloadError("空响应")

            # 先写 .part,成功后原子改名;半成品文件不会被误认为已完成
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            return "downloaded"
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ImageDownloadError) as exc:
            status = getattr(exc, "status", None)
            retryable = is_retryable_status(status) if status is not None else True

            if attempt < DOWNLOAD_RETRIES and retryable:
                delay = getattr(exc, "retry_after", None) or jittered_backoff(attempt)
                logger.warning(
                    "下载失败,稍后重试(%d/%d): %s - %s",
                    attempt, DOWNLOAD_RETRIES, img_url, exc,
                )
                await asyncio.sleep(delay)
            else:
                if status in (404, 410):
                    logger.error("资源不存在,放弃: %s (HTTP %d)", img_url, status)
                else:
                    logger.error("多次尝试后仍失败,放弃: %s (%s)", img_url, exc)
                tmp.unlink(missing_ok=True)
                return "failed"

    return "failed"  # 防御性兜底,正常不会到达


async def process_one_post(
    session: aiohttp.ClientSession,
    image_semaphore: asyncio.Semaphore,
    post: Post,
    dirname: str,
    download_dir: Path,
    manifest: dict,
    stats: Stats,
    progress: Progress,
) -> None:
    """处理单个作品:抓页 -> 并发下图 -> 更新统计/manifest;异常就地兜底不外抛。"""
    task: TaskID | None = None
    try:
        entry = manifest["posts"].setdefault(post.url, {})
        entry["title"] = post.title
        entry["dir"] = dirname

        img_paths = await fetch_work_images(session, post.url)
        if img_paths is None:
            # 记为 failed 并落盘,--retry-failed 才能看到它
            stats.posts_failed += 1
            stats.failed_posts.append(post.title)
            entry.update(status="failed", updated_at=_now_iso())
            save_manifest(manifest_path(download_dir), manifest)
            return

        if not img_paths:
            # 确认无图的作品也记为完成(空文件列表),避免每次运行重复抓页
            entry.update(files=[], status="done", updated_at=_now_iso())
            save_manifest(manifest_path(download_dir), manifest)
            return

        save_path = download_dir / dirname
        save_path.mkdir(parents=True, exist_ok=True)
        file_names = [f"{idx + 1}{image_extension(p)}" for idx, p in enumerate(img_paths)]

        task = progress.add_task(truncate(escape(post.title), 28), total=len(img_paths))

        counts: Counter = Counter()
        for coro in asyncio.as_completed([
            download_one(session, image_semaphore, build_img_url(p), save_path / name)
            for name, p in zip(file_names, img_paths)
        ]):
            counts[await coro] += 1
            progress.update(task, advance=1)

        stats.images_downloaded += counts["downloaded"]
        stats.images_skipped += counts["skipped"]
        stats.images_failed += counts["failed"]

        entry["files"] = file_names
        entry["status"] = "done" if not counts["failed"] else "failed"
        entry["updated_at"] = _now_iso()
        save_manifest(manifest_path(download_dir), manifest)

    except Exception:  # noqa: BLE001 - 单作品任何异常都不应中断整个任务
        logger.exception("处理作品出现意外错误: %s", post.url)
        stats.posts_failed += 1
        stats.failed_posts.append(post.title)
    finally:
        if task is not None:
            progress.remove_task(task)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def download_all(
    posts: list[Post],
    session: aiohttp.ClientSession,
    download_dir: Path,
    manifest: dict,
    stats: Stats,
    concurrency: int,
    post_concurrency: int,
) -> None:
    """多作品并行下载全部图片;进度实时展示,结果逐作品写入 manifest。"""
    dirnames = assign_dirnames(posts, manifest["posts"])

    todo = [
        post for post in posts
        if not is_entry_complete(manifest["posts"].get(post.url), download_dir)
    ]
    stats.posts_total = len(posts)
    stats.posts_skipped = len(posts) - len(todo)

    logger.info(
        "共 %d 个作品:跳过已完成 %d 个,待处理 %d 个",
        stats.posts_total, stats.posts_skipped, len(todo),
    )
    if not todo:
        return

    image_semaphore = asyncio.Semaphore(max(1, concurrency))
    post_semaphore = asyncio.Semaphore(max(1, post_concurrency))

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}[/]"),
        BarColumn(bar_width=24),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        overall_task = progress.add_task("作品", total=len(todo))

        async def bounded(post: Post) -> None:
            async with post_semaphore:
                await process_one_post(
                    session, image_semaphore, post, dirnames[post.url],
                    download_dir, manifest, stats, progress,
                )
                progress.advance(overall_task)

        await asyncio.gather(*(bounded(p) for p in todo))


# --------------------------------------------------------------------------- #
# 终端展示
# --------------------------------------------------------------------------- #

def show_summary(stats: Stats, *, interrupted: bool = False) -> None:
    """打印最终汇总;interrupted=True 时展示 Ctrl+C 中断前的部分结果。"""
    title = "[yellow]已中断 · 部分结果[/]" if interrupted else "[green]全部完成[/]"
    border = "yellow" if interrupted else "green"

    lines = [
        f"作品:共 {stats.posts_total} 个 · 跳过已完成 [dim]{stats.posts_skipped}[/] · "
        f"失败 [red]{stats.posts_failed}[/]",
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


def render_posts_table(
    posts: list[Post], download_dir: Path, manifest: dict | None = None
) -> None:
    """dry-run 模式下展示收藏作品清单(带 manifest 完成状态列)。"""
    done_urls = {
        url for url, entry in (manifest or {}).get("posts", {}).items()
        if is_entry_complete(entry, download_dir)
    }

    table = Table(title=f"收藏作品共 {len(posts)} 个", header_style="bold")
    table.add_column("#", justify="right", style="dim")
    table.add_column("标题", max_width=40)
    table.add_column("链接", style="blue", overflow="ellipsis", max_width=56)
    table.add_column("状态", justify="center")

    for idx, post in enumerate(posts, start=1):
        status = "[green]✓ 已下载[/]" if post.url in done_urls else "[dim]-[/]"
        table.add_row(str(idx), escape(post.title), escape(post.url), status)

    console.print(table)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

async def run(args: argparse.Namespace) -> int:
    download_dir = args.download_dir.expanduser()
    download_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(manifest_path(download_dir))
    stats = Stats()  # 在外部创建,Ctrl+C 中断时仍可展示部分结果

    session = create_http_session()
    try:
        if args.retry_failed:
            # 仅凭 manifest 重建待办清单:无需登录、无需重新扫描收藏
            posts = [
                Post(title=str(entry.get("title") or "(无标题)"), url=url)
                for url, entry in manifest["posts"].items()
                if isinstance(entry, dict) and not is_entry_complete(entry, download_dir)
            ]
            if not posts:
                console.print("[green]没有需要重试的作品[/]")
                return 0
            logger.info("从 manifest 载入 %d 个待重试作品", len(posts))
        else:
            posts = await acquire_posts(session, args)
            if posts is None:
                return 1

        if args.dry_run:
            render_posts_table(posts, download_dir, manifest)
            return 0

        try:
            await download_all(
                posts, session, download_dir, manifest, stats,
                max(1, args.concurrency), max(1, args.post_concurrency),
            )
        except KeyboardInterrupt:
            show_summary(stats, interrupted=True)
            return 130
        except asyncio.CancelledError:
            show_summary(stats, interrupted=True)
            raise
    finally:
        await session.close()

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
        "--concurrency", type=int, default=8,
        help="全局同时下载的图片数上限 (默认: %(default)s)",
    )
    parser.add_argument(
        "--post-concurrency", type=int, default=3,
        help="同时处理的作品数 (默认: %(default)s)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="仅列出收藏的作品清单,不下载任何图片",
    )
    parser.add_argument(
        "--retry-failed", action="store_true",
        help="只重试 manifest 中未完成/失败的作品(无需重新扫描收藏)",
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
