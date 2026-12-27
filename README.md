# CNU 收藏夹图片下载器

批量下载 [cnu.cc](http://cnu.cc) 中自己「收藏」的全部作品图片。

**架构**:Playwright 仅负责登录与(必要时)收藏列表抓取;作品页是公开页面且图片数据服务端内嵌,下载阶段全程纯 aiohttp —— 多作品并行抓页、全局并发下图,速度比逐页开浏览器快一个数量级。

## 特性

- **Cookie 复用**:首次扫码登录后自动保存登录状态(文件权限收紧为仅本人可读);之后运行优先 HTTP 直连抓取收藏列表,**完全不启动浏览器**
- **自动回退**:HTTP 解析失败或 Cookie 失效时自动切换到 Playwright;无头模式下发现 Cookie 过期会升级为有头窗口引导重新扫码,终端显示倒计时
- **并发 + 断点续传**:多作品并行处理,图片全局并发下载;已存在的文件自动跳过,中断后重跑即可续传
- **manifest 状态记录**:下载进度实时写入 `<下载目录>/.cnu_manifest.json`,已完成的整个作品直接跳过(连作品页都不用抓);`--retry-failed` 可只重试失败项,无需重新扫描收藏
- **防目录碰撞**:同名作品的图片不会互相覆盖 —— 冲突时自动为后到的作品追加作品 ID 后缀;manifest 中已有记录的作品沿用旧目录,历史下载库不受影响
- **智能重试**:仅对限流(429,遵循 Retry-After)与服务端错误退避重试(带随机抖动);404/410 等客户端错误快速失败
- **容错**:单个页面或作品出错不会中断整个任务;Ctrl+C 中断时仍会展示已完成部分的统计面板
- **Rich 终端界面**:实时双进度条(总作品数 / 当前作品图片)、彩色日志与汇总面板

## 安装

```bash
# 方式一:conda
conda env create -f environment.yml
conda activate CNU

# 方式二:pip
pip install -r requirements.txt

playwright install chromium   # 安装浏览器内核(仅需一次,回退路径才用到)
```

## 使用

```bash
python main.py                                # 默认下载到 ./CNU_Download
python main.py --download-dir ~/Pictures/CNU  # 自定义保存目录
python main.py --concurrency 12               # 提高全局图片下载并发数
python main.py --post-concurrency 4           # 同时处理更多作品
python main.py --dry-run                      # 仅预览收藏作品清单(含已下载状态),不下载
python main.py --retry-failed                 # 只重试上次失败/未完成的作品
python main.py --headful                      # 强制显示浏览器窗口(调试用)
```

首次运行且没有 Cookie 时,会自动弹出浏览器窗口供扫码登录;登录成功后在当前目录生成 `auth_storage.json`,后续运行自动复用。

## 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--download-dir` | `./CNU_Download` | 图片保存目录,支持 `~` |
| `--concurrency` | `8` | 全局同时下载的图片数上限(所有作品共享) |
| `--post-concurrency` | `3` | 同时处理的作品数 |
| `--dry-run` | 关 | 仅列出收藏的作品清单表格,不下载任何图片 |
| `--retry-failed` | 关 | 只重试 manifest 中未完成/失败的作品(无需登录与重新扫描) |
| `--headful` | 关 | 强制显示浏览器窗口 |

## 说明

- 图片按作品标题存放于下载目录下的子文件夹;若两个作品标题相同(或清洗后同名),后一个会自动追加 `_作品ID` 后缀避免覆盖。
- `.cnu_manifest.json` 记录每个作品的目录、文件清单与完成状态:重跑时已完成的整作品直接跳过;想重新下载某个作品,删除它的目录(或 manifest 中对应条目)后重跑即可。
- 运行中随时可按 `Ctrl+C` 中断:程序会先输出已完成部分的统计面板再退出;manifest 逐作品落盘,中断不丢进度。
- `auth_storage.json` 含登录凭据,已在 `.gitignore` 中排除并自动收紧文件权限(600),请勿提交或分享。

## 开发

```bash
pip install -r requirements-dev.txt   # pytest
pytest                                # 运行单元测试(纯函数,不联网)
```

CI(GitHub Actions)会在推送与 PR 时自动运行测试。
