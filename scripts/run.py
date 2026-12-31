"""Daily feed runner: fetch blogs & YouTube, summarize with Gemini, save data/, optionally push.

Usage:
    python scripts/run.py                       # fetch & summarize blogs + YouTube
    python scripts/run.py --push                # full daily run (pull -> run -> commit & push)
    python scripts/run.py --only blogs          # blogs only
    python scripts/run.py --only youtube        # YouTube only
    python scripts/run.py --dry-run             # fetch & summarize without saving or pushing
    python scripts/run.py --build               # also build site/ locally
    python scripts/run.py --resummarize [DATE ...]
    python scripts/run.py --check-feeds [URL ...]
"""

import argparse
import subprocess
import sys
from datetime import timedelta

from common import (
    DAYS,
    ROOT,
    STATE_FILE,
    STATUS_FILE,
    VIDEO_STATE_FILE,
    VIDEO_STATUS_FILE,
    VIDEOS,
    load_env,
    load_json,
    load_yaml,
    local_date,
    now_utc,
    save_json,
)
from fetch import check_feeds, fetch_blogs, fetch_videos, page_text
from llm import UsageTracker, apply_summary, summarize_blogs, summarize_videos


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def run_blogs(cfg, sources, tracker, since_hours=None, dry_run=False):
    fetched = fetch_blogs(cfg, sources, since_hours=since_hours)
    items = fetched["items"]
    print(f"Blogs: {len(items)} new posts ({len(fetched['failed_sources'])}/{len(sources)} feeds failed)", flush=True)
    if fetched["failed_sources"]:
        print(f"  failed feeds: {', '.join(fetched['failed_sources'][:10])}", flush=True)

    summarize_blogs(items, cfg, tracker=tracker)
    done = sum(1 for it in items if it.get("brief_zh"))

    if dry_run:
        print(f"[dry-run] Blogs: {done}/{len(items)} summarised (not saved)", flush=True)
        return

    save_json(STATUS_FILE, fetched["status"])

    date = local_date(cfg)
    day_file = DAYS / f"{date}.json"
    day = load_json(day_file, {"date": date, "items": []})
    known = {it["id"] for it in day["items"]}
    for it in items:
        if it["id"] not in known:
            day["items"].append({k: v for k, v in it.items() if k not in ("text", "undated")})
    day["items"].sort(key=lambda x: x["published"], reverse=True)
    day["generated_at"] = now_utc().isoformat()
    save_json(day_file, day)

    state = load_json(STATE_FILE, {})
    seen = state.get("seen", {})
    forever = set(state.get("seen_undated", []))
    for it in items:
        seen[it["url"]] = date
        if it.get("undated"):
            forever.add(it["url"])
    forever.update(fetched["quiet_urls"])
    cutoff = (now_utc() - timedelta(days=45)).date().isoformat()
    state["seen"] = {u: d for u, d in seen.items() if d >= cutoff}
    state["seen_undated"] = sorted(forever)
    state["baselined"] = sorted(set(state.get("baselined", [])) | set(fetched["baselined"]))
    state["last_run"] = fetched["run_at"]
    save_json(STATE_FILE, state)
    print(f"Blogs saved ({date}): {done}/{len(items)} summarised, day now has {len(day['items'])} posts", flush=True)


def run_youtube(cfg, sources, tracker, since_hours=None, max_videos=None, dry_run=False):
    fetched = fetch_videos(cfg, sources, since_hours=since_hours, max_videos=max_videos)
    todo = fetched["todo"]
    state = fetched["state"]
    print(
        f"YouTube: {fetched['new_count']} new, {len(todo)} to process, "
        f"{len(state['waiting'])} waiting ({len(fetched['failed_channels'])}/{len(sources)} channels failed)",
        flush=True,
    )

    results, _ = summarize_videos(todo, cfg, tracker=tracker)
    if dry_run:
        ok = sum(1 for r in results.values() if r["outcome"] == "ok")
        print(f"[dry-run] YouTube: {ok}/{len(todo)} summarised (not saved)", flush=True)
        return

    save_json(VIDEO_STATUS_FILE, fetched["status"])

    date = local_date(cfg)
    max_tries = (cfg.get("youtube") or {}).get("max_tries", 3)
    day_file = VIDEOS / f"{date}.json"
    day = load_json(day_file, {"date": date, "items": []})
    known = {it["id"] for it in day["items"]}
    waiting, done = state["waiting"], state["done"]
    added, no_text, waiting_left = 0, 0, 0

    for v in todo:
        vid = v["video_id"]
        res = results.get(vid)
        if not res:
            continue
        item = {
            "id": f"yt-{vid}",
            "kind": "video",
            "source": v["channel"],
            "source_url": v["channel_url"],
            "title": v["title"],
            "url": v["url"],
            "published": v["published"],
            "basis": "transcript",
        }
        outcome = res["outcome"]
        if outcome == "ok":
            apply_summary(item, res["summary"])
            if item["id"] not in known:
                day["items"].append(item)
                known.add(item["id"])
            waiting.pop(vid, None)
            done[vid] = date
            added += 1
        elif outcome == "no_transcript":
            item["basis"] = "no_transcript"
            if item["id"] not in known:
                day["items"].append(item)
                known.add(item["id"])
            waiting.pop(vid, None)
            done[vid] = date
            no_text += 1
        elif outcome == "refused":
            w = waiting.get(vid)
            if w is not None:
                w["tries"] = w.get("tries", 0) + 1
                if w["tries"] >= max_tries:
                    item["basis"] = "no_transcript"
                    if item["id"] not in known:
                        day["items"].append(item)
                        known.add(item["id"])
                    waiting.pop(vid, None)
                    done[vid] = date
                    no_text += 1
                else:
                    waiting_left += 1
        else:
            # busy: keep in waiting list without burning a try
            waiting_left += 1

    if added or no_text:
        day["items"].sort(key=lambda x: x["published"], reverse=True)
        day["generated_at"] = now_utc().isoformat()
        save_json(day_file, day)

    cutoff = (now_utc() - timedelta(days=45)).date().isoformat()
    state["done"] = {k: d for k, d in done.items() if d >= cutoff}
    save_json(VIDEO_STATE_FILE, state)
    print(
        f"YouTube saved ({date}): {added} summarised, {no_text} no transcript, "
        f"{len(waiting)} still waiting",
        flush=True,
    )


