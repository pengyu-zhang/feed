"""Render the pure-Chinese static Feed site from data/ into site/.

Pages: index.html (latest day), <date>.html (every day), archive.html, sources.html.
Shares the same frame, tab bar and colour-scheme preference as pengyu-zhang.github.io.
"""

import base64
import hashlib
import re
import shutil
import sys
from datetime import date as Date
from html import escape

from common import (
    DAYS,
    ROOT,
    SITE,
    STATUS_FILE,
    VIDEO_STATUS_FILE,
    VIDEOS,
    load_json,
    load_yaml,
    local_date,
)

WEEKDAY_ZH = "一二三四五六日"
MOON = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>'
)
SUN = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="5"/>'
    '<line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/>'
    '<line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/>'
    '<line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/>'
    '<line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg>'
)
ARROW = (
    '<svg class="back-to-top__icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="12" y1="19" x2="12" y2="5"/>'
    '<polyline points="5 12 12 5 19 12"/></svg>'
)

PREPAINT = """<script>(function(){var r=document.documentElement;r.className=r.className.replace(/\\bno-js\\b/,'js');
window.syncThemeColor=function(t){var m=document.querySelectorAll('meta[name="theme-color"]');
for(var i=0;i<m.length;i++){var s=t||(m[i].media.indexOf('dark')>-1?'dark':'light');m[i].setAttribute('content',s==='dark'?'#151410':'#f4f1ea');}};
var t=null;try{t=localStorage.getItem('theme');}catch(e){}
if(t==='light'||t==='dark'){document.querySelector('meta[name="color-scheme"]').content=t;window.syncThemeColor(t);}})();</script>"""

DESCRIPTION = "鹏宇的每日阅读摘要：博客和 YouTube 视频的中文转述。"
INTRO = (
    "我给自己做的阅读页，用来跟上科技和 AI 的前沿动态。"
    "每天早上自动收集一批博客和 YouTube 频道的新内容，由模型写成中文摘要。只转述原文，不加评价。"
)
INTRO_EN = (
    "A personal reading page I made to follow updates in tech and AI. "
    "New posts from selected blogs and YouTube channels are collected every morning "
    "and summarised in Chinese by a model. The summaries report the source and add no opinion."
)

SITE_TABS = [
    ("/", "Home"),
    ("/experience/", "Experience"),
    ("/publications/", "Publications"),
    ("/beyond/", "Beyond"),
]
RECENT = []
SOURCE_LANG = {}
_CJK = re.compile(r"[\u3400-\u9fff]")


def hidden(text):
    return f'<span class="visually-hidden">{escape(text)}</span>'


def lang_attr(text, source=None):
    lang = SOURCE_LANG.get(source) or ("zh" if _CJK.search(text) else "en")
    return f' lang="{escape(lang)}"'


def date_label(iso):
    d = Date.fromisoformat(iso)
    return f"{d.month} 月 {d.day} 日 周{WEEKDAY_ZH[d.weekday()]}"


def theme_button(where):
    return (
        f'<button type="button" class="icon-btn theme-toggle theme-toggle--{where}">'
        f'<span class="theme-toggle__action theme-toggle__action--dark">{MOON}{hidden("切换到暗色")}</span>'
        f'<span class="theme-toggle__action theme-toggle__action--light">{SUN}{hidden("切换到亮色")}</span>'
        "</button>"
    )


# IBM Plex Sans SC: inline only the unicode-range chunks needed by each page
_FACE = re.compile(r"@font-face\{[^}]*\}")
_RANGE = re.compile(r"U\+([0-9A-Fa-f]+)(?:-([0-9A-Fa-f]+))?")
_SC_RULES, _SC_INDEX = [], {}


def load_sc_faces():
    _SC_RULES.clear()
    _SC_INDEX.clear()
    css = (ROOT / "assets" / "fonts" / "plex-sans-sc.css").read_text(encoding="utf-8")
    chunk = lambda rule: re.search(r"-(\d+)\.woff2", rule).group(1)
    for n, rule in enumerate(sorted(_FACE.findall(css), key=chunk)):
        for lo, hi in _RANGE.findall(rule.split("unicode-range:", 1)[1]):
            for cp in range(int(lo, 16), int(hi or lo, 16) + 1):
                _SC_INDEX.setdefault(cp, []).append(n)
        rule = rule.replace('local("IBM Plex Sans SC"),', "").replace('url("sc/', 'url("assets/fonts/sc/')
        _SC_RULES.append(rule)


