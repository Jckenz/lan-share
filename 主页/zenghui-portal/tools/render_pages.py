# -*- coding: utf-8 -*-
"""模板 + content/*.json → site/*.html（6 页外壳渲染，验收 13 / PRD R13）。

依据：docs/ARCH.md §1.2 §2 §3.1 §6.3

做的事
----
1. 读 templates/page.html，填充 5 个注释槽位：HEAD / NAV / MAIN / FOOTER / LEGAL。
2. HEAD 槽位写 <title>（与旧页逐字相同）与 <meta name="description">。
3. NAV 槽位写 `<div data-nw-host data-variant="portal" data-active="…">`，
   is-active 由 content 里的 navActive 决定（home / personal / teach）。
4. MAIN 槽位：
   - index：首屏叙事块（kicker + 姓名 + 身份 + 一句话 + 入口 pill 组）
     → 「其他应用」区（行式卡，条目由 render-tools.js 运行时渲染）
     → 其余 sections（「关于与联系」用专用两列渲染）；
   - 其余 5 页按 h2（无 h2 时按 h3）切段。
   **页面 HTML 里不写死任何入口**：条目一律来自 assets/portal-tools.js，
   这里只为容器生成构建期 <noscript> 兜底（与运行时同一份配置）。
5. FOOTER 槽位内联 fragments/footer.html；LEGAL 槽位仅 index 内联
   fragments/legal-footer.html，其余页替换为空串（不留空壳节点）。
6. /assets/site.css → /assets/site.css?v=<ASSET_VER>；tokens.css / nav.css / nav.js 不加版本号（§6.3）。
7. 邮箱只有一个来源：content/index.json 的 `contact` 段（脚本内不再另写一份）。

用法：python tools/render_pages.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTENT_DIR = os.path.join(PROJECT_ROOT, "content")
SITE_DIR = os.path.join(PROJECT_ROOT, "site")
TEMPLATE = os.path.join(PROJECT_ROOT, "templates", "page.html")
FOOTER = os.path.join(PROJECT_ROOT, "fragments", "footer.html")
LEGAL = os.path.join(PROJECT_ROOT, "fragments", "legal-footer.html")
PORTAL_TOOLS_JS = os.path.join(PROJECT_ROOT, "assets", "portal-tools.js")
DOWNLOAD_DIR = os.path.join(PROJECT_ROOT, "downloads")

ASSET_VER = "20261127t"

# 输出文件 ← content 文件（顺序与 ARCH §2 一致）
PAGES = [
    ("index.html", "index.json"),
    ("personal.html", "personal.json"),
    ("personal_research.html", "personal_research.json"),
    ("personal_publications.html", "personal_publications.json"),
    ("personal_contact.html", "personal_contact.json"),
    ("teach.html", "teach.json"),
    # 工具箱（/tools/）：站内子目录页，nginx 的 try_files $uri $uri/ 直接命中 index.html
    ("tools/index.html", "tools.json"),
    ("tools/lan-share/index.html", "lan-share.json"),
    # 与工具箱同一套布局（pageType: toolbox），只是条目换一批
    ("games/index.html", "games.json"),
    ("family/index.html", "family.json"),
]

# 需要随站点一起发布的二进制（源文件 → site 内相对路径）。
# 源文件放 downloads/（不进 HTML 构建），构建时原样复制，避免 site/ 被清后丢包。
DOWNLOADS = [
    ("lan-share-1.0.0.zip", "tools/lan-share/lan-share-1.0.0.zip"),
]

# 网页直传的交互区（片段 + 两个本地脚本），只服务 /tools/lan-share/
DIRECT_APP = os.path.join(PROJECT_ROOT, "fragments", "direct-app.html")
WEB_DIR = os.path.join(PROJECT_ROOT, "web")
STATIC_COPIES = [
    ("direct/qrcode.min.js", "tools/lan-share/qrcode.min.js"),
    ("direct/direct.js", "tools/lan-share/direct.js"),
]

# 整目录原样发布（不套模板、不改内容）：二维码生成器就是一个自包含的小页面
STATIC_DIRS = [
    ("qrcode", "tools/qrcode"),
    ("play", "tools/play"),
]

# 站点名（拼在 title/description 里；分区名一律取自 assets/site-nav.js 的 label）
SITE_NAME = "曾辉的个人数字空间"
SITE_NAV_JS = os.path.join(PROJECT_ROOT, "assets", "site-nav.js")

# 面向访客的文案改写（迁移基线 content/*.json 保持不变，只在渲染时改口径）：
# 目的：去掉「三大 / 三个 / 两大」这类写死数量的表述，加分区时不用再改文案。
COPY_REWRITES = {
    "三大模块，覆盖个人、家庭与教学场景": "按场景分区，各自独立维护",
}

# 功能模块卡片的图标（内联 SVG，24×24 / stroke:currentColor / fill:none / 1.8）
# 首页已改用 pill + 行式卡，这里保留给其它页可能出现的 tag:"cards" 块。
CARD_ICONS = {
    "personal.html":
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
        '<circle cx="12" cy="8" r="3.6"/><path d="M5 20c0-3.6 3.1-5.6 7-5.6s7 2 7 5.6"/></svg>',
    "teach.html":
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
        '<path d="M4 5.6A1.6 1.6 0 0 1 5.6 4H11v16H5.6A1.6 1.6 0 0 1 4 18.4z"/>'
        '<path d="M20 5.6A1.6 1.6 0 0 0 18.4 4H13v16h5.4A1.6 1.6 0 0 0 20 18.4z"/></svg>',
}

# 「离开本站」的 ↗ 图标（与 assets/render-tools.js 的 ICONS.ext 同一条路径）
EXT_ICON = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
    '<path d="M14 4h6v6"/><path d="M20 4 11 13"/>'
    '<path d="M18 13.6V19a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5.4"/></svg>'
)
LEAVE_HINT = "（离开本站，进入子站）"
LEAVE_HINT_NEW_TAB = "（在新窗口打开，离开本站）"

# 站内入口的 › 箭头（与 assets/render-tools.js 的 ICONS.chevron 同一条路径）
CHEVRON_ICON = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">'
    '<path d="M9 5.5 15.5 12 9 18.5"/></svg>'
)

# 首页固定文案（入口本身一律来自 portal-tools.js）
# kicker 与「其他应用」的说明行已按设计基准 v1 删掉（见 docs/设计基准-主页.md §十 A2/B2）
APPS_TITLE = "其他应用"
CONTACT_TITLE = "关于与联系"

BRAND_TEXT = "曾辉 · 个人数字空间"

SLOTS = ("HEAD", "NAV", "MAIN", "FOOTER", "LEGAL")


# --------------------------------------------------------------------------
# 单块渲染
# --------------------------------------------------------------------------
def chip_items(html_text: str) -> list:
    """把 chips 块里以「 · 」连起来的文案拆回单项。"""
    return [part for part in html_text.split(" · ") if part]


def rewrite_copy(text: str) -> str:
    """渲染期改写不含计数的访客文案（JSON 基线不动，便于 verify_content 继续 diff=0）。"""
    for old, new in COPY_REWRITES.items():
        text = text.replace(old, new)
    return text


def render_block(block: dict) -> str:
    """渲染一个正文块；返回 HTML 片段（可为空串）。"""
    tag = block.get("tag", "")
    kind = block.get("kind", "")
    html_text = block.get("html", "")

    if tag == "cards":
        return render_cards(block.get("items", []))
    if kind == "deco":
        return '<p class="pg-deco">%s</p>' % html_text
    if kind == "chips":
        items = chip_items(html_text)
        if not items:
            return ""
        return '<ul class="pg-chips">%s</ul>' % "".join("<li>%s</li>" % item for item in items)
    if tag in ("h1", "h2", "h3", "h4"):
        return "<%s>%s</%s>" % (tag, rewrite_copy(html_text), tag)
    if tag in ("p",):
        return "<p>%s</p>" % rewrite_copy(html_text)
    if tag in ("ul", "ol", "blockquote"):
        return "<%s>%s</%s>" % (tag, html_text, tag)
    return ""


def render_cards(items: list) -> str:
    """卡片网格（tag:"cards"）：ul.pg-cards > li > a.pg-card。首页已不再使用。"""
    if not items:
        return ""
    rows = []
    for item in items:
        href = item.get("href", "#")
        parts = ['<li><a class="pg-card" href="%s">' % href]
        # 按标题+链接双匹配，避免子页同名卡片误吃图标
        icon = CARD_ICONS.get(href) if item.get("title") in ("个人主页", "教学资源") else None
        if icon:
            parts.append('<span class="pg-card__icon">%s</span>' % icon)
        title = item.get("title", "")
        if title:
            parts.append('<h3 class="pg-card__title">%s</h3>' % title)
        desc = item.get("desc", "")
        if desc:
            parts.append('<p class="pg-card__desc">%s</p>' % desc)
        tags = item.get("tags", [])
        if tags:
            parts.append('<ul class="pg-chips">%s</ul>'
                         % "".join("<li>%s</li>" % tag for tag in tags))
        more = item.get("more", "")
        if more:
            # 必须吃到 .pg-card__more 的样式，不能是裸 span
            parts.append('<span class="pg-card__more">%s →</span>' % more)
        parts.append("</a></li>")
        rows.append("".join(parts))
    return '<ul class="pg-cards">%s</ul>' % "".join(rows)


def render_blocks(blocks: list) -> str:
    return "".join(render_block(block) for block in blocks)


# --------------------------------------------------------------------------
# 分段与整页
# --------------------------------------------------------------------------
def split_sections(blocks: list) -> list:
    """按 h2 切段；整页没有 h2 时按 h3 切段。返回 [(title_block|None, [blocks])]。"""
    has_h2 = any(block.get("tag") == "h2" for block in blocks)
    split_tag = "h2" if has_h2 else "h3"

    sections = []
    current_title = None
    current_body = []
    for block in blocks:
        if block.get("tag") == split_tag:
            sections.append((current_title, current_body))
            current_title = block
            current_body = []
        else:
            current_body.append(block)
    sections.append((current_title, current_body))

    return [section for section in sections if section[0] is not None or section[1]]


def render_section(title_block, body_blocks: list) -> str:
    """一个 .pg-sec；有标题时用 pg-sec__title。

    正文进 .pg-prose（限宽 46em 便于阅读），卡片网格放在 prose **外面**，
    否则会被 46em 挤成两列、把整页高度顶起来。
    """
    prose_blocks = [block for block in body_blocks if block.get("tag") != "cards"]
    card_blocks = [block for block in body_blocks if block.get("tag") == "cards"]

    prose = render_blocks(prose_blocks)
    cards = render_blocks(card_blocks)
    if title_block is None and not prose.strip() and not cards.strip():
        return ""

    parts = ['<section class="pg-sec"><div class="pg-wrap">']
    if title_block is not None:
        parts.append('<h2 class="pg-sec__title">%s</h2>' % title_block.get("html", ""))
    if prose.strip():
        parts.append('<div class="pg-prose">%s</div>' % prose)
    if cards.strip():
        parts.append(cards)
    parts.append("</div></section>")
    return "".join(parts)


def render_contact_section(title_block, body_blocks: list, data: dict) -> str:
    """「关于与联系」：左 prose / 右邮箱（邮箱只从 content/index.json 的 contact 段来）。"""
    contact = data.get("contact") or {}
    email = contact.get("email", "")
    if not email:
        return render_section(title_block, body_blocks)
    label = contact.get("label", "邮箱 · EMAIL")
    return (
        '<section class="pg-sec" id="contact" aria-labelledby="contact-title"><div class="pg-wrap">'
        '<h2 class="pg-sec__title" id="contact-title">%s</h2>'
        '<div class="pg-contact">'
        '<div class="pg-contact__body">%s</div>'
        '<div class="pg-contact__side">'
        '<p class="pg-contact__label">%s</p>'
        '<a class="pg-contact__mail" href="mailto:%s">%s</a>'
        '</div></div></div></section>'
        % (title_block.get("html", CONTACT_TITLE), render_blocks(body_blocks), label, email, email)
    )


# --------------------------------------------------------------------------
# 入口区（构建期 noscript 兜底：与运行时同一份配置）
# --------------------------------------------------------------------------
def zone_entries(zone: str) -> list:
    """取总门户里落在某个 zone 的条目（primary → 首屏 pill；apps → 其他应用）。"""
    entries = [item for item in load_portal_entries()
               if "portal" in (item.get("scope") or []) and item.get("zone") == zone]
    entries.sort(key=lambda item: item.get("order", 999))
    return entries


def entry_href(item: dict) -> str:
    """需登录的条目直达登录页（loginHref），否则走原目标。"""
    if item.get("auth") and item.get("loginHref"):
        return item["loginHref"]
    return item.get("href", "#")


def newtab_attrs(item: dict) -> str:
    """newTab:true → target 与 rel 成对出现；false → 空串（同窗）。

    打开方式只看 newTab；external 只管是否渲染 ↗。两者互不代表。
    """
    if item.get("newTab") is True:
        return ' target="_blank" rel="noopener noreferrer"'
    return ""


def primary_noscript() -> str:
    """首屏 pill 组的无 JS 兜底：容器本身是 flex，故只放 <a>，不套 <ul>。"""
    entries = zone_entries("primary")
    if not entries:
        return ""
    pills = []
    for index, item in enumerate(entries):
        cls = "pg-pill pg-pill--primary" if index == 0 else "pg-pill pg-pill--ghost"
        label = item.get("title", "")
        if item.get("auth"):
            cls += " pg-pill--locked"
            label += "（需登录）"
        pills.append('<a class="%s" href="%s"%s>%s</a>'
                     % (cls, entry_href(item), newtab_attrs(item), label))
    return "<noscript>%s</noscript>" % "".join(pills)


def apps_chips_noscript(item: dict) -> str:
    """子应用 chip 行的无 JS 兜底（与 render-tools.js 的 chipHTML 同结构）。"""
    children = sorted(item.get("children") or [], key=lambda child: child.get("order", 999))
    if not children:
        return ""
    rows = []
    for child in children:
        attrs = ' class="pg-app__chip" href="%s"' % child.get("href", "#")
        if child.get("newTab") is True:
            attrs += ' target="_blank" rel="noopener noreferrer"'
        html = "<li><a%s>%s" % (attrs, child.get("label") or child.get("title", ""))
        if child.get("external"):
            hint = LEAVE_HINT_NEW_TAB if child.get("newTab") is True else LEAVE_HINT
            html += '<span class="u-sr-only">%s</span>' % hint
        html += "</a></li>"
        rows.append(html)
    return ('<ul class="pg-app__chips" aria-label="%s子应用">%s</ul>'
            % (item.get("title", ""), "".join(rows)))


def apps_noscript() -> str:
    """「其他应用」卡的无 JS 兜底：卡头（栏目名 + 箭头）+ 子应用 chip 行。

    newTab:true 的条目补 target="_blank" + rel="noopener noreferrer"（与运行时一致），
    sr-only 文案随打开方式切换；无 JS 时这两条信息都不能丢。

    结构只用 ul/li/span/a：check_config.py 的容器扫描按 `</div>` 截断，
    noscript 里一旦出现 <div> 就会被切半、误报「容器里写死了条目」。
    """
    entries = zone_entries("apps")
    if not entries:
        return ""
    rows = []
    for item in entries:
        attrs = ' class="pg-app" href="%s"' % entry_href(item)
        if item.get("newTab") is True:
            attrs += ' target="_blank" rel="noopener noreferrer"'
        arrow = EXT_ICON if item.get("external") else CHEVRON_ICON
        html = '<li class="pg-app-card"><a%s>' % attrs
        html += ('<span class="pg-app__title">%s</span>'
                 '<span class="pg-app__go" aria-hidden="true">%s</span>'
                 % (item.get("title", ""), arrow))
        if item.get("external"):
            hint = LEAVE_HINT_NEW_TAB if item.get("newTab") is True else LEAVE_HINT
            html += '<span class="u-sr-only">%s</span>' % hint
        html += "</a>"
        chips = apps_chips_noscript(item)
        if chips:
            html += chips
        elif item.get("desc"):
            html += '<p class="pg-app__desc">%s</p>' % item.get("desc", "")
        html += "</li>"
        rows.append(html)
    return '<noscript><ul class="pg-apps">%s</ul></noscript>' % "".join(rows)


def render_hero(card: dict) -> str:
    """首屏：单列叙事 + 入口 pill（条目由 render-tools.js 运行时渲染）。

    card.ctas 已废弃为 []：入口只在 assets/portal-tools.js 里定义，页面模板不再写死。
    kicker（原「个人数字空间」小字）已于 2026-11-27 按设计基准 v1 删掉：
    它与 tagline「学术展示、生活记录与教学资料的个人空间」说的是同一件事。
    """
    return (
        '<section class="pg-hero"><div class="pg-wrap"><div class="pg-hero__inner">'
        '<h1 class="pg-hero__name">%s</h1>'
        '<p class="pg-hero__role">%s</p>'
        '<p class="pg-hero__tagline">%s</p>'
        '<div class="pg-hero__ctas" data-pt-scope="portal" data-pt-mode="primary">%s</div>'
        '</div></div></section>'
        % (card.get("name", ""), card.get("role", ""), card.get("tagline", ""),
           primary_noscript())
    )


def render_apps_section() -> str:
    """「其他应用」区：容器留空，条目由 render-tools.js 按配置在运行时渲染（验收 10）；
    noscript 里放构建期兜底卡片，保证 JS 不可用时访客仍能一次点击进子站。

    说明行（原「站主的其他站点与小工具，同属 zenghui.online」）按设计基准 v1 删除：
    卡片自带栏名与子项，这一句是复述；标题保留，页脚的「其他应用」还指向这里。
    """
    return (
        '<section class="pg-sec" id="apps" aria-labelledby="apps-title"><div class="pg-wrap">'
        '<h2 class="pg-sec__title" id="apps-title">%s</h2>'
        '<div data-pt-scope="portal" data-pt-mode="apps">%s</div>'
        '</div></section>' % (APPS_TITLE, apps_noscript())
    )


# --------------------------------------------------------------------------
# 工具箱（/tools/）：页头 + 工具卡 + 下载区 + 步骤 + 常见问题
# 依据：content/tools.json、content/lan-share.json
# --------------------------------------------------------------------------
def load_fragment(path: str) -> str:
    """读一个 HTML 片段（构建期并入 MAIN 槽位，片段里的注释由 render_page 统一剥掉）。"""
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def render_page_head(data: dict) -> str:
    """工具页统一页头：kicker → h1 → 一句话说明（与首屏同一套排版语言）。

    kickerHref（可选）：kicker 变成回程链接（工具页用它替代页尾的「返回工具箱」）。
    """
    parts = ['<section class="pg-head"><div class="pg-wrap">']
    if data.get("kicker"):
        kicker = data["kicker"]
        if data.get("kickerHref"):
            kicker = '<a href="%s">← %s</a>' % (data["kickerHref"], kicker)
        parts.append('<p class="pg-head__kicker">%s</p>' % kicker)
    parts.append('<h1 class="pg-head__title">%s</h1>' % data.get("heading", ""))
    if data.get("lead"):
        parts.append('<p class="pg-head__lead">%s</p>' % data["lead"])
    parts.append("</div></section>")
    return "".join(parts)


def toolbox_children(data: dict) -> list:
    """栏目页的子项清单：与首页 chip 同一份数据（portal-tools.js 里父条目的 children）。

    portalId 缺失、匹配不到、children 为空时**直接抛错**：静默渲染出空列表只会产出一个
    空栏目页，构建不报、上线才发现。
    """
    portal_id = data.get("portalId")
    if not portal_id:
        raise ValueError("content/%s 缺少 portalId，取不到子项清单" % data.get("file", "?"))
    for entry in load_portal_entries():
        if entry.get("id") != portal_id:
            continue
        children = entry.get("children") or []
        if not children:
            raise ValueError("portal-tools.js 的 %s 没有 children，栏目页会是空的" % portal_id)
        return sorted(children, key=lambda child: child.get("order", 999))
    raise ValueError("portal-tools.js 里没有 id=%s 的条目" % portal_id)


def render_toolbox(data: dict) -> str:
    """栏目页（工具箱 / 游戏 / 管管吧）：工具卡列表。条目来自 portal-tools.js 的 children。"""
    rows = []
    for item in toolbox_children(data):
        tags = item.get("tags") or []
        # 打开方式只看 newTab（与首页、与 portal-tools.js 的规则一致）
        ext = ' target="_blank" rel="noopener noreferrer"' if item.get("newTab") is True else ""
        row = ['<li><a class="pg-tool" href="%s"%s>' % (item.get("href", "#"), ext)]
        row.append('<h2 class="pg-tool__title">%s</h2>' % item.get("title", ""))
        row.append('<p class="pg-tool__desc">%s</p>' % item.get("desc", ""))
        if tags:
            row.append('<ul class="pg-chips">%s</ul>'
                       % "".join("<li>%s</li>" % tag for tag in tags))
        row.append('<span class="pg-tool__go">打开 %s</span>'
                   % ("↗" if item.get("external") else "→"))
        if item.get("newTab") is True:
            row.append('<span class="u-sr-only">%s</span>' % LEAVE_HINT_NEW_TAB)
        row.append("</a></li>")
        rows.append("".join(row))

    body = []
    if rows:
        body.append('<ul class="pg-tool-list">%s</ul>' % "".join(rows))
    if data.get("note"):
        body.append('<p class="pg-note">%s</p>' % data["note"])
    return (render_page_head(data)
            + '<section class="pg-sec"><div class="pg-wrap">%s</div></section>' % "".join(body))


def render_tool_page(data: dict) -> str:
    """单个工具页：交互区（可选）→ 下载 → 「使用说明」折叠 → 返回。

    页面只留标题 + 一句极短的说明：怎么用 / 常见问题 / 已知限制全部收进一个默认
    折叠的 <details>（2026-11-27 定：没人读长文案，写多了反而不信）。
    """
    parts = [render_page_head(data)]
    app = data.get("app") or ""

    # 网页直传这类「应用型」工具：把交互区插在页头下面，脚本自己在片段里引
    if app == "direct":
        parts.append(load_fragment(DIRECT_APP))

    download = data.get("download") or {}
    if download.get("href") or download.get("title"):
        buttons = []
        if download.get("href"):
            size = "（%s）" % download["size"] if download.get("size") else ""
            # download 属性给中文文件名：URL 保持 ASCII，落盘仍是「局域网传文件-绿色版.zip」
            cls = "pg-pill pg-pill--ghost" if app else "pg-pill pg-pill--primary"
            buttons.append('<a class="%s" href="%s" download="%s">%s%s</a>'
                           % (cls, download["href"], download.get("filename", ""),
                              download.get("label", "下载"), size))
        meta = download.get("meta") or []
        meta_html = ('<p class="pg-dl__meta">%s</p>'
                     % "".join("<span>%s</span>" % item for item in meta)) if meta else ""
        head_html = ('<h2 class="pg-sec__title">%s</h2>' % download["title"]) if download.get("title") else ""
        parts.append('<section class="pg-sec pg-sec--tight"><div class="pg-wrap">%s'
                     '<div class="pg-dl"><div class="pg-dl__row">%s</div>%s</div>'
                     '</div></section>' % (head_html, "".join(buttons), meta_html))

    # 使用说明：默认折叠；展开后就是完整的操作文档
    doc = data.get("doc") or {}
    body = []
    steps = doc.get("steps") or []
    if steps:
        body.append('<h3 class="pg-doc__title">%s</h3><ol class="pg-steps">%s</ol>'
                    % (doc.get("stepsTitle", "怎么用"),
                       "".join("<li>%s</li>" % step for step in steps)))
    faq = doc.get("faq") or []
    if faq:
        body.append('<h3 class="pg-doc__title">常见问题</h3><div class="pg-faq">%s</div>'
                    % "".join('<details><summary>%s</summary><p>%s</p></details>'
                              % (item.get("q", ""), item.get("a", "")) for item in faq))
    limits = doc.get("limits") or []
    if limits:
        body.append('<h3 class="pg-doc__title">已知限制</h3>'
                    '<div class="pg-prose"><ul>%s</ul></div>'
                    % "".join("<li>%s</li>" % item for item in limits))
    if doc.get("note"):
        body.append('<p class="pg-note">%s</p>' % doc["note"])
    if body:
        parts.append('<section class="pg-sec pg-sec--tight"><div class="pg-wrap">'
                     '<details class="pg-doc"><summary>%s</summary>'
                     '<div class="pg-doc__body">%s</div></details>'
                     '</div></section>' % (doc.get("title", "使用说明"), "".join(body)))

    tail = []
    if data.get("note"):
        tail.append('<p class="pg-note">%s</p>' % data["note"])
    back = data.get("back") or {}
    if back.get("href"):
        tail.append('<p class="pg-back"><a href="%s">← %s</a></p>'
                    % (back["href"], back.get("label", "返回")))
    if tail:
        parts.append('<section class="pg-sec"><div class="pg-wrap">%s</div></section>'
                     % "".join(tail))
    return "".join(parts)


def load_site_nav() -> list:
    """用 Node 读 assets/site-nav.js —— 加分区只改那个文件。"""
    script = (
        "const fs=require('fs'),vm=require('vm');"
        "const ctx={window:{}};ctx.window.window=ctx.window;vm.createContext(ctx);"
        "vm.runInContext(fs.readFileSync(process.argv[2],'utf8'),ctx);"
        "process.stdout.write(JSON.stringify(ctx.window.SITE_NAV));"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as handle:
        handle.write(script)
        path = handle.name
    try:
        result = subprocess.run(["node", path, SITE_NAV_JS], capture_output=True, check=False, timeout=60)
    finally:
        os.unlink(path)
    if result.returncode != 0:
        raise RuntimeError("读取 site-nav.js 失败：%s" % result.stderr.decode("utf-8", "replace")[:300])
    return json.loads(result.stdout.decode("utf-8"))


def nav_label(nav_id: str) -> str:
    for item in load_site_nav():
        if item.get("id") == nav_id:
            return item.get("label", "")
    return ""


def load_portal_entries() -> list:
    """用 Node 读 assets/portal-tools.js，拿到与运行时完全同一份配置（单一数据源）。"""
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
        result = subprocess.run(["node", path, PORTAL_TOOLS_JS], capture_output=True, check=False, timeout=60)
    finally:
        os.unlink(path)
    if result.returncode != 0:
        raise RuntimeError("读取 portal-tools.js 失败：%s" % result.stderr.decode("utf-8", "replace")[:300])
    return json.loads(result.stdout.decode("utf-8"))


def render_main(data: dict, is_index: bool) -> str:
    # 工具箱两页走专用版式（不进 blocks 分段那套）
    if data.get("pageType") == "toolbox":
        return render_toolbox(data)
    if data.get("pageType") == "tool":
        return render_tool_page(data)

    blocks = data.get("blocks", [])
    parts = []

    if is_index:
        parts.append(render_hero(data.get("card", {})))
        # 「其他应用」固定紧跟首屏，其余正文段落依次排在后面
        parts.append(render_apps_section())

    for title_block, body in split_sections(blocks):
        if is_index and title_block is not None and title_block.get("html") == CONTACT_TITLE:
            parts.append(render_contact_section(title_block, body, data))
            continue
        parts.append(render_section(title_block, body))

    return "\n".join(part for part in parts if part)


def nav_fallback(active: str) -> str:
    """无 JS 时的兜底导航（放在导航宿主内的 <noscript> 里），条目同样来自 SITE_NAV。"""
    items = []
    for item in load_site_nav():
        current = ' aria-current="page"' if item.get("id") == active else ""
        items.append('<li><a href="%s"%s>%s</a></li>'
                     % (item.get("href", "/"), current, item.get("label", "")))
    return ('<noscript><div class="nw-fallback">'
            '<p class="nw-fallback__brand">%s</p>'
            '<ul class="nw-fallback__list">%s</ul>'
            '</div></noscript>' % (BRAND_TEXT, "".join(items)))


def render_nav_slot(active: str) -> str:
    """导航宿主：JS 渲染导航；noscript 里放静态兜底链接。"""
    return ('<div data-nw-host data-variant="portal" data-active="%s">%s</div>'
            % (active, nav_fallback(active)))


def render_page(template: str, footer: str, legal: str, data: dict, out_name: str) -> str:
    is_index = out_name == "index.html"
    nav_active = data.get("navActive", "home")
    title = data.get("title", "")

    # title 保持与旧页逐字一致（验收 13 要求 URL/title 保真），内容来自 content/*.json；
    # description 改为「分区名 + 站点名」生成，加分区不用再改脚本。
    label = nav_label(nav_active) or SITE_NAME
    # 工具页不在顶部导航里，分区名拿不到 → 由 content 直接给 description
    description = data.get("description") or ("%s · %s" % (label, SITE_NAME))
    if is_index and data.get("card", {}).get("tagline"):
        description += "。" + data["card"]["tagline"]
    head = ('<title>%s</title>\n<meta name="description" content="%s">'
            % (title, description))
    nav = render_nav_slot(nav_active)
    main = render_main(data, is_index)
    legal_html = legal.strip() if is_index else ""

    payload = {
        "HEAD": head,
        "NAV": nav,
        "MAIN": main,
        "FOOTER": footer.strip(),
        "LEGAL": legal_html,
    }

    html = template
    for slot in SLOTS:
        marker = "<!--%s-->" % slot
        if marker not in html:
            raise ValueError("模板缺少槽位 %s" % marker)
        html = html.replace(marker, payload[slot], 1)

    # 只给 site.css 加版本号（精确匹配 link 标签，避免误改注释或其它引用）
    html = html.replace('href="/assets/site.css"', 'href="/assets/site.css?v=%s"' % ASSET_VER)
    # 运行时脚本同样加版本号：/assets/ 曾按 immutable 长缓存，不带版本号会导致旧 JS 永不更新
    html = html.replace("__ASSET_VER__", ASSET_VER)

    # 上线产物不带任何 HTML 注释：模板/片段的说明文字只留在仓库里
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    html = re.sub(r"[ \t]+\n", "\n", html)
    html = re.sub(r"\n{3,}", "\n\n", html)
    html = html.replace("<!DOCTYPE html>\n\n", "<!DOCTYPE html>\n")

    # 占位符残留自检
    leftover = re.findall(r"<!--(?:%s)-->" % "|".join(SLOTS), html)
    if leftover:
        raise ValueError("槽位未替换干净：%s" % leftover)
    return html


def main(argv=None) -> int:
    if not os.path.isfile(TEMPLATE):
        print("[ERR] 缺少模板 %s" % TEMPLATE, file=sys.stderr)
        return 2

    with open(TEMPLATE, "r", encoding="utf-8") as handle:
        template = handle.read()
    with open(FOOTER, "r", encoding="utf-8") as handle:
        footer = handle.read()
    with open(LEGAL, "r", encoding="utf-8") as handle:
        legal = handle.read()

    os.makedirs(SITE_DIR, exist_ok=True)

    total = 0
    for out_name, content_name in PAGES:
        content_path = os.path.join(CONTENT_DIR, content_name)
        if not os.path.isfile(content_path):
            print("[ERR] 缺少内容文件 %s（先跑 tools/extract_content.py）" % content_path, file=sys.stderr)
            return 2
        with open(content_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)

        html = render_page(template, footer, legal, data, out_name)
        target = os.path.join(SITE_DIR, out_name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(html)

        size = len(html.encode("utf-8"))
        total += size
        print("[OK] %-26s %6d B  title=%s" % (out_name, size, data.get("title", "")))

    # 随站点发布的二进制（安装包）：源在 downloads/，这里原样复制到 site/ 对应目录
    for src_name, rel_target in DOWNLOADS:
        src = os.path.join(DOWNLOAD_DIR, src_name)
        if not os.path.isfile(src):
            print("[ERR] 缺少下载文件 %s（放在 %s）" % (src, DOWNLOAD_DIR), file=sys.stderr)
            return 2
        dst = os.path.join(SITE_DIR, rel_target)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        print("[OK] %-26s %6.1f MB" % (rel_target, os.path.getsize(dst) / 1048576.0))

    # 网页直传的本地脚本：源在 web/，复制到 site/tools/lan-share/（同源加载，不引第三方）
    for src_name, rel_target in STATIC_COPIES:
        src = os.path.join(WEB_DIR, src_name)
        if not os.path.isfile(src):
            print("[ERR] 缺少脚本 %s" % src, file=sys.stderr)
            return 2
        dst = os.path.join(SITE_DIR, rel_target)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        print("[OK] %-26s %6.1f KB" % (rel_target, os.path.getsize(dst) / 1024.0))

    # 整目录发布（如二维码生成器）：源在 web/<name>/，原样拷进 site/<目标>/
    for src_name, rel_target in STATIC_DIRS:
        src = os.path.join(WEB_DIR, src_name)
        if not os.path.isdir(src):
            print("[ERR] 缺少静态目录 %s" % src, file=sys.stderr)
            return 2
        dst = os.path.join(SITE_DIR, rel_target)
        shutil.copytree(src, dst, dirs_exist_ok=True)
        count = sum(len(files) for _root, _dirs, files in os.walk(dst))
        print("[OK] %-26s %d 个文件" % (rel_target + "/", count))

    print("[SUM] %d 页合计 %d B（单页上限 40KB，目标 ≤14KB；ASSET_VER=%s）"
          % (len(PAGES), total, ASSET_VER))
    return 0


if __name__ == "__main__":
    sys.exit(main())
