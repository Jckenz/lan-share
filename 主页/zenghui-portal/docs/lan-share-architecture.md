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

## 服务器中转：同意与留存

直连失败时才走 `tools-signal/app.py` 的临时存放。规则：

- **需要发文件方同意**：直传界面勾选「走服务器中转」后才开始上传密文；不同意就一直重试直连。同意保留当前配对码，已等着的访客立刻连上；中途撤销同意会中止传输并删除服务器上的密文。
- **服务器上只有密文**：文件名和内容是端到端加密后上传的，服务器读不到原文。
- **留存上限**：单个文件 500 MB、每房间 1 GB、全站磁盘 5 GB；密文最长存 24 小时，传了一半没下文的 10 分钟清掉。
- **随人清除**：分享方（房主）关闭页面 → 该房间全部密文立即删除；访客离开 → 只删它没传完的半成品，已传完的成品保留（接收方可能正在下载）；房间消亡（房主超过 30 分钟没活动，按房主而不是房间整体判）→ 连带清掉。
- **锁序**：`blob.lock → BLOBS_LOCK`；`BLOBS_LOCK` 不与 `room.cond` 嵌套（leave 路径先在房间锁里发告别消息，出锁后再删文件）。

验证：`python tools/test_retention.py`（留存规则的单元测试），`python tools/smoke_blobs.py --store <目录>`（连真实服务的端到端检查，含离开留存）。

## 下载包与站点发布

`content/lan-share.json` 指定页面下载文件名。构建绿色版后运行 `python tools/render_pages.py` 更新站点副本，再运行 `python tools/check_tools.py`；检查会拒绝过期源码指纹或与下载源不一致的站点 ZIP。站点 URL 为 `/tools/lan-share/lan-share-1.2.0.zip`。

因此，不要单独运行 `pack.py` 后发布；用 `build_release.py` 同步下载源，再渲染并检查站点。