def run_resummarize(cfg, dates, tracker):
    files = [DAYS / f"{d}.json" for d in dates] if dates else sorted(DAYS.glob("*.json"))
    for f in files:
        day = load_json(f, None)
        if not day:
            continue
        blogs = [it for it in day["items"] if it.get("kind") != "video"]
        todo = []
        for it in blogs:
            text = page_text(it["url"])
            if len(text) < 200:
                print(f"{f.stem}: no text for {it['url']}, keeping old summary")
                continue
            it["text"] = text
            todo.append(it)
        summarize_blogs(todo, cfg, tracker=tracker)
        for it in todo:
            it.pop("text", None)
        save_json(f, day)
        done = sum(1 for it in todo if it.get("points_zh"))
        print(f"{f.stem}: rewrote {done}/{len(blogs)} blog summaries", flush=True)


def push_data(cfg):
    git("add", "data")
    if git("diff", "--cached", "--quiet").returncode == 0:
        print("Git: no data changes to push", flush=True)
        return 0
    date = local_date(cfg)
    r = git("commit", "-m", f"digest {date}")
    if r.returncode:
        print(f"git commit failed:\n{r.stdout}{r.stderr}", file=sys.stderr)
        return 1
    for step in (("pull", "--rebase"), ("push",)):
        r = git(*step)
        if r.returncode:
            print(f"git {' '.join(step)} failed:\n{r.stdout}{r.stderr}", file=sys.stderr)
            return 1
    print(f"Git: pushed digest {date}", flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description="Daily AI Feed pipeline")
    parser.add_argument("--only", choices=("all", "blogs", "youtube"), default="all")
    parser.add_argument("--push", action="store_true", help="git pull before run, commit data/ and push after")
    parser.add_argument("--build", action="store_true", help="also build static site into site/")
    parser.add_argument("--dry-run", action="store_true", help="fetch and summarize without writing data/ or pushing")
    parser.add_argument("--since-hours", type=float, default=None, help="override lookback window in hours")
    parser.add_argument("--max-videos", type=int, default=None, help="override max videos in this run")
    parser.add_argument("--resummarize", nargs="*", default=None, metavar="YYYY-MM-DD")
    parser.add_argument("--check-feeds", nargs="*", default=None, metavar="URL")
    args = parser.parse_args()

    load_env()
    cfg = load_yaml("config.yml")
    sources = load_yaml("sources.yml")

    if args.check_feeds is not None:
        for line in check_feeds(sources.get("blogs", []), args.check_feeds or None):
            print(line)
        return 0

    if args.push and not args.dry_run:
        r = git("pull", "--rebase")
        if r.returncode:
            print(f"git pull --rebase failed:\n{r.stdout}{r.stderr}", file=sys.stderr)
            return 1

    tracker = UsageTracker()
    if args.resummarize is not None:
        run_resummarize(cfg, args.resummarize, tracker)
    else:
        if args.only in ("all", "blogs"):
            run_blogs(cfg, sources.get("blogs", []), tracker, since_hours=args.since_hours, dry_run=args.dry_run)
        if args.only in ("all", "youtube"):
            run_youtube(
                cfg,
                sources.get("youtube", []),
                tracker,
                since_hours=args.since_hours,
                max_videos=args.max_videos,
                dry_run=args.dry_run,
            )

    print(tracker.summary(), flush=True)

    if args.build:
        import build
        build.main()

    if args.push and not args.dry_run:
        return push_data(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
