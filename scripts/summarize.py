"""Step 2: write Chinese and English summaries with Claude, then pick the day's highlights.

Runs the Claude Code CLI (`claude -p`) authenticated by CLAUDE_CODE_OAUTH_TOKEN, so it uses
the owner's Claude subscription. Writes data/days/<date>.json and updates data/state.json.
Set FEED_FAKE_LLM=1 to skip Claude and fill placeholders (for local testing).
"""

import json
import os
import re
import subprocess
import sys
from datetime import timedelta

from common import (DAYS, ITEMS_FILE, ROOT, STATE_FILE, load_json, load_yaml, local_date,
                    now_utc, save_json)
from runlog import Clock, err, log

FAKE = os.environ.get("FEED_FAKE_LLM") == "1"



def load_prompt(name):
    """prompts/<name>.md with the shared writing rules from prompts/common.md filled in."""
    common = (ROOT / "prompts" / "common.md").read_text(encoding="utf-8").strip()
    return (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8").replace("$COMMON", common)


SUMMARY_FIELDS = ("brief_zh", "background_zh", "conclusion_zh", "brief_en", "background_en", "conclusion_en")


def apply_summary(it, r):
    """Copy one model reply (the four-part structure in prompts/common.md) onto an item."""
    for k in SUMMARY_FIELDS:
        it[k] = (r.get(k) or "").strip()
    it["points_zh"] = as_paragraphs(r.get("points_zh"))
    it["points_en"] = as_paragraphs(r.get("points_en"))
    it["topics"] = r.get("topics") or []
    it.pop("detail_zh", None)
    it.pop("detail_en", None)


PICKS_PROMPT = """You are choosing highlights for a daily reading digest. The reader is a machine \
learning researcher (knowledge graphs, recommender systems, temporal and multimodal ML) who also \
reads widely beyond AI.

Today's posts (id, source, title, summary, topics):
{posts}

Pick two separate lists, with no post in both:
1. "important": up to {k} posts that matter most today for anyone following tech and AI, \
whether or not they fit the reader's interests (big news, widely discussed ideas, strong essays).
2. "liked": up to {k} posts this reader is most likely to enjoy, based on these interests:
{interests}

Reply with ONLY JSON: {{"important": ["id", ...], "liked": ["id", ...]}}, best first. No other text.
"""


# what the run log keeps of the CLI's JSON output: token use and cost, never the reply itself
CLI_FIELDS = ("usage", "total_cost_usd", "modelUsage", "duration_ms", "duration_api_ms", "num_turns",
              "is_error", "subtype")


def ask_claude(prompt, model, tag=""):
    """Send one prompt through the Claude Code CLI and return the parsed JSON reply.
    Logs one claude_call event (run log): every attempt with its time, token use and cost.
    `tag` says what the call was for (a batch, a video id). ask_claude.last holds that event."""
    cmd = ["claude", "-p", "--model", model, "--output-format", "json",
           "--disallowedTools", "Bash,Edit,Write,Read,Glob,Grep,WebFetch,WebSearch,Task",
           "Follow the instructions in the input exactly and reply with JSON only."]
    last_err, attempts, total = None, [], Clock()
    for _ in range(2):
        clock, info = Clock(), {}
        try:
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=600)
            try:
                cli = json.loads(proc.stdout)
                info = {k: cli[k] for k in CLI_FIELDS if k in cli}
            except ValueError:
                cli = None
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, "claude", proc.stdout, proc.stderr)
            if not isinstance(cli, dict):
                raise ValueError("the CLI output is not a JSON object")
            reply = parse_json(cli.get("result", ""))
            attempts.append({"seconds": clock(), "ok": True, **info})
            ask_claude.last = {"model": model, "tag": tag, "ok": True, "seconds": total(),
                               "retries": len(attempts) - 1, "attempts": attempts}
            log("claude_call", **ask_claude.last)
            return reply
        except Exception as e:
            last_err = e
            detail = e
            if isinstance(e, subprocess.CalledProcessError):  # the CLI says why on stderr, or in its JSON
                detail = (e.stderr or "").strip() or info.get("subtype") or str(e)
            attempts.append({"seconds": clock(), "ok": False, "error": err(detail), **info})
    ask_claude.last = {"model": model, "tag": tag, "ok": False, "seconds": total(),
                       "retries": len(attempts) - 1, "attempts": attempts}
    log("claude_call", **ask_claude.last)
    raise RuntimeError(f"claude failed: {last_err}")


ask_claude.last = {}


def parse_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start = min([i for i in (text.find("["), text.find("{")) if i >= 0], default=0)
    return json.loads(text[start:])


def as_paragraphs(x):
    if isinstance(x, str):
        x = [p for p in x.split("\n") if p.strip()]
    return [p.strip() for p in (x or []) if isinstance(p, str) and p.strip()]