def sc_faces(html):
    used = set()
    for ch in set(html):
        used.update(_SC_INDEX.get(ord(ch), ()))
    return "".join(_SC_RULES[n] for n in sorted(used))


def feed_side(active):
    pages = [("archive.html", "全部日期"), ("sources.html", "来源")]
    if RECENT:
        pages.insert(0, ("./", date_label(RECENT[0])))
    links = []
    for href, label in pages:
        cur = ' aria-current="page"' if href == active else ""
        links.append(f'<li><a href="{href}"{cur}>{escape(label)}</a></li>')
    return (
        '<div class="feed-side card">'
        '<div class="feed-side__top"><h1 class="feed-side__title">每日阅读摘要</h1>'
        f'<div class="feed-side__controls">{theme_button("side")}</div></div>'
        f'<p class="feed-side__intro">{escape(INTRO)}</p>'
        f'<p class="feed-side__intro" lang="en">{escape(INTRO_EN)}</p>'
        f'<nav class="feed-side__pages" aria-label="Feed"><ul class="feed-side__links" role="list">{"".join(links)}</ul></nav></div>'
    )


APP_JS = (ROOT / "assets" / "app.js").read_text(encoding="utf-8")
assert "</script" not in APP_JS


def csp_meta(html):
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(s.encode("utf-8")).digest()).decode() + "'"
        for s in scripts
    )
    policy = f"script-src {hashes}; object-src 'none'; base-uri 'none'"
    return f'<meta http-equiv="Content-Security-Policy" content="{policy}">'


def page(title, active, body):
    site_tabs = "".join(f'<li><a class="tabbar__tab" href="{href}">{label}</a></li>' for href, label in SITE_TABS)
    cur = "page" if active == "./" else "true"
    site_tabs += f'<li><a class="tabbar__tab" href="./" aria-current="{cur}">Feed</a></li>'
    html = f"""<!doctype html>
<html lang="zh-CN" class="no-js">
<head>
<meta charset="utf-8">
<!--csp-->
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="text-scale" content="scale">
<title>{escape(title)} | Pengyu Zhang</title>
<meta name="description" content="{escape(DESCRIPTION)}">
<meta name="robots" content="noindex">
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f4f1ea">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#151410">
<meta name="color-scheme" content="light dark">
{PREPAINT}
<link rel="preload" href="assets/fonts/ibm-plex-sans-latin-var.woff2" as="font" type="font/woff2" crossorigin>
<!--sc-faces-->
<link rel="stylesheet" href="assets/style.css">
<link rel="icon" type="image/png" sizes="32x32" href="/images/favicon-32x32.png">
<link rel="icon" type="image/png" sizes="16x16" href="/images/favicon-16x16.png">
<link rel="apple-touch-icon" sizes="180x180" href="/images/apple-touch-icon.png">
</head>
<body>
<a class="skip-link" href="#content">跳到正文</a>
<div id="main" class="layout">
<aside class="layout__left">{feed_side(active)}</aside>
<main id="content" class="layout__center">
<nav class="tabbar" aria-label="Primary">
<ul class="tabbar__tabs" role="list">{site_tabs}</ul>
{theme_button("bar")}
</nav>
{body}
</main>
<footer class="site-footer">摘要由模型生成，可能有误，以原文为准。每条都附原文链接。</footer>
</div>
<button type="button" id="back-to-top" class="back-to-top">{ARROW}{hidden("回到顶部")}</button>
<script>{APP_JS}</script>
</body>
</html>
"""
    html = html.replace("<!--sc-faces-->", f"<style>{sc_faces(html)}</style>", 1)
    return html.replace("<!--csp-->", csp_meta(html), 1)


def paragraphs(items):
    if isinstance(items, str):
        items = [x.strip() for x in re.split(r"\n\s*\n", items) if x.strip()]
    return "".join(f"<p>{escape(x)}</p>" for x in items)


def four_parts(it):
    bg = (it.get("background_zh") or "").strip()
    pts = it.get("points_zh") or []
    end = (it.get("conclusion_zh") or "").strip()
    parts = []
    if bg:
        parts.append(f'<p><b class="tag">背景：</b>{escape(bg)}</p>')
    if pts:
        parts.append(
            '<p class="tag-line"><b class="tag">要点：</b></p><ol class="points">'
            + "".join(f"<li>{escape(p)}</li>" for p in pts)
            + "</ol>"
        )
    if end:
        parts.append(f'<p><b class="tag">结论：</b>{escape(end)}</p>')
    return "".join(parts)


