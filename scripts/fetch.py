"""Fetch new blog posts and YouTube videos from RSS/Atom feeds."""

import hashlib
import html
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import feedparser
import requests
import trafilatura

from common import (
    STATE_FILE,
    STATUS_FILE,
    VIDEO_STATE_FILE,
    VIDEO_STATUS_FILE,
    load_json,
    local_date,
    now_utc,
)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
FEED_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*;q=0.8",
}
PAGE_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
TIMEOUT = 25
YT_NS = {
    "a": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
    "yt": "http://www.youtube.com/xml/schemas/2015",
}


def item_id(url):
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]


def html_to_text(fragment):
    if not fragment:
        return ""
    text = trafilatura.extract(f"<html><body>{fragment}</body></html>") or ""
    if not text:
        text = re.sub(r"<[^>]+>", " ", fragment)
    text = html.unescape(text)
    return re.sub(r"\s+\n", "\n", re.sub(r"[ \t]+", " ", text)).strip()


def entry_time(entry):
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        t = entry.get(key)
        if t:
            return datetime(*t[:6], tzinfo=timezone.utc)
    return None


def page_text(url):
    try:
        r = requests.get(url, headers=PAGE_HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        return trafilatura.extract(r.text, include_comments=False) or ""
    except Exception:
        return ""


def _fetch_one_blog(src, since, seen, cap, baselined):
    status = {"feed": src["feed"]}
    try:
        try:
            r = requests.get(src["feed"], headers=FEED_HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException:
            time.sleep(4)
            r = requests.get(src["feed"], headers=FEED_HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
        parsed = feedparser.parse(r.content)
        if parsed.bozo and not parsed.entries:
            raise ValueError(f"unparseable feed: {parsed.bozo_exception}")
    except Exception as e:
        status["error"] = str(e)[:200]
        return [], status, []

    now = now_utc()
    status["ok"] = now.isoformat()
    latest = None
    items, quiet = [], []

    for entry in parsed.entries:
        url = entry.get("link")
        if not url or url in seen:
            continue
        when = entry_time(entry)
        undated = when is None
        if undated:
            if src["name"] not in baselined:
                quiet.append(url)
                continue
            when = now
        else:
            if latest is None or when > latest:
                latest = when
            if when <= since:
                continue
        if re.match(r"\s*\[sponsor", entry.get("title", ""), re.I):
            continue

        content = ""
        if entry.get("content"):
            content = entry.content[0].get("value", "")
        text = html_to_text(content or entry.get("summary", ""))
        if len(text) < 600:
            full = page_text(url)
            if len(full) > len(text):
                text = full

        items.append({
            "id": item_id(url),
            "kind": "blog",
            "source": src["name"],
            "source_url": src.get("site", ""),
            "title": html.unescape(entry.get("title", "")).strip() or url,
            "url": url,
            "published": when.isoformat(),
            "basis": "full" if len(text) >= 1500 else "short",
            "text": text,
            "undated": undated,
        })

    if latest:
        status["last_post"] = latest.isoformat()
    items.sort(key=lambda x: x["published"], reverse=True)
    if len(items) > cap:
        status["capped"] = len(items) - cap
        items = items[:cap]
    return items, status, quiet


def fetch_blogs(cfg, sources, since_hours=None):
    state = load_json(STATE_FILE, {})
    seen = set(state.get("seen", {})) | set(state.get("seen_undated", []))
    baselined = set(state.get("baselined", []))
    old_status = load_json(STATUS_FILE, {})

    now = now_utc()
    oldest = now - timedelta(hours=cfg.get("max_catchup_hours", 168))
    first = now - timedelta(hours=cfg.get("first_run_hours", 26))
    blog_cfg = cfg.get("blogs") or {}
    cap = blog_cfg.get("max_per_source", 5)

    def since_for(src):
        if since_hours is not None:
            return now - timedelta(hours=since_hours)
        ok = old_status.get(src["name"], {}).get("ok")
        if not ok:
            return first
        return max(datetime.fromisoformat(ok) - timedelta(hours=1), oldest)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda s: _fetch_one_blog(s, since_for(s), seen, cap, baselined), sources))

    status, items, quiet = {}, [], []
    for src, (got, st, q) in zip(sources, results):
        prev = old_status.get(src["name"], {})
        if "error" in st:
            st = {**{k: v for k, v in prev.items() if k in ("ok", "last_post")}, **st}
        status[src["name"]] = st
        items.extend(got)
        quiet.extend(q)

    unique = {}
    for it in items:
        unique.setdefault(it["id"], it)
    items = sorted(unique.values(), key=lambda x: x["published"], reverse=True)
    ok_sources = [s["name"] for s in sources if "error" not in status[s["name"]]]
    failed_sources = [s["name"] for s in sources if "error" in status[s["name"]]]
    return {
        "run_at": now.isoformat(),
        "items": items,
        "quiet_urls": quiet,
        "baselined": ok_sources,
        "status": status,
        "failed_sources": failed_sources,
    }


def _fetch_one_channel(session, src):
    last_err = None
    content = None
    for attempt, wait in enumerate((2, 5, 10, 0)):
        try:
            r = session.get(src["feed"], headers=FEED_HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            content = r.content
            break
        except requests.RequestException as e:
            last_err = e
            if wait:
                time.sleep(wait)
    if content is None:
        return [], f"{type(last_err).__name__}: {last_err}"[:200]

    try:
        root = ET.fromstring(content)
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"[:200]

    out = []
    for e in root.findall("a:entry", YT_NS):
        link_el = e.find("a:link", YT_NS)
        link = link_el.get("href", "") if link_el is not None else ""
        group = e.find("media:group", YT_NS)
        out.append({
            "video_id": e.findtext("yt:videoId", "", YT_NS),
            "title": e.findtext("a:title", "", YT_NS),
            "url": link,
            "published": e.findtext("a:published", "", YT_NS),
            "description": group.findtext("media:description", "", YT_NS) if group is not None else "",
            "channel": src["name"],
            "channel_url": src.get("site", ""),
            "short": "/shorts/" in link,
        })
    return out, None


def fetch_videos(cfg, sources, since_hours=None, max_videos=None):
    yt_cfg = cfg.get("youtube") or {}
    cap = max_videos if max_videos is not None else yt_cfg.get("max_videos_per_run", 10)
    per_day = yt_cfg.get("max_per_channel_per_day", 2)

    valid_sources = [s for s in (sources or []) if s.get("feed")]
    state = load_json(VIDEO_STATE_FILE, {})
    done = dict(state.get("done", {}))
    waiting = dict(state.get("waiting", {}))
    old_status = load_json(VIDEO_STATUS_FILE, {})

    now = now_utc()
    oldest = now - timedelta(hours=cfg.get("max_catchup_hours", 168))
    first = now - timedelta(hours=cfg.get("first_run_hours", 26))
    last = state.get("last_run")
    fallback_since = max(datetime.fromisoformat(last) - timedelta(hours=1), oldest) if last else first
    if since_hours is not None:
        oldest = min(oldest, now - timedelta(hours=since_hours))

    # Fetch YouTube Atom feeds sequentially with a short pause so YouTube does not burst-throttle with 503
    results = []
    with requests.Session() as session:
        for i, src in enumerate(valid_sources):
            if i:
                time.sleep(0.35)
            results.append(_fetch_one_channel(session, src))

    today = local_date(cfg)
    taken = state.get("taken") or {}
    if taken.get("date") != today:
        taken = {"date": today, "channels": {}}
    else:
        taken = {"date": today, "channels": dict(taken.get("channels", {}))}

    status = {}
    new_count, skipped_cap = 0, 0
    for src, (entries, err) in zip(valid_sources, results):
        prev = old_status.get(src["name"], {})
        if err:
            status[src["name"]] = {**{k: v for k, v in prev.items() if k in ("ok", "last_post")}, "error": err}
            continue
        if since_hours is not None:
            ch_since = now - timedelta(hours=since_hours)
        elif prev.get("ok"):
            ch_since = max(datetime.fromisoformat(prev["ok"]) - timedelta(hours=1), oldest)
        else:
            ch_since = fallback_since
        latest = max((x["published"] for x in entries), default=prev.get("last_post", ""))
        status[src["name"]] = {"ok": now.isoformat(), "last_post": latest}
        for v in sorted(entries, key=lambda x: x["published"], reverse=True):
            vid = v["video_id"]
            if v["short"] or not vid or vid in done or vid in waiting:
                continue
            if datetime.fromisoformat(v["published"]) > ch_since:
                n = taken["channels"].get(src["name"], 0)
                if n >= per_day:
                    done[vid] = today
                    skipped_cap += 1
                    continue
                taken["channels"][src["name"]] = n + 1
                v["url"] = f"https://www.youtube.com/watch?v={vid}"
                waiting[vid] = {**v, "tries": 0}
                new_count += 1

    names = {s["name"] for s in valid_sources}
    for vid in list(waiting):
        if datetime.fromisoformat(waiting[vid]["published"]) < oldest or waiting[vid]["channel"] not in names:
            waiting.pop(vid)

    todo = sorted(waiting.values(), key=lambda v: v["published"], reverse=True)[:cap]
    state.update(last_run=now.isoformat(), waiting=waiting, done=done, taken=taken)
    failed_channels = [s["name"] for s in valid_sources if "error" in status[s["name"]]]
    return {
        "run_at": now.isoformat(),
        "todo": todo,
        "state": state,
        "status": status,
        "new_count": new_count,
        "skipped_cap": skipped_cap,
        "failed_channels": failed_channels,
    }


def check_feeds(sources, extra_urls=None):
    targets = [{"name": u, "feed": u} for u in extra_urls] if extra_urls else sources

    def _check(src):
        try:
            r = requests.get(src["feed"], headers=FEED_HEADERS, timeout=TIMEOUT, allow_redirects=True)
            code = r.status_code
        except Exception as e:
            return f"{src['name']:<40} status={type(e).__name__}"
        if code != 200:
            return f"{src['name']:<40} status={code}"
        p = feedparser.parse(r.content)
        dates = [entry_time(e) for e in p.entries]
        valid = [d for d in dates if d]
        newest = max(valid).date().isoformat() if valid else "-"
        undated = sum(1 for d in dates if d is None)
        redir = f"  -> {r.url}" if r.url != src["feed"] else ""
        return f"{src['name']:<40} status=200  entries={len(p.entries):<4} undated={undated:<4} newest={newest}{redir}"

    with ThreadPoolExecutor(max_workers=10) as pool:
        return list(pool.map(_check, targets))