def summarize(items, cfg):
    size = cfg.get("summary_batch_size", 4)
    limit = cfg.get("max_chars_per_item", 20000)
    model = cfg["models"]["summary"]
    for i in range(0, len(items), size):
        batch = items[i:i + size]
        if FAKE:
            for it in batch:
                apply_summary(it, {"brief_zh": f"[测试] {it['title']} 的一句话。", "background_zh": "[测试] 背景。",
                                   "points_zh": ["[测试] 要点一。", "[测试] 要点二。"], "conclusion_zh": "[测试] 结论。",
                                   "brief_en": f"[Test] {it['title']}.", "background_en": "[Test] Background.",
                                   "points_en": ["[Test] Point one.", "[Test] Point two."],
                                   "conclusion_en": "[Test] Takeaway.", "topics": ["test"]})
            continue
        posts = "\n\n".join(
            f"### id: {it['id']}\nsource: {it['source']}\ntitle: {it['title']}\n"
            f"text:\n{it['text'][:limit]}" for it in batch)
        clock, ask_claude.last = Clock(), {}
        event = {"batch": i // size, "posts": len(batch), "ids": [it["id"] for it in batch],
                 "chars": [min(len(it["text"]), limit) for it in batch], "model": model}
        try:
            prompt = load_prompt("blog").replace("$N", str(len(batch))).replace("$POSTS", posts)
            reply = ask_claude(prompt, model, tag=f"blog batch {i // size}")
            by_id = {r.get("id"): r for r in reply if isinstance(r, dict)}
            for it in batch:
                apply_summary(it, by_id.get(it["id"], {}))
            event.update(ok=True, missing=[it["id"] for it in batch if not it.get("brief_zh")])
        except Exception as e:
            print(f"summary batch {i // size} failed: {e}", file=sys.stderr)
            event.update(ok=False, error=err(e))
        log("blog_batch", **event, seconds=clock(), retries=ask_claude.last.get("retries"))


def pick(items, cfg):
    k = cfg.get("picks_per_column", 3)
    usable = [it for it in items if it.get("brief_en")]
    if not usable:
        return {"important": [], "liked": []}
    if FAKE:
        return {"important": [it["id"] for it in usable[:k]],
                "liked": [it["id"] for it in usable[k:2 * k]]}
    posts = "\n".join(
        f"- {it['id']} | {it['source']} | {it['title']} | {it['brief_en']} | "
        f"{', '.join(it.get('topics', []))}" for it in usable)
    interests = "\n".join(f"- {x}" for x in cfg.get("interests", []))
    try:
        reply = ask_claude(PICKS_PROMPT.format(posts=posts, k=k, interests=interests),
                           cfg["models"]["picks"], tag="picks")
    except Exception as e:
        print(f"picks failed: {e}", file=sys.stderr)
        return {"important": [], "liked": []}
    ids = {it["id"] for it in usable}
    out, used = {}, set()
    for col in ("important", "liked"):
        out[col] = []
        for p in reply.get(col, []):
            pid = p.get("id") if isinstance(p, dict) else p
            if pid in ids and pid not in used and len(out[col]) < k:
                used.add(pid)
                out[col].append(pid)
    return out


def main():
    cfg = load_yaml("config.yml")
    work = load_json(ITEMS_FILE, None)
    if work is None:
        print("no work/items.json: run fetch.py first", file=sys.stderr)
        return 1
    new = work["items"]
    summarize(new, cfg)

    date = local_date(cfg)
    day_file = DAYS / f"{date}.json"
    day = load_json(day_file, {"date": date, "items": []})
    known = {it["id"] for it in day["items"]}
    for it in new:
        if it["id"] not in known:
            day["items"].append({k: v for k, v in it.items() if k not in ("text", "undated")})  # never publish article text
    day["items"].sort(key=lambda x: x["published"], reverse=True)
    if not cfg.get("picks_enabled", True):
        day["picks"] = {"important": [], "liked": []}
    elif new or not day.get("picks"):  # no new posts: keep today's picks, save usage
        day["picks"] = pick(day["items"], cfg)
    day["generated_at"] = now_utc().isoformat()
    save_json(day_file, day)

    state = load_json(STATE_FILE, {})
    seen = state.get("seen", {})
    forever = set(state.get("seen_undated", []))  # links from feeds without dates: never forget
    for it in new:
        seen[it["url"]] = date
        if it.get("undated"):
            forever.add(it["url"])
    forever.update(work.get("quiet_urls", []))
    cutoff = (now_utc() - timedelta(days=45)).date().isoformat()
    state["seen"] = {u: d for u, d in seen.items() if d >= cutoff}
    state["seen_undated"] = sorted(forever)
    state["baselined"] = sorted(set(state.get("baselined", [])) | set(work.get("baselined", [])))
    state["last_run"] = work["run_at"]
    save_json(STATE_FILE, state)
    done = sum(1 for it in new if it.get("brief_zh"))
    log("blog_summary", new=len(new), summarised=done, failed=[it["id"] for it in new if not it.get("brief_zh")],
        day=date, day_items=len(day["items"]))
    print(f"{date}: {done}/{len(new)} summarised, day now has {len(day['items'])} posts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
