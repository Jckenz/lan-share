# -*- coding: utf-8 -*-
"""site/*.html 静态断言（验收 1、9、11、12、13 的自动化部分）。

检查项
------
1. 体积：单页 ≤14KB（目标），>40KB 硬失败。
2. 头尾洁净：`<head>` 无 `<style>` 块、全页无 `style=` 属性、无 web font / 位图 / 第三方脚本。
3. 标题保真：每页 `<title>` 与 dist 旧页逐字相同（读只读产物目录比对）。
4. 备案收敛：`粤ICP备` 与 `粤公网安备` 只在 index.html 出现，其余 5 页为 0。
5. 导航挂载：每页有 `<div data-nw-host data-variant="portal" data-active="…">`，高亮值符合映射。
6. 首屏：kicker / 姓名 / 身份 / 一句话齐全；noscript 里恰好 3 个 pill
   （个人主页 + 教学资源 + 工作台登录页），且首屏**不含** game / famlog 子站地址。
7. 导航承载文案：用 Node + DOM 桩真实挂载 nav.js，断言 3 个分区文案与站点标识「曾辉」由导航产出
   （对应"正文少 175 字是搬进导航了"的举证要求）。
8. 渲染禁用类：不得出现 pg-hero__scroll / pg-card__more / blockquote（本批已裁掉对应 CSS）。
   首页的「其他应用」由 JS 渲染，静态 HTML 里只允许出现一处 noscript 兜底（ul.pg-apps）。

用法：python tools/check_page.py [--site site] [--dist <dist 目录>]
退出码：全部通过 0，否则 1。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_DIR = os.path.join(PROJECT_ROOT, "site")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import extract_content as ec  # noqa: E402  （复用 dist 目录解析）

# 页面 → 导航高亮（PRD 5.1 导航落位）
NAV_ACTIVE = {
    "index.html": "home",
    "personal.html": "personal",
    "personal_research.html": "personal",
    "personal_publications.html": "personal",
    "personal_contact.html": "personal",
    "teach.html": "teach",
}

NAV_LABELS = ["首页", "个人主页", "教学资源"]

SIZE_TARGET = 14 * 1024
SIZE_HARD = 40 * 1024

CARD_NAME = "曾辉"
CARD_ROLE_HINT = "应用经济学博士"

# 首屏 noscript 兜底里的 3 个 pill：两条站内 + 一条需登录（直达工作台登录页）
DESK_LOGIN_HREF = "https://desk.zenghui.online/workbench-api/login?next=%2F%3Ffrom%3Dportal"
HERO_PILL_HREFS = {"/personal.html", "/teach.html", DESK_LOGIN_HREF}
HERO_PILL_TITLES = ["个人主页", "教学资源", "工作台"]
# 首屏不允许出现的子站地址（游戏 / 管管吧已下移到「其他应用」区）
HERO_FORBIDDEN_HINTS = ["game.zenghui.online", "famlog.zenghui.online"]

FORBIDDEN_CLASSES = ["pg-hero__scroll"]
PHONE_RE = re.compile(r"1[3-9]\d{9}")
ID_RE = re.compile(r"\d{17}[\dXx]")
STYLE_ATTR_RE = re.compile(r"\sstyle\s*=")
SUBSITE_HINTS = ["desk.zenghui.online", "game.zenghui.online", "famlog", "/workbench", "/defense"]

# 无 JS 兜底导航的 3 个分区（与 assets/nav.js 的 VARIANTS.portal.links 一致）
PORTAL_FALLBACK_LINKS = [
    ("首页", "/"),
    ("个人主页", "/personal.html"),
    ("教学资源", "/teach.html"),
]

# Node + DOM 桩：真实挂载 nav.js，取出导航实际产出的文案
NAV_PROBE_JS = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const path = require('path');

function classList(owner) {
  return {
    add: function () {
      const names = Array.prototype.slice.call(arguments);
      const list = owner.className.split(/\s+/).filter(Boolean);
      names.forEach(function (n) { if (list.indexOf(n) < 0) { list.push(n); } });
      owner.className = list.join(' ');
    },
    remove: function () {
      const names = Array.prototype.slice.call(arguments);
      owner.className = owner.className.split(/\s+/).filter(function (n) {
        return n && names.indexOf(n) < 0;
      }).join(' ');
    },
    contains: function (name) { return owner.className.split(/\s+/).indexOf(name) >= 0; },
    toggle: function (name, force) { return owner.classList.contains(name); }
  };
}

function El(tag) {
  this.tag = tag;
  this.children = [];
  this.attrs = {};
  this.className = '';
  this.textContent = '';
  this.innerHTML = '';
  this.hidden = false;
  this.parentNode = null;
  this.style = { setProperty: function () {} };
  this.classList = classList(this);
}
El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); };
El.prototype.getAttribute = function (k) {
  return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
};
El.prototype.removeAttribute = function (k) { delete this.attrs[k]; };
El.prototype.appendChild = function (node) { node.parentNode = this; this.children.push(node); return node; };
El.prototype.insertBefore = function (node, ref) {
  const i = this.children.indexOf(ref);
  node.parentNode = this;
  if (i < 0) { this.children.push(node); } else { this.children.splice(i, 0, node); }
  return node;
};
El.prototype.removeChild = function (node) {
  this.children = this.children.filter(function (c) { return c !== node; });
  node.parentNode = null;
};
El.prototype.addEventListener = function () {};
El.prototype.removeEventListener = function () {};
El.prototype.focus = function () {};
El.prototype.matches = function (sel) {
  if (sel.charAt(0) === '.') { return this.classList.contains(sel.slice(1)); }
  if (sel.charAt(0) === '[') {
    return Object.prototype.hasOwnProperty.call(this.attrs, sel.slice(1, -1).split('=')[0]);
  }
  return this.tag === sel;
};
El.prototype.querySelector = function (sel) {
  for (let i = 0; i < this.children.length; i += 1) {
    const child = this.children[i];
    if (child instanceof El) {
      if (child.matches(sel)) { return child; }
      const found = child.querySelector(sel);
      if (found) { return found; }
    }
  }
  return null;
};

const root = process.argv[2];
const host = new El('div');
host.setAttribute('data-nw-host', '');
const body = new El('body');
const html = new El('html');
html.appendChild(body);
const document = {
  readyState: 'complete',
  documentElement: html,
  body: body,
  createElement: function (tag) { return new El(tag); },
  querySelector: function (sel) { return sel === '[data-nw-host]' ? host : null; },
  addEventListener: function () {},
  removeEventListener: function () {}
};
const win = {
  document: document,
  location: { hostname: 'zenghui.online', pathname: '/', assign: function () {} },
  matchMedia: function () {
    return { matches: false, addEventListener: function () {}, removeEventListener: function () {} };
  },
  addEventListener: function () {},
  removeEventListener: function () {},
  setTimeout: function (fn) { return setTimeout(fn, 0); },
  clearTimeout: clearTimeout
};
win.window = win;
vm.createContext(win);
vm.runInContext(fs.readFileSync(path.join(root, 'assets', 'nav.js'), 'utf8'), win);
const nav = host.querySelector('.nw-nav');
const links = host.querySelector('.nw-links');
const labels = [];
if (links) {
  links.children.forEach(function (node) { labels.push(node.textContent); });
}
const brand = host.querySelector('.nw-brand');
process.stdout.write(JSON.stringify({
  mounted: !!nav,
  variant: nav ? nav.className : '',
  brand: brand ? brand.textContent : '',
  labels: labels
}));
"""