def item_html(it):
    src_lang = lang_attr(it["source"], it["source"])
    src = escape(it["source"])
    if it.get("source_url"):
        src = f'<a class="src" href="{escape(it["source_url"])}" target="_blank" rel="noopener"{src_lang}>{src}</a>'
    else:
        src = f'<span class="src"{src_lang}>{src}</span>'
    meta = [src]
    if it.get("basis") == "short":
        meta.append("<span>原文较短</span>")

    brief_zh = (it.get("brief_zh") or it.get("summary_zh") or "").strip()
    structured = bool(it.get("points_zh"))
    if it.get("basis") == "no_transcript":
        brief = "没有拿到可用的文字稿"
    elif brief_zh:
        brief = f'<b class="tag">一句话：</b>{escape(brief_zh)}' if structured else escape(brief_zh)
    else:
        brief = "这条没有生成摘要，点标题看原文。"

    more = ""
    if structured:
        more = f'<div class="detail">{four_parts(it)}</div>'
    elif it.get("detail_zh"):
        more = f'<div class="detail">{paragraphs(it["detail_zh"])}</div>'

    return (
        f'<article class="item"><div class="meta">{"".join(meta)}</div><div class="item__body">'
        f'<h3 class="title"{lang_attr(it["title"], it["source"])}><a href="{escape(it["url"])}" target="_blank" rel="noopener">'
        f'{escape(it["title"])}</a></h3><p class="brief">{brief}</p>{more}</div></article>'
    )


def tab_card(remember, panels, after=""):
    tabs, bodies = [], []
    for n, (key, label, count, content) in enumerate(panels):
        on = n == 0
        tabs.append(
            f'<button type="button" role="tab" id="tab-{key}" data-tab="{key}" data-panel="panel-{key}"'
            f' aria-selected="{"true" if on else "false"}" tabindex="{0 if on else -1}">{escape(label)}'
            f' <span class="count">{count}</span></button>'
        )
        bodies.append(
            f'<div class="panel" id="panel-{key}" role="tabpanel" aria-labelledby="tab-{key}"'
            f'{"" if on else " data-js-hidden"}>'
            f'<h2 class="panel-title" id="title-{key}">{escape(label)} <span class="count-note">{count}</span></h2>'
            f"{content}</div>"
        )
    return (
        f'<section class="card lists"><div class="seg-row"><div class="seg" role="tablist" data-remember="{remember}">'
        f'{"".join(tabs)}</div>{after}</div>{"".join(bodies)}</section>'
    )


def day_body(day, latest=True):
    blogs = [it for it in day["items"] if it.get("kind") != "video"]
    videos = [it for it in day["items"] if it.get("kind") == "video"]

    def listing(rows, empty):
        return "".join(item_html(it) for it in rows) or f'<p class="empty">{escape(empty)}</p>'

    which = "" if latest else f'<p class="seg-row__date">{escape(date_label(day["date"]))}</p>'
    return tab_card(
        "feed-tab",
        [
            ("blog", "博客", len(blogs), listing(blogs, "这段时间没有新文章。")),
            ("video", "YouTube", len(videos), listing(videos, "这段时间没有新视频。")),
        ],
        which,
    )


def archive_body(days):
    rows = "".join(
        f'<li><a href="{d["date"]}.html">{escape(date_label(d["date"]))}</a>'
        f'<span class="muted">{len(d["items"])} 条</span></li>'
        for d in days
    )
    return f'<section class="card"><h2 class="section-title">全部日期</h2><ul class="days" role="list">{rows}</ul></section>'


RECENT_DAYS = 30
SHORT_DATE_DAYS = 335


def recent_counts(days, today):
    first = Date.fromordinal(Date.fromisoformat(today).toordinal() - RECENT_DAYS + 1).isoformat()
    counts = {}
    for d in days:
        if first <= d["date"] <= today:
            for it in d["items"]:
                key = ("video" if it.get("kind") == "video" else "blog", it["source"])
                counts[key] = counts.get(key, 0) + 1
    return counts


def date_cell(iso, today):
    if not iso:
        return ""
    try:
        age = (Date.fromisoformat(today) - Date.fromisoformat(iso)).days
    except ValueError:
        return escape(iso)
    short = iso[5:] if age < SHORT_DATE_DAYS else iso[:4]
    return (
        f'<time datetime="{escape(iso)}"><span class="date__full">{escape(iso)}</span>'
        f'<span class="date__short" aria-hidden="true">{escape(short)}</span></time>'
    )


