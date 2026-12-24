# 局域网传文件：源码与发布路径

本仓库（lan-share）是局域网传文件唯一的编辑处。线上门户源码在另一处（zenghui.online）；
那边的 `tools/release_lan_share.py` 负责把本仓库的文件同步进门户、渲染、检查并打发布包，
`deploy/deploy-lan-share.sh` 随包上传后在服务器上执行真正的上线。

## 线上入口

线上入口是 `/tools/lan-share/`。页面由门户侧的渲染脚本（`render_pages.py`，在门户仓库）生成，
本仓库提供页面源文件：

| 源文件 | 用途 |
|---|---|
| `content/lan-share.json` | 页面标题、介绍、FAQ、限制、资源版本（`assetVer`）及绿色版下载链接与下载文件名 |
| `fragments/direct-app.html` | 网页直传交互区 HTML；渲染时并入详情页 |
| `web/direct/direct.js` | 网页直传逻辑 |
| `web/direct/qrcode.min.js` | 网页二维码库，与 `direct.js` 同源加载 |
| `tools-signal/app.py` | 线上信令 + 中转存放服务（单文件、标准库） |
| `downloads/` | 页面引用的绿色版 ZIP（受控发布物） |

渲染结果（在门户侧）位于 `site/tools/lan-share/`：详情页为 `index.html`，脚本为 `direct.js` 和
`qrcode.min.js`，下载包按 `content/lan-share.json` 的 `download.href` 复制。HTML 使用
`/tools/lan-share/` 下的同源脚本地址；资源版本号取 `content/lan-share.json` 的 `assetVer`。

发布路径：在门户仓库运行 `python tools/release_lan_share.py`（校验、同步、渲染、检查、打包到
`deploy/out/lan-share-rel.tar.gz`），随后 `deploy/deploy-lan-share.sh` 在服务器上备份、换信令、
自检、覆盖页面并回滚保护。

## Windows 绿色版源码与构建

绿色版源码集中在 `windows-green/`，包括 `server.py`、`qrcode.min.js`、配置与说明、PyInstaller
spec、组装/打包/发布脚本和 `tests/`。组装脚本创建 `共享文件/`、`收到的文件/` 目录及简短占位说明；
源码仓库不包含运行目录。

在 `windows-green/` 目录运行 `python build_release.py`：脚本依次构建、组装、打包，并将 ZIP 同步到
`downloads/` 的页面下载源。包内的源码指纹让发布检查能发现源码更新后仍在使用旧 ZIP；发布脚本里
的指纹校验直接调用 `build_release.py` 的 `verify_archive`。

构建产生的 `build/`、`dist/`、EXE、本地 ZIP、运行日志、共享/接收文件均为本地构建或运行数据；
嵌套 `.gitignore` 忽略这些产物。`downloads/` 中页面引用的 ZIP 是需随发布更新的受控输入。

## 服务器中转：同意与留存

直连失败时才走 `tools-signal/app.py` 的临时存放。规则：

- **需要发文件方同意**：直传界面勾选「走服务器中转」后才开始上传密文；不同意就一直重试直连。同意保留当前配对码，已等着的访客立刻连上；中途撤销同意会中止传输并删除服务器上的密文。
- **服务器上只有密文**：文件名和内容是端到端加密后上传的，服务器读不到原文。
- **留存上限**：单个文件 500 MB、每房间 1 GB、全站磁盘 5 GB；密文最长存 24 小时，传了一半没下文的 10 分钟清掉。
- **随人清除**：分享方（房主）关闭页面 → 该房间全部密文立即删除；访客离开 → 只删它没传完的半成品，已传完的成品保留（接收方可能正在下载）；房间消亡（房主超过 30 分钟没活动，按房主而不是房间整体判）→ 连带清掉。
- **锁序**：`blob.lock → BLOBS_LOCK`；`BLOBS_LOCK` 不与 `room.cond` 嵌套（leave 路径先在房间锁里发告别消息，出锁后再删文件）。

验证：`python tools/test_retention.py`（留存规则的单元测试），
`python tools/smoke_blobs.py --store <目录>`（连真实服务的端到端检查，含离开留存）。

## 下载包与站点发布

`content/lan-share.json` 的 `download.href` 指定页面下载文件名，`assetVer` 指定页面资源版本。
构建绿色版必须走 `build_release.py`（同步 `downloads/` 里的下载源并核对指纹），不要在 `pack.py`
之后手工发布。发布前在门户侧跑 `release_lan_share.py`：它会重新校验指纹、同步文件、渲染站点并跑
页面检查，最后打出 `deploy/out/lan-share-rel.tar.gz`。
