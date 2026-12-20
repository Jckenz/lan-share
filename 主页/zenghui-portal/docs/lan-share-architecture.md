# 局域网传文件：源码与发布路径

本项目统一维护线上网页传文件与 Windows 绿色版源码。`lan-live/` 不属于本项目，也不纳入此目录。

## 线上入口

线上入口是 `/tools/lan-share/`，由 `tools/render_pages.py` 从门户源码生成：

| 源文件 | 用途 |
|---|---|
| `content/lan-share.json` | 页面标题、介绍、FAQ、限制及绿色版下载链接与下载文件名 |
| `fragments/direct-app.html` | 网页直传交互区 HTML；渲染时并入详情页 |
| `web/direct/direct.js` | 网页直传逻辑 |
| `web/direct/qrcode.min.js` | 网页二维码库，与 `direct.js` 同源加载 |
| `assets/site.css` | 门户和网页直传界面样式 |
| `tools/render_pages.py` | 组合页面并复制线上脚本、下载包到站点产物 |

渲染结果位于 `site/tools/lan-share/`：详情页为 `index.html`，脚本为 `direct.js` 和 `qrcode.min.js`。HTML 使用 `/tools/lan-share/` 下的同源脚本地址。

## Windows 绿色版源码与构建

绿色版源码集中在 `windows-green/`，包括 `server.py`、`qrcode.min.js`、`配置.txt`、`使用说明.txt`、`局域网传文件.spec`、`assemble.py`、`pack.py`、`共享文件占位说明.txt` 和 `tests/`。组装脚本将根目录模板写入成品的 `共享文件/`；源码仓库不包含 `共享文件/` 或 `收到的文件/` 运行目录。

在 `windows-green/` 目录运行 `pyinstaller "局域网传文件.spec"`，生成 `build/` 与 `dist/局域网传文件/`；随后运行 `python assemble.py` 补齐可编辑配置、说明和运行目录，再运行 `python pack.py` 生成 `windows-green/局域网传文件-绿色版.zip`。当前源码没有独立的 `.bat` 构建脚本。

构建产生的 `build/`、`dist/`、EXE、本地 ZIP、运行日志、共享/接收文件均为本地构建或运行数据，不提交版本控制。嵌套 `.gitignore` 已忽略这些产物；`共享文件占位说明.txt` 是构建期使用的源模板，不是运行目录。

## 下载包与站点发布

当前线上下载包的受控输入是 `downloads/lan-share-1.0.0.zip`。`content/lan-share.json` 将其链接为 `lan-share-1.0.0.zip`，下载时显示名称为“局域网传文件-绿色版.zip”。`tools/render_pages.py` 不构建绿色版，只把该 ZIP 原样复制到 `site/tools/lan-share/lan-share-1.0.0.zip`；部署脚本 `deploy/deploy-tools.sh` 要求发布归档包含该文件，站点 URL 为 `/tools/lan-share/lan-share-1.0.0.zip`。

因此，`windows-green/` 中刚生成的本地 ZIP 不会自动成为线上下载包。明确更新发布输入 `downloads/lan-share-1.0.0.zip` 后，重新渲染和部署才会更新线上下载内容。`downloads/` 中的这个版本化文件是现有发布流程需要的分发输入，与禁止提交的本地构建、运行产物不同。