def source_rows(sources, status, counts, today):
    rows = []
    for s in sources:
        st = status.get(s["name"], {})
        last = st.get("last_post", "")[:10]
        if "error" in st:
            ok, cls = "抓取失败", "status bad"
        elif st.get("ok"):
            ok, cls = "正常", "status"
        else:
            ok, cls = "还没抓过", "status muted"
        n = counts.get(s["name"], 0)
        href = s.get("site") or s.get("feed")
        name = re.sub(r"[./]", lambda m: m.group(0) + "<wbr>", escape(s["name"]))
        rows.append(
            f'<tr><td><a href="{escape(href)}" target="_blank" rel="noopener"{lang_attr(s["name"], s["name"])}>'
            f'{name}</a></td><td class="date muted">{date_cell(last, today)}</td>'
            f'<td class="num{" muted" if not n else ""}">{n}</td><td class="{cls}">{ok}</td></tr>'
        )
    return "".join(rows)


def source_table(key, rows):
    return (
        f'<div class="table-scroll" role="region" tabindex="0" aria-labelledby="title-{key}">'
        '<table class="sources"><thead><tr><th scope="col">名字</th>'
        '<th scope="col">最近一篇</th>'
        f'<th scope="col" class="num">近 {RECENT_DAYS} 天收录</th>'
        '<th scope="col">状态</th></tr></thead>'
        f"<tbody>{rows}</tbody></table></div>"
    )


def sources_body(groups, status, video_status, counts, today):
    blogs, videos = groups.get("blogs", []), groups.get("youtube", [])
    of = lambda kind: {name: n for (k, name), n in counts.items() if k == kind}

    def content(key, rows, empty):
        return source_table(key, rows) if rows else f'<p class="empty">{escape(empty)}</p>'

    return tab_card(
        "feed-sources-tab",
        [
            ("src-blog", "博客", len(blogs), content("src-blog", source_rows(blogs, status, of("blog"), today), "还没有博客来源。")),
            ("src-video", "YouTube", len(videos), content("src-video", source_rows(videos, video_status, of("video"), today), "还没有 YouTube 来源。")),
        ],
    )


def load_days():
    by_date = {}
    for p in DAYS.glob("*.json"):
        d = load_json(p, None)
        if d:
            by_date[d["date"]] = d
    for p in VIDEOS.glob("*.json"):
        v = load_json(p, None)
        if not v:
            continue
        d = by_date.setdefault(v["date"], {"date": v["date"], "items": []})
        known = {it["id"] for it in d["items"]}
        d["items"] += [it for it in v["items"] if it["id"] not in known]
        d["items"].sort(key=lambda x: x["published"], reverse=True)
    return sorted(by_date.values(), key=lambda d: d["date"], reverse=True)


def main():
    global APP_JS
    APP_JS = (ROOT / "assets" / "app.js").read_text(encoding="utf-8")
    assert "</script" not in APP_JS

    shutil.rmtree(SITE, ignore_errors=True)
    shutil.copytree(
        ROOT / "assets",
        SITE / "assets",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("plex-sans-sc.css", "app.js"),
    )
    load_sc_faces()

    days = load_days()
    cfg = load_yaml("config.yml")
    groups = load_yaml("sources.yml")
    RECENT[:] = [d["date"] for d in days]
    SOURCE_LANG.clear()
    SOURCE_LANG.update({s["name"]: s["lang"] for g in groups.values() for s in (g or []) if s.get("lang")})

    for d in days:
        day = Date.fromisoformat(d["date"])
        latest = d is days[0]
        title = "Feed" if latest else f"Feed, {day.day} {day.strftime('%B %Y')}"
        (SITE / f"{d['date']}.html").write_text(
            page(title, "./" if latest else "", day_body(d, latest)), encoding="utf-8"
        )
    if days:
        index = page("Feed", "./", day_body(days[0], latest=True))
    else:
        index = page(
            "Feed",
            "./",
            '<section class="card"><h2 class="section-title">还没有内容</h2>'
            "<p>第一次运行之后这里就有内容了。</p></section>",
        )
    (SITE / "index.html").write_text(index, encoding="utf-8")
    (SITE / "archive.html").write_text(page("Feed, all days", "archive.html", archive_body(days)), encoding="utf-8")
    today = local_date(cfg)
    (SITE / "sources.html").write_text(
        page(
            "Feed, sources",
            "sources.html",
            sources_body(
                groups,
                load_json(STATUS_FILE, {}),
                load_json(VIDEO_STATUS_FILE, {}),
                recent_counts(days, today),
                today,
            ),
        ),
        encoding="utf-8",
    )
    (SITE / ".nojekyll").write_text("")
    print(f"built {len(days)} day pages into {SITE}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
