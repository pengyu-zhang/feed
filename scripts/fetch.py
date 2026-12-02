"""Step 1: read every feed in sources.yml and collect posts published since the last run.

Writes work/items.json (with article text, never committed) and data/sources_status.json.
"""

import hashlib
import html
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import feedparser
import requests
import trafilatura

from common import (ITEMS_FILE, STATE_FILE, STATUS_FILE, load_json, load_yaml,
                    now_utc, save_json)
from runlog import code, err, log

UA = "pengyu-zhang-feed/1.0 (+https://pengyu-zhang.github.io/feed/)"
TIMEOUT = 25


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


def page_fetch(url):
    """(text of the article page, HTTP status or error code): for the run log."""
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
        r.raise_for_status()
        return trafilatura.extract(r.text, include_comments=False) or "", r.status_code
    except Exception as e:
        return "", code(e)


def page_text(url):
    return page_fetch(url)[0]


def fetch_source(src, since, seen, cap, baselined):
    """Return (new items, status, undated urls to remember without publishing, trace for the run
    log). The trace holds counts and lengths only, never the text."""
    status = {"feed": src["feed"]}
    trace = {"source": src["name"], "since": since.isoformat(timespec="seconds"), "retried": False}
    r = None
    try:
        try:
            r = requests.get(src["feed"], headers={"User-Agent": UA}, timeout=TIMEOUT)
            r.raise_for_status()
        except requests.RequestException as first:  # one retry for flaky hosts
            trace.update(retried=True, first_error=code(first))
            time.sleep(5)
            r = requests.get(src["feed"], headers={"User-Agent": UA}, timeout=TIMEOUT)
            r.raise_for_status()
        trace["http"] = r.status_code
        parsed = feedparser.parse(r.content)
        if parsed.bozo and not parsed.entries:
            raise ValueError(f"unparseable feed: {parsed.bozo_exception}")
    except Exception as e:  # one broken feed must not stop the others
        status["error"] = str(e)[:200]
        trace.update(ok=False, code=code(e), error=err(e))
        if r is not None and "http" not in trace:
            trace["http"] = r.status_code
        return [], status, [], trace
    trace.update(ok=True, entries=len(parsed.entries), bozo=bool(parsed.bozo))
    counts = {"no_link_or_seen": 0, "old": 0, "undated_first_seen": 0, "sponsor": 0}

    now = now_utc()
    status["ok"] = now.isoformat()
    latest = None
    items, quiet = [], []
    for entry in parsed.entries:
        url = entry.get("link")
        if not url or url in seen:
            counts["no_link_or_seen"] += 1
            continue
        when = entry_time(entry)
        undated = when is None
        if undated:
            # feeds without dates (e.g. paulgraham.com): the first time we see a feed,
            # remember everything in it; after that, any unseen link is new
            if src["name"] not in baselined:
                quiet.append(url)
                counts["undated_first_seen"] += 1
                continue
            when = now
        else:
            if latest is None or when > latest:
                latest = when
            if when <= since:
                counts["old"] += 1
                continue
        if re.match(r"\s*\[sponsor", entry.get("title", ""), re.I):
            counts["sponsor"] += 1
            continue  # paid posts (Daring Fireball's "[Sponsor] ..."): the writing rules skip ads
        content = ""
        if entry.get("content"):
            content = entry.content[0].get("value", "")
        text = html_to_text(content or entry.get("summary", ""))
        feed_chars, page = len(text), None
        if len(text) < 600:  # feed only has a teaser: read the page itself
            full, page = page_fetch(url)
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
            "_trace": {"url": url, "chars": len(text), "feed_chars": feed_chars, "page": page,
                       "basis": "full" if len(text) >= 1500 else "short", "undated": undated},
        })
    if latest:
        status["last_post"] = latest.isoformat()
    items.sort(key=lambda x: x["published"], reverse=True)
    trace.update(counts, new_before_cap=len(items))
    if len(items) > cap:
        status["capped"] = len(items) - cap
        trace["dropped_cap"] = [it["url"] for it in items[cap:]]
        items = items[:cap]
    trace["dropped_cap_count"] = len(trace.get("dropped_cap", []))
    trace["new"] = len(items)
    trace["items"] = [it.pop("_trace") for it in items]
    return items, status, quiet, trace


def main():
    cfg = load_yaml("config.yml")
    sources = load_yaml("sources.yml")["blogs"]
    state = load_json(STATE_FILE, {})
    seen = set(state.get("seen", {})) | set(state.get("seen_undated", []))
    baselined = set(state.get("baselined", []))
    old_status = load_json(STATUS_FILE, {})

    now = now_utc()
    oldest = now - timedelta(hours=cfg.get("max_catchup_hours", 168))
    first = now - timedelta(hours=cfg.get("first_run_hours", 26))

    def since_for(src):
        # each feed resumes from its own last good fetch, so a feed that was
        # blocked for a few days catches up instead of losing those posts
        ok = old_status.get(src["name"], {}).get("ok")
        if not ok:
            return first
        return max(datetime.fromisoformat(ok) - timedelta(hours=1), oldest)

    cap = cfg.get("max_per_source", 5)
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda s: fetch_source(s, since_for(s), seen, cap, baselined), sources))

    status, items, quiet = {}, [], []
    for src, (got, st, q, trace) in zip(sources, results):
        log("blog_source", **trace)
        prev = old_status.get(src["name"], {})
        if "error" in st:  # keep the last good facts next to the new error
            st = {**{k: v for k, v in prev.items() if k in ("ok", "last_post")}, **st}
        status[src["name"]] = st
        items.extend(got)
        quiet.extend(q)

    # same post reachable from two feeds: keep one
    unique = {}
    for it in items:
        unique.setdefault(it["id"], it)
    items = sorted(unique.values(), key=lambda x: x["published"], reverse=True)

    save_json(STATUS_FILE, status)
    ok_sources = [s["name"] for s in sources if "error" not in status[s["name"]]]
    save_json(ITEMS_FILE, {"run_at": now.isoformat(), "items": items,
                           "quiet_urls": quiet, "baselined": ok_sources})
    errors = len(sources) - len(ok_sources)
    log("blog_fetch", sources=len(sources), failed=errors, new_posts=len(items),
        failed_sources=[s["name"] for s in sources if "error" in status[s["name"]]])
    print(f"{len(items)} new posts, {errors}/{len(sources)} feeds failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
