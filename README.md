# CNU 收藏夹图片下载器

批量下载 [cnu.cc](http://cnu.cc) 中自己「收藏」的全部作品图片。使用 Playwright 维持登录态,通过 aiohttp 并发下载图片。

## 特性

- **Cookie 复用**:首次扫码登录后自动保存登录状态,之后运行无需再交互
- **全量抓取**:自动遍历收藏夹所有分页,进入每个作品页提取原图链接
- **并发 + 断点续传**:单作品内多张图片并发下载;已存在的文件自动跳过,中断后重跑即可续传
- **容错**:图片下载失败自动重试(指数退避);单个页面或作品出错不会中断整个任务
- **Rich 终端界面**:实时双进度条(分页 / 当前作品图片)、扫码登录倒计时、彩色日志与汇总面板;Ctrl+C 中断时仍会展示已完成的部分结果

## 安装

```bash
# 方式一:conda
conda env create -f environment.yml
conda activate CNU

# 方式二:pip
pip install -r requirements.txt

playwright install chromium   # 安装浏览器内核(仅需一次)
```

## 使用

```bash
python main.py                                # 默认下载到 ./CNU_Download
python main.py --download-dir ~/Pictures/CNU  # 自定义保存目录
python main.py --concurrency 8                # 提高下载并发数
python main.py --dry-run                      # 仅预览收藏作品清单,不下载
python main.py --headful                      # 强制显示浏览器窗口(调试用)
```

首次运行且没有 Cookie 时,会自动弹出浏览器窗口供扫码登录;终端会实时显示等待倒计时无需担心超时,登录成功后在当前目录生成 `auth_storage.json`,后续运行自动复用。

## 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--download-dir` | `./CNU_Download` | 图片保存目录,支持 `~` |
| `--concurrency` | `6` | 单个作品内的最大并发下载数 |
| `--dry-run` | 关 | 仅列出收藏的作品清单(表格),不下载任何图片 |
| `--headful` | 关 | 强制显示浏览器窗口 |

## 说明

- 图片按作品标题存放于下载目录下的子文件夹;同名作品的图片会合并到同一目录。
- 想重新下载某个作品,删除它的目录后重跑即可(其余已完成的文件不会重复下载)。
- 运行中随时可按 `Ctrl+C` 中断:程序会先输出已完成部分的统计面板再退出。
- `auth_storage.json` 含登录凭据,已在 `.gitignore` 中排除,请勿提交或分享。
