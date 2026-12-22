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

绿色版源码集中在 `windows-green/`，包括 `server.py`、`qrcode.min.js`、配置与说明、PyInstaller spec、组装/打包/发布脚本和 `tests/`。组装脚本创建 `共享文件/`、`收到的文件/` 目录及简短占位说明；源码仓库不包含运行目录。

在 `windows-green/` 目录运行 `python build_release.py`：脚本依次构建、组装、打包，并将 ZIP 同步到 `downloads/` 的页面下载源。包内的源码指纹让发布检查能发现源码更新后仍在使用旧 ZIP。

构建产生的 `build/`、`dist/`、EXE、本地 ZIP、运行日志、共享/接收文件均为本地构建或运行数据；嵌套 `.gitignore` 忽略这些产物。`downloads/` 中页面引用的 ZIP 是需随发布更新的受控输入。

## 下载包与站点发布

`content/lan-share.json` 指定页面下载文件名。构建绿色版后运行 `python tools/render_pages.py` 更新站点副本，再运行 `python tools/check_tools.py`；检查会拒绝过期源码指纹或与下载源不一致的站点 ZIP。站点 URL 为 `/tools/lan-share/lan-share-1.0.0.zip`。

因此，不要单独运行 `pack.py` 后发布；用 `build_release.py` 同步下载源，再渲染并检查站点。
