# -*- coding: utf-8 -*-
"""工具箱两页（site/tools/）的静态断言 —— 补 check_page.py 不覆盖的新页面。

检查项
------
1. 文件齐备：site/tools/index.html、site/tools/lan-share/index.html、随包 zip 都在。
2. 洁净度：单页 ≤40KB；无 <style> 块、无 style= 行内样式、无 <img>/web font（与 check_page 同一把尺）。
3. 导航挂载：两页都有 <div data-nw-host data-variant="portal" data-active="…">。
4. 工具箱列表：条数与 portal-tools.js 的 children 一致；每个 a.pg-tool 的站内 href
   在本地产物里能落到一个 index.html（外链跳过，不判死链）。
5. 下载区：a 的 href 指向的文件真实存在，且页面写的「（X MB）」与文件大小对得上（±0.2MB）。
6. 绿色版下载指纹为当前源码，站点 ZIP 与下载源完全一致。
7. 入口一致：assets/portal-tools.js 里有 id=tools 的条目且 href=/tools/；
   首页 noscript 兜底里出现「工具箱」及其全部 chip（JS 不可用时也能进）。

用法：python tools/check_tools.py
退出码：全部通过 0，否则 1。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_DIR = os.path.join(PROJECT_ROOT, "site")
PORTAL_TOOLS_JS = os.path.join(PROJECT_ROOT, "assets", "portal-tools.js")

PAGES = ["tools/index.html", "tools/lan-share/index.html"]
SIZE_HARD = 40 * 1024
STYLE_ATTR_RE = re.compile(r"\sstyle\s*=")

problems = []
passes = 0


def ok(message: str) -> None:
    global passes
    passes += 1
    print("  [PASS] %s" % message)


def bad(message: str) -> None:
    problems.append(message)
    print("  [FAIL] %s" % message)


def read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def load_entries() -> list:
    """用 Node 读 portal-tools.js（与页面运行时同一份配置）。"""
    script = (
        "const fs=require('fs'),vm=require('vm');"
        "const ctx={window:{}};ctx.window.window=ctx.window;vm.createContext(ctx);"
        "vm.runInContext(fs.readFileSync(process.argv[2],'utf8'),ctx);"
        "process.stdout.write(JSON.stringify(ctx.window.PORTAL_TOOLS.entries));"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
        handle.write(script)
        path = handle.name
    try:
        result = subprocess.run(["node", path, PORTAL_TOOLS_JS],
                                capture_output=True, check=False, timeout=60)
    finally:
        os.unlink(path)
    if result.returncode != 0:
        raise RuntimeError("读取 portal-tools.js 失败：%s"
                           % result.stderr.decode("utf-8", "replace")[:300])
    return json.loads(result.stdout.decode("utf-8"))


def main() -> int:
    print("site 目录：%s" % SITE_DIR)
    print("----------------------------------------------------------------------")

    print("0) 其他工具页（原样发布的目录）")
    qr = os.path.join(SITE_DIR, "tools", "qrcode", "index.html")
    if os.path.isfile(qr) and os.path.getsize(qr) > 4096:
        ok("tools/qrcode/index.html %d B" % os.path.getsize(qr))
    else:
        bad("tools/qrcode/index.html 缺失或过小（检查 web/qrcode/ 与 render_pages 的 STATIC_DIRS）")

    print("1) 文件齐备与洁净度")
    htmls = {}
    for rel in PAGES:
        path = os.path.join(SITE_DIR, rel)
        if not os.path.isfile(path):
            bad("%s 不存在（先跑 tools/render_pages.py）" % rel)
            continue
        html = read(path)
        htmls[rel] = html
        size = len(html.encode("utf-8"))
        if size > SIZE_HARD:
            bad("%s 体积 %d B 超过硬线 40KB" % (rel, size))
        else:
            ok("%s %d B" % (rel, size))
        if "<style" in html or STYLE_ATTR_RE.search(html):
            bad("%s 含内联样式（<style> 或 style=）" % rel)
        for token in ("<img", ".woff", ".ttf", "@font-face", "fonts.googleapis"):
            if token in html:
                bad("%s 含被禁资源：%s" % (rel, token))

    print("2) 导航挂载")
    for rel, html in htmls.items():
        if re.search(r'<div data-nw-host data-variant="portal" data-active="[^"]*">', html):
            ok("%s 有导航挂载点" % rel)
        else:
            bad("%s 缺少 data-nw-host 挂载点" % rel)

    print("3) 工具箱列表（不许可死链 + 条数与配置一致）")
    entries = load_entries()
    tools_entry = next((item for item in entries if item.get("id") == "tools"), None)
    children = (tools_entry or {}).get("children") or []
    toolbox = htmls.get("tools/index.html", "")
    hrefs = re.findall(r'<a class="pg-tool" href="([^"]+)"', toolbox)
    if not hrefs:
        bad("工具箱页没有任何 a.pg-tool 条目")
    if children and len(hrefs) != len(children):
        bad("工具箱页有 %d 条，但 portal-tools.js 的 children 有 %d 条（两处不一致）"
            % (len(hrefs), len(children)))
    elif children:
        ok("工具箱页条数与 children 一致（%d 条）" % len(children))
    for href in hrefs:
        if href.startswith("http://") or href.startswith("https://"):
            ok("%s 是外链，跳过本地死链检查" % href)
            continue
        target = os.path.join(SITE_DIR, href.strip("/"), "index.html")
        if os.path.isfile(target):
            ok("%s → %s" % (href, os.path.relpath(target, SITE_DIR)))
        else:
            bad("工具箱条目 %s 在本地产物里找不到页面" % href)

    print("4) 下载区（文件存在 + 体积标注一致）")
    tool_html = htmls.get("tools/lan-share/index.html", "")
    match = re.search(r'<a class="pg-pill pg-pill--(?:primary|ghost)" href="([^"]+)" download="([^"]+)">'
                      r'[^<]*（([0-9.]+) MB）</a>', tool_html)
    if not match:
        bad("详情页缺少下载按钮（href / download / 体积标注）")
    else:
        href, filename, claimed = match.groups()
        target = os.path.join(SITE_DIR, "tools", "lan-share", href)
        if not os.path.isfile(target):
            bad("下载目标不存在：%s（先跑 tools/render_pages.py 复制 downloads/）" % href)
        else:
            actual = os.path.getsize(target) / 1048576.0
            if abs(actual - float(claimed)) <= 0.2:
                ok("%s %.1f MB（页面标注 %s MB，落盘名 %s）"
                   % (href, actual, claimed, filename))
            else:
                bad("%s 实际 %.2f MB，页面写 %s MB" % (href, actual, claimed))
        if not filename.endswith(".zip"):
            bad("download 文件名不是 .zip：%s" % filename)

    print("4b) 绿色版下载是否对应当前源码")
    release_check = os.path.join(PROJECT_ROOT, "windows-green", "build_release.py")
    result = subprocess.run(
        [sys.executable, release_check, "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if result.returncode == 0:
        ok("绿色版源码指纹、下载包和站点副本一致")
    else:
        detail = (result.stdout + result.stderr).strip().splitlines()
        bad("绿色版发布检查失败：%s" % (detail[-1] if detail else "请检查 ZIP 构建信息"))

    print("5) 网页直传（脚本齐备 + 页面真的引了它）")
    for rel in ("tools/lan-share/direct.js", "tools/lan-share/qrcode.min.js"):
        path = os.path.join(SITE_DIR, rel)
        if os.path.isfile(path):
            ok("%s %d B" % (rel, os.path.getsize(path)))
        else:
            bad("%s 缺失（build 没复制 web/direct/）" % rel)
    for name in ("qrcode.min.js", "direct.js"):
        if re.search(r'<script src="/tools/lan-share/%s\?v=' % re.escape(name), tool_html):
            ok("详情页引用了 %s（同源，带版本号）" % name)
        else:
            bad("详情页没有引用 %s" % name)
    # 状态栏必须在"选模式"区块之前（即不在它里面）：v5 的提示就因为待在那个区块里，
    # 选完模式 / 扫码进来后被一起藏掉，所有诊断文字用户都看不见。
    bar_at = tool_html.find('id="dt-statusbar"')
    choose_at = tool_html.find('id="dt-choose"')
    if 'id="dt-app"' in tool_html and bar_at > 0 and choose_at > bar_at:
        ok("交互区骨架已渲染，且状态栏在选模式区块之外（用户始终看得见）")
    else:
        bad("交互区骨架缺失，或状态栏 dt-statusbar 在 dt-choose 之内 / 之后")
    js_path = os.path.join(SITE_DIR, "tools/lan-share/direct.js")
    js_text = open(js_path, encoding="utf-8").read() if os.path.isfile(js_path) else ""
    if "dt-statusbar" in js_text and "CONNECT_MS" in js_text and "hostActive" in js_text:
        ok("direct.js 含常驻状态栏、连接限时、对方在线检测")
    else:
        bad("direct.js 不是 v6（缺状态栏 / 连接限时 / 在线检测）")

    print("6) 入口一致（portal-tools.js + 首页兜底）")
    tools = [item for item in entries if item.get("id") == "tools"]
    if not tools:
        bad("portal-tools.js 里没有 id=tools 的条目")
    else:
        item = tools[0]
        if item.get("href") == "/tools/" and item.get("zone") == "apps" and not item.get("external"):
            ok("入口 %s → %s（zone=apps，站内同窗）" % (item.get("title"), item.get("href")))
        else:
            bad("tools 条目字段不对：href=%s zone=%s external=%s"
                % (item.get("href"), item.get("zone"), item.get("external")))

    index_html = read(os.path.join(SITE_DIR, "index.html"))
    # 终点必须是 </noscript>：每张卡里有嵌套的 ul.pg-app__chips，用 </ul> 会提前截断
    noscript = re.search(r"<noscript><ul class=\"pg-apps\">.*?</noscript>", index_html, re.S)
    if noscript and "工具箱" in noscript.group(0):
        ok("首页「其他应用」noscript 兜底里有工具箱")
    else:
        bad("首页 noscript 兜底里没有工具箱（JS 不可用时进不去）")
    if noscript:
        chip_hit = [child.get("href", "") for child in children
                    if child.get("href", "") and ('href="%s"' % child["href"]) in noscript.group(0)]
        if len(chip_hit) == len(children):
            ok("首页 noscript 里工具箱的 %d 个 chip 全在" % len(children))
        else:
            bad("首页 noscript 里工具箱的 chip 只有 %d / %d 个"
                % (len(chip_hit), len(children)))

    print("----------------------------------------------------------------------")
    print("结果：PASS %d / FAIL %d" % (passes, len(problems)))
    if problems:
        print("未通过项：")
        for item in problems:
            print("  - %s" % item)
        print("结论：FAIL")
        return 1
    print("结论：PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
