"""YouTube on GitHub: Gemini gets each video's transcript, Claude writes the summary.

YouTube refuses subtitle requests from cloud machines, but the Gemini API can read a public
YouTube video itself. With content_layers=[TRANSCRIPT] it bills only the speech as text, no
frames. Gemini only hands over the transcript; the summary is written by Claude Sonnet from
prompts/video.md, the same way as the blogs.

    python youtube.py list        # new videos -> work/youtube/todo.json
    python youtube_online.py      # writes work/youtube/<video id>.json for each one it manages
    python youtube.py save        # adds them to data/videos/<date>.json

The transcript is used in memory only: never written to a file, never printed (the logs of a
public repository are public). A video every model refuses (403 and the like) counts as one
failed try; after youtube.max_tries runs (config.yml) it is dropped. A video it could not do
because the service was busy (503 "high demand", 429, 504 DEADLINE_EXCEEDED, a read timeout)
just waits for the next run, up to max_catchup_hours. A transcript shorter than MIN_CHARS is
not sent to Claude: the video goes on the page without a summary (youtube.py save).

Needs GEMINI_API_KEY (AI Studio key) and CLAUDE_CODE_OAUTH_TOKEN.
"""

import json
import os
import re
import sys
import time
from collections import Counter

from google import genai
from google.genai import types

from common import WORK, load_json, load_yaml
from runlog import Clock, code as err_code, err as clean_err, log
from summarize import ask_claude, load_prompt

