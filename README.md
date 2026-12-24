# lan-share

局域网内传文件：线上网页版（WebRTC 直连 + 服务器中转兜底，端到端加密）+ Windows 免安装绿色版。

## 目录

| 路径 | 内容 |
|---|---|
| `主页/zenghui-portal/` | 门户页面源码：`web/direct/direct.js`、`fragments/direct-app.html`、`content/lan-share.json` |
| `主页/zenghui-portal/tools-signal/app.py` | 线上信令 + 中转存放服务（单文件、标准库） |
| `主页/zenghui-portal/tools/` | 自测页、联调代理与冒烟脚本（页面渲染在门户仓库） |
| `主页/zenghui-portal/windows-green/` | Windows 绿色版源码与打包脚本 |
| `主页/zenghui-portal/downloads/` | 页面引用的绿色版 ZIP（受控发布物） |
| `主页/zenghui-portal/deploy/` | 服务器上线脚本 `deploy-lan-share.sh`（随发布包上传后执行） |

详见 `主页/zenghui-portal/docs/lan-share-architecture.md`。

## 改动后要做的事

1. 网页版：`python tools/dev_direct.py` + `python tools/run_selftest.py` 跑自测页，冒烟 `tools/smoke_blobs.py`、`tools/smoke_signal.py`、`tools/test_retention.py`。
2. 绿色版：`cd windows-green && python build_release.py`（构建 + 同步 `downloads/` 里的发布 ZIP），单元测试 `python -m unittest discover -s tests`。
3. 发布到线上：在门户仓库（zenghui.online）运行 `python tools/release_lan_share.py` —— 它会校验指纹、同步本仓库文件、渲染页面、检查并打出 `deploy/out/lan-share-rel.tar.gz`；`--deploy` 再上传并执行 `deploy/deploy-lan-share.sh`。