def read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


def hero_block(html: str) -> str:
    match = re.search(r'<section class="pg-hero">.*?</section>', html, re.S)
    return match.group(0) if match else ""


def probe_nav() -> dict:
    """在 Node 里挂载 nav.js，返回导航实际产出的文案。"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
        handle.write(NAV_PROBE_JS)
        script = handle.name
    try:
        result = subprocess.run(
            ["node", script, PROJECT_ROOT],
            capture_output=True, check=False, timeout=60
        )
    finally:
        os.unlink(script)
    if result.returncode != 0:
        raise RuntimeError("node 探针失败：%s" % result.stderr.decode("utf-8", "replace")[:400])
    return json.loads(result.stdout.decode("utf-8"))


def check_page(path: str, dist_dir: str) -> list:
    name = os.path.basename(path)
    html = read(path)
    problems = []
    size = len(html.encode("utf-8"))

    # 1. 体积
    if size > SIZE_HARD:
        problems.append("体积 %d B 超过硬线 40KB" % size)

    # 2. 洁净度
    if "<style" in html:
        problems.append('含 <style> 内联样式块')
    if "</style" in html:
        problems.append('含 </style> 结束标签')
    if STYLE_ATTR_RE.search(html):
        problems.append("含 style= 行内样式属性")
    for token in ("fonts.googleapis", "fonts.gstatic", ".woff", ".ttf", "<img", "@font-face"):
        if token in html:
            problems.append("含被禁资源：%s" % token)

    # 3. 标题保真
    dist_path = os.path.join(dist_dir, name)
    if os.path.isfile(dist_path):
        old_title = ec.extract_title(read(dist_path))
        new_match = re.search(r"<title>(.*?)</title>", html, re.S)
        new_title = new_match.group(1).strip() if new_match else ""
        if old_title != new_title:
            problems.append("<title> 与旧页不一致：旧=%r 新=%r" % (old_title, new_title))
    else:
        problems.append("找不到 dist 对照页 %s" % dist_path)

    # 4. 备案收敛
    icp = html.count("粤ICP备")
    police = html.count("粤公网安备")
    if name == "index.html":
        if icp != 1 or police != 1:
            problems.append("首页备案应为各 1 条，实测 ICP=%d 公安=%d" % (icp, police))
    elif icp or police:
        problems.append("非首页出现备案信息 ICP=%d 公安=%d" % (icp, police))

    # 5. 导航挂载与高亮
    expected_active = NAV_ACTIVE[name]
    nav_tag = re.search(r'<div data-nw-host data-variant="([^"]+)" data-active="([^"]+)">', html)
    if not nav_tag:
        problems.append("缺少 data-nw-host 挂载点")
    else:
        if nav_tag.group(1) != "portal":
            problems.append("导航变体应为 portal，实测 %s" % nav_tag.group(1))
        if nav_tag.group(2) != expected_active:
            problems.append("导航高亮应为 %s，实测 %s" % (expected_active, nav_tag.group(2)))

    # 6. 首屏（仅首页）：姓名 + 身份 + 一句话 + 3 个 pill 的 noscript 兜底
    #    kicker「个人数字空间」已于 2026-11-27 按设计基准删掉（与 tagline 语义重复），
    #    这里反过来断言它不再出现，避免改版时被顺手加回来。
    if name == "index.html":
        hero = hero_block(html)
        if not hero:
            problems.append("缺少 pg-hero 首屏区块")
        else:
            if CARD_NAME not in hero:
                problems.append("首屏缺少姓名「%s」" % CARD_NAME)
            if CARD_ROLE_HINT not in hero:
                problems.append("首屏缺少单位职称「%s」" % CARD_ROLE_HINT)
            if "pg-hero__kicker" in hero:
                problems.append("首屏不应再有 kicker（设计基准 v1：与 tagline 重复）")
            if "pg-hero__tagline" not in hero:
                problems.append("首屏缺少一句简介")
            if "@" in hero or "mailto:" in hero:
                problems.append("首屏出现联系方式明文（@ / mailto:）")
            if PHONE_RE.search(hero):
                problems.append("首屏出现手机号")
            if ID_RE.search(hero):
                problems.append("首屏出现身份证号")
            # 首屏入口由 JS 渲染：静态 HTML 里只允许 noscript 兜底，且必须恰好 3 个 pill
            noscript = re.search(r"<noscript>.*?</noscript>", hero, re.S)
            if not noscript:
                problems.append("首屏缺少入口 pill 的 noscript 兜底")
            else:
                block = noscript.group(0)
                hrefs = set(re.findall(r'<a class="pg-pill[^"]*" href="([^"]+)"', block))
                if hrefs != HERO_PILL_HREFS:
                    problems.append("首屏 pill href 应为 %s，实测 %s"
                                    % (sorted(HERO_PILL_HREFS), sorted(hrefs)))
                for title in HERO_PILL_TITLES:
                    if title not in block:
                        problems.append("首屏 pill 缺少「%s」" % title)
                if "需登录" not in block:
                    problems.append("首屏 pill 缺少「需登录」标记")
            for hint in HERO_FORBIDDEN_HINTS:
                if hint in hero:
                    problems.append("首屏出现了应下移到「其他应用」的子站地址：%s" % hint)

    # 6b. 首页不再用 pg-card 网格；「其他应用」只有一处 noscript 兜底（ul.pg-apps）
    if name == "index.html":
        if html.count('class="pg-card__more"') != 0:
            problems.append("首页已不用卡片网格，实测仍有 %d 处 .pg-card__more"
                            % html.count('class="pg-card__more"'))
        if "<span>进入模块" in html:
            problems.append("卡片里仍有裸 span「进入模块」")
        if html.count('class="pg-apps"') != 1:
            problems.append("「其他应用」的 noscript 兜底应恰好 1 处 ul.pg-apps，实测 %d"
                            % html.count('class="pg-apps"'))
        if html.count('data-pt-mode="primary"') != 1 or html.count('data-pt-mode="apps"') != 1:
            problems.append("首页应各有一个 data-pt-mode=primary / apps 容器（实测 primary=%d apps=%d）"
                            % (html.count('data-pt-mode="primary"'), html.count('data-pt-mode="apps"')))

    # 7. 渲染禁用类
    for banned in FORBIDDEN_CLASSES:
        if banned in html:
            problems.append("出现已裁掉的类 %s" % banned)
    if "<blockquote" in html:
        problems.append("出现 blockquote（本批已裁掉其样式）")

    return [{"file": name, "size": size, "problems": problems}]


def check_noscript_nav() -> list:
    """D 项：剥掉所有 <script> 后，8 个页面都要有可点的分区导航（JS 不可用时的兜底）。"""
    problems = []
    pages = list(NAV_ACTIVE.keys()) + ["../site-desk/index.html"]
    for name in pages:
        path = os.path.join(SITE_DIR, name)
        label = name.replace("../", "")
        if not os.path.isfile(path):
            problems.append("%s 不存在" % label)
            continue
        html = read(path)
        stripped = re.sub(r"<script\b.*?</script>", "", html, flags=re.S)
        if name.endswith("site-desk/index.html") or name.startswith("../"):
            if 'href="https://zenghui.online/"' not in stripped:
                problems.append("%s 无 JS 时缺少「回 zenghui.online」链接" % label)
            continue
        missing = [href for _, href in PORTAL_FALLBACK_LINKS if 'href="%s"' % href not in stripped]
        if missing:
            problems.append("%s 无 JS 时缺少分区链接：%s" % (label, missing))
    return problems


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="site/*.html 静态断言")
    parser.add_argument("--site", default=SITE_DIR, help="site 目录")
    parser.add_argument("--dist", default="", help="dist 对照目录")
    args = parser.parse_args(argv)

    dist_dir = args.dist or ec.resolve_src()
    if not dist_dir or not os.path.isdir(dist_dir):
        print("[ERR] 找不到 dist 对照目录，请用 --dist 指定", file=sys.stderr)
        return 2

    failures = 0
    print("site 目录：%s" % args.site)
    print("对照 dist：%s" % dist_dir)
    print("-" * 78)
    for name in NAV_ACTIVE:
        path = os.path.join(args.site, name)
        if not os.path.isfile(path):
            print("[MISS] %-26s 文件不存在" % name)
            failures += 1
            continue
        result = check_page(path, dist_dir)[0]
        status = "OK" if not result["problems"] else "FAIL"
        flag = ""
        if result["size"] > SIZE_TARGET:
            flag = "  ← 超过 14KB 目标"
        print("[%-4s] %-26s %6d B%s" % (status, name, result["size"], flag))
        for problem in result["problems"]:
            print("        ! %s" % problem)
        if result["problems"]:
            failures += 1

    # 8. 导航承载文案（真实挂载 nav.js）
    print("-" * 78)
    try:
        probe = probe_nav()
    except Exception as exc:  # noqa: BLE001
        print("[FAIL] 导航探针：%s" % exc)
        return 1
    if not probe.get("mounted"):
        print("[FAIL] nav.js 未产出 .nw-nav")
        failures += 1
    missing_labels = [label for label in NAV_LABELS if label not in probe.get("labels", [])]
    if missing_labels:
        print("[FAIL] 导航缺少分区文案：%s" % missing_labels)
        failures += 1
    else:
        print("[OK] 导航承载 %d 个分区文案：%s" % (len(probe["labels"]), " / ".join(probe["labels"])))
    if CARD_NAME not in probe.get("brand", ""):
        print("[FAIL] 导航标识缺少「%s」，实测 %r" % (CARD_NAME, probe.get("brand")))
        failures += 1
    else:
        print("[OK] 导航承载站点标识：%s" % probe["brand"])

    # 9. 无 JS 兜底导航（6 个门户页 + desk 门户 = 7 个页面）
    noscript_problems = check_noscript_nav()
    if noscript_problems:
        for problem in noscript_problems:
            print("[FAIL] %s" % problem)
        failures += len(noscript_problems)
    else:
        print("[OK] 剥掉 <script> 后 7 个页面仍有可点导航（6 页 3 分区 + desk 回门户链）")

    print("=" * 78)
    if failures:
        print("结论：FAIL（%d 项不通过）" % failures)
        return 1
    print("结论：%d 页静态断言全部通过，PASS" % len(NAV_ACTIVE))
    return 0


if __name__ == "__main__":
    sys.exit(main())