TODO_DIR = WORK / "youtube"
TODO = TODO_DIR / "todo.json"
# first choice first; the others when it is busy or refuses. Free tier (AI Studio, 2 December
# 2026): gemini-4-hydrogen 5 requests a minute, 250k tokens a minute, 20 a day; the two
# flash-lite models 15 a minute, 250k tokens a minute, 500 a day.
GEMINI_MODELS = ["gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
ROUNDS = 3            # tries per video over all models
WAIT = 45             # seconds between rounds when a model was busy
TIME_BUDGET = 35 * 60  # start no new Gemini call after this, what is left waits for the next run
MAX_CHARS = 400_000   # a transcript longer than this is cut (a one-hour talk is about 60k characters)
MIN_CHARS = 500       # shorter than this is no usable transcript (a music video, a failed read)
# errors that mean "busy, try later", not "this video cannot be done": they never count as a try.
# The codes as whole numbers only, so that a video ID in the message cannot match.
BUSY = re.compile(r"\b(429|503|504)\b|UNAVAILABLE|RESOURCE_EXHAUSTED|DEADLINE_EXCEEDED|Timeout|timed out|time budget")

ASK_TRANSCRIPT = ("Write out everything that is said in this video, in order, in the language it is "
                  "spoken in, as plain text. Keep every name, number and example. No timestamps, no "
                  "headings, no comments of your own.")
# used when the model refuses to repeat the speech word for word (finish reason RECITATION)
ASK_NOTES = ("Write detailed notes of everything that is said in this video, in order, in the language "
             "it is spoken in. Keep every name, number, example and argument; leave nothing out. Plain "
             "text, no comments of your own.")

client = genai.Client(http_options={"timeout": 600_000, "api_version": "v1beta"})


def usage_of(r):
    """Gemini's token counts (usage_metadata) as plain JSON, or None."""
    u = getattr(r, "usage_metadata", None)
    if u is None:
        return None
    try:
        return u.model_dump(mode="json", exclude_none=True)
    except Exception:  # noqa: BLE001
        return str(u)[:300]


def gemini_text(model, url, ask):
    """(text, finish reason, token use) of one Gemini call."""
    part = types.Part(file_data=types.FileData(file_uri=url, mime_type="video/mp4"),
                      video_metadata=types.VideoMetadata(
                          content_layers=[types.VideoMetadataContentLayer.TRANSCRIPT]))
    r = client.models.generate_content(model=model, contents=types.Content(parts=[part, types.Part(text=ask)]))
    reason = str(r.candidates[0].finish_reason) if r.candidates else "NO_CANDIDATE"
    return (r.text or "").strip(), reason, usage_of(r)


def is_busy(err):
    return bool(BUSY.search(err or ""))


# over the whole run, for the summary line: which model gave each transcript, and the failed calls
MODELS_USED = Counter()
ERRORS = Counter()  # (model, code)


def transcript(url, deadline, trace=None):
    """(text, None) or (None, short reason). Tries every model, for a few rounds while one of
    them is busy. The reason is a busy one (see BUSY) if any model was busy in the last round.
    `trace` (a dict) receives every call for the run log: model, request, result, error code and
    message, seconds, finish reason, token use; and the model, finish reason and token use of the
    call that gave the text. Never the text itself."""
    trace = {} if trace is None else trace
    calls = trace.setdefault("calls", [])

    def call(model, ask_name, ask):
        clock = Clock()
        entry = {"model": model, "ask": ask_name, "round": rnd + 1}
        calls.append(entry)
        try:
            text, reason, usage = gemini_text(model, url, ask)
        except Exception as e:  # noqa: BLE001
            entry.update(result="error", code=err_code(e), error=clean_err(e), seconds=clock())
            ERRORS[(model, entry["code"])] += 1
            raise
        entry.update(result="ok" if text else "empty", finish_reason=reason, chars=len(text), usage=usage,
                     seconds=clock())
        if not text:
            ERRORS[(model, "empty")] += 1
        return text, reason, usage

    for rnd in range(ROUNDS):
        errors = []
        for model in GEMINI_MODELS:
            if time.time() > deadline:
                return None, "time budget used"
            try:
                text, reason, usage = call(model, "transcript", ASK_TRANSCRIPT)
                if "RECITATION" in reason or not text:
                    text, reason, usage = call(model, "notes", ASK_NOTES)
                if text:
                    trace.update(model=model, finish_reason=reason, usage=usage, transcript_chars=len(text))
                    MODELS_USED[model] += 1
                    return text, None
                errors.append(f"{model}: empty ({reason})")
            except Exception as e:  # noqa: BLE001
                # the type too: a read timeout (httpx.ReadTimeout) can come with an empty message
                errors.append(f"{model}: {type(e).__name__}: {str(e)[:160]}")
        busy = [e for e in errors if is_busy(e)]
        if not busy:
            return None, "; ".join(errors)  # every model refused: waiting will not help
        if rnd < ROUNDS - 1:
            time.sleep(WAIT)
    return None, "; ".join(busy)


def summary_line():
    """transcript models: gemini-4-hydrogen=3, ... | errors: gemini-4-hydrogen 429=2, ... (or none)"""
    # in the order of GEMINI_MODELS, so that the line reads the same way every day
    order = {m: i for i, m in enumerate(GEMINI_MODELS)}
    models = ", ".join(f"{m}={n}" for m, n in sorted(MODELS_USED.items(), key=lambda x: order.get(x[0], 99))) or "none"
    errors = ", ".join(f"{m} {c}={n}" for (m, c), n in
                       sorted(ERRORS.items(), key=lambda x: (order.get(x[0][0], 99), x[0][1]))) or "none"
    return f"transcript models: {models} | errors: {errors}"


def main():
    if not os.environ.get("GEMINI_API_KEY"):
        print("GEMINI_API_KEY is not set", file=sys.stderr)
        return 1
    cfg = load_yaml("config.yml")
    model = cfg["models"]["video"]
    videos = load_json(TODO, {}).get("videos", [])
    template = load_prompt("video")
    start, done, failed = time.time(), 0, 0
    for v in videos:
        out = TODO_DIR / f"{v['video_id']}.json"
        if out.exists():
            continue
        event = {"video_id": v["video_id"], "channel": v["channel"], "title": v["title"],
                 "published": v.get("published")}
        if time.time() - start > TIME_BUDGET:
            print(f"  time budget used, {v['video_id']} waits for the next run")
            log("yt_video", **event, outcome="time_budget_wait")
            continue
        t0, trace = time.time(), {}
        text, err = transcript(v["url"], start + TIME_BUDGET, trace)
        last = trace.get("model") or (trace["calls"][-1]["model"] if trace.get("calls") else "-")
        event.update(trace, model=last)
        if text is None:
            failed += 1
            print(f"  {v['video_id']} {v['channel']}: no transcript this time ({err}) model={last}")
            # a refusal (403 and the like) counts as one try; youtube.py save drops the video after
            # youtube.max_tries runs. "Busy" (503, 429, 504, a timeout) does not count: the free tier
            # is often busy at the hours GitHub starts its late scheduled runs, and must not use up
            # the tries.
            if not is_busy(err):
                out.write_text(json.dumps({"no_transcript": True}), encoding="utf-8")
            log("yt_video", **event, outcome="busy_wait" if is_busy(err) else "failed_try",
                reason=clean_err(err or ""), seconds=round(time.time() - t0, 1))
            continue
        if len(text) < MIN_CHARS:
            # too little to summarise (Claude would make something up around it): listed without
            # a summary, see youtube.py save
            out.write_text(json.dumps({"short_transcript": True, "chars": len(text)}), encoding="utf-8")
            print(f"  {v['video_id']} {v['channel']}: transcript too short ({len(text)} characters), "
                  f"listed without a summary model={last}")
            log("yt_video", **event, outcome="short_transcript", seconds=round(time.time() - t0, 1))
            continue
        prompt = (template.replace("$TITLE", v["title"]).replace("$CHANNEL", v["channel"])
                  .replace("$DESCRIPTION", v.get("description") or "(none)").replace("$TRANSCRIPT", text[:MAX_CHARS]))
        event["transcript_cut"] = len(text) > MAX_CHARS
        try:
            reply = ask_claude(prompt, model, tag=v["video_id"])
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  {v['video_id']} {v['channel']}: Claude failed ({str(e)[:160]}) model={last}")
            log("yt_video", **event, outcome="claude_failed", error=clean_err(e), seconds=round(time.time() - t0, 1))
            continue
        out.write_text(json.dumps(reply, ensure_ascii=False), encoding="utf-8")
        done += 1
        print(f"  {v['video_id']} {v['channel']}: done in {time.time() - t0:.0f}s "
              f"(transcript {len(text)} characters) model={last}")
        log("yt_video", **event, outcome="summarised", seconds=round(time.time() - t0, 1))
    print(f"{done} videos summarised, {failed} left for the next run")
    print(summary_line())
    log("yt_transcripts", videos=len(videos), summarised=done, left=failed,
        models=dict(MODELS_USED), errors={f"{m} {c}": n for (m, c), n in ERRORS.items()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
