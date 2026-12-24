# lan-share

局域网内传文件：线上网页版（WebRTC 直连 + 服务器中转兜底，端到端加密）+ Windows 免安装绿色版。

## 目录

| 路径 | 内容 |
|---|---|
| `主页/zenghui-portal/` | 门户源码：`web/direct/direct.js`、`fragments/direct-app.html`、`content/lan-share.json` |
| `主页/zenghui-portal/tools-signal/app.py` | 线上信令 + 中转存放服务（单文件、标准库） |
| `主页/zenghui-portal/tools/` | 页面渲染、自测、冒烟脚本 |
| `主页/zenghui-portal/windows-green/` | Windows 绿色版源码与打包脚本 |
| `主页/zenghui-portal/downloads/` | 页面引用的绿色版 ZIP（受控发布物） |

详见 `主页/zenghui-portal/docs/lan-share-architecture.md`。

## 改动后要做的事

1. 网页版：`python tools/render_pages.py` 重新渲染，跑 `tools/` 下的 check / smoke / 自测页。
2. 绿色版：`cd windows-green && python build_release.py`（构建 + 同步 `downloads/` 里的发布 ZIP），单元测试 `python -m unittest discover -s tests`。
3. 部署：见 `主页/zenghui-portal/deploy/` 下的发布脚本。
