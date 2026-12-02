"""Structured run log: data/run_log/<Amsterdam date>.jsonl, one JSON object a line, committed with
the data (never part of the site). For later analysis of errors and of the flow.

Every line has ts (UTC), workflow, run (GITHUB_RUN_ID, "local" outside GitHub), attempt and kind.
The date of the file is the run's start date (FEED_RUN_DATE, set by `run_start`), so a run that
crosses midnight stays in one file. Two workflows may append to the same file at the same time:
.gitattributes gives data/run_log/*.jsonl git's built-in union merge, so their pushes rebase
cleanly.

Never logged: transcripts, article text, keys or tokens. Error messages go through err(), which
masks anything that looks like a key and cuts them to 300 characters; on top of that, the exact
values of the secrets in the environment are blanked in every string of every line.

    python runlog.py run_start --gate go --reason "not done today"   (first step of a run)
    python runlog.py run_end --status success|failure                 (before the data is saved)
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from common import DATA

LOG_DIR = DATA / "run_log"
MAX_ERR = 300
SECRET_ENV = ("GEMINI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY",
              "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
KEYLIKE = re.compile(
    r"AIza[0-9A-Za-z_\-]{20,}"                       # Google API keys
    r"|sk-ant-[0-9A-Za-z_\-]{10,}"                    # Anthropic keys and OAuth tokens
    r"|sk-[0-9A-Za-z_\-]{20,}"
    r"|gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}"
    r"|ya29\.[0-9A-Za-z_\-.]+"                         # Google OAuth access tokens
    r"|(?i:bearer|token|authorization)[\s:=]+[0-9A-Za-z_\-.=/+]{16,}"
    r"|(?<=[?&])(?i:key|api_key|apikey|token|access_token|sig|signature)=[^&\s'\"]+"
    r"|eyJ[0-9A-Za-z_\-]{10,}\.[0-9A-Za-z_\-.]+"       # JWTs
    # any other run of 32+ letters, digits, _ or - that has both letters and digits
    r"|(?<![0-9A-Za-z_\-])(?=[0-9A-Za-z_\-]*\d)(?=[0-9A-Za-z_\-]*[A-Za-z])[0-9A-Za-z_\-]{32,}(?![0-9A-Za-z_\-])")


def _secrets():
    return [v for v in (os.environ.get(k) for k in SECRET_ENV) if v and len(v) >= 8]


def err(e):
    """An error message fit for the log: key-like strings masked, at most MAX_ERR characters."""
    s = e if isinstance(e, str) else f"{type(e).__name__}: {e}"
    for v in _secrets():
        s = s.replace(v, "[masked]")
    s = KEYLIKE.sub("[masked]", s)
    return s if len(s) <= MAX_ERR else s[:MAX_ERR - 3] + "..."


def code(e):
    """A short error code: the HTTP code of an API error, "timeout", or the exception type."""
    c = getattr(e, "code", None)
    if isinstance(c, int):
        return str(c)
    resp = getattr(e, "response", None)
    if isinstance(getattr(resp, "status_code", None), int):
        return str(resp.status_code)
    name = type(e).__name__
    if "Timeout" in name or "timed out" in str(e):
        return "timeout"
    m = re.match(r"\s*(\d{3})\b", str(e))
    return m.group(1) if m else name


def _scrub(x, secrets):
    if isinstance(x, str):
        for v in secrets:
            x = x.replace(v, "[masked]")
        return x
    if isinstance(x, dict):
        return {k: _scrub(v, secrets) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_scrub(v, secrets) for v in x]
    return x


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_date():
    return os.environ.get("FEED_RUN_DATE") or datetime.now(ZoneInfo("Europe/Amsterdam")).date().isoformat()


def log(kind, **fields):
    line = {"ts": now(), "workflow": os.environ.get("GITHUB_WORKFLOW", "local"),
            "run": os.environ.get("GITHUB_RUN_ID", "local"), "attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
            "kind": kind, **fields}
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_DIR / f"{run_date()}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(_scrub(line, _secrets()), ensure_ascii=False, default=str) + "\n")
    except Exception as e:  # the log must never stop a run
        print(f"run log not written: {err(e)}", file=sys.stderr)


class Clock:
    """Seconds since it was made, rounded for the log."""

    def __init__(self):
        self.t = time.monotonic()

    def __call__(self):
        return round(time.monotonic() - self.t, 1)


def _arg(name, default=""):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    trigger = os.environ.get("GITHUB_EVENT_NAME", "local")
    if cmd == "run_start":
        started, date = now(), run_date()
        env = os.environ.get("GITHUB_ENV")
        if env:  # the later steps of this job log into the same file and know the start time
            with open(env, "a", encoding="utf-8") as f:
                f.write(f"FEED_RUN_DATE={date}\nFEED_RUN_STARTED={started}\n")
        os.environ["FEED_RUN_DATE"] = date
        log("run_start", trigger=trigger, gate=_arg("--gate", "go"), gate_reason=_arg("--reason"))
    elif cmd == "run_end":
        started = os.environ.get("FEED_RUN_STARTED")
        secs = None
        if started:
            secs = round((datetime.now(timezone.utc) - datetime.fromisoformat(started)).total_seconds())
        log("run_end", trigger=trigger, status=_arg("--status", "success"), started=started, seconds=secs)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
