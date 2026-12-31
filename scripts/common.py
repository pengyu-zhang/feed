"""Shared paths, JSON/YAML helpers, and local .env loading."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DAYS = DATA / "days"
VIDEOS = DATA / "videos"
SITE = ROOT / "site"
STATE_FILE = DATA / "state.json"
STATUS_FILE = DATA / "sources_status.json"
VIDEO_STATE_FILE = DATA / "youtube_state.json"
VIDEO_STATUS_FILE = DATA / "youtube_status.json"


def load_yaml(name):
    with open(ROOT / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")
    tmp.replace(path)


def now_utc():
    return datetime.now(timezone.utc)


def local_date(cfg, dt=None):
    tz = ZoneInfo(cfg.get("timezone", "Europe/Amsterdam"))
    return (dt or now_utc()).astimezone(tz).date().isoformat()


def load_env():
    """Load KEY=VALUE pairs from .env or .env.local without overwriting existing env vars."""
    for name in (".env", ".env.local"):
        path = ROOT / name
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v
