"""Gemini API summarization (pure Chinese structured output) for blogs and YouTube videos."""

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from common import ROOT

FAKE = os.environ.get("FEED_FAKE_LLM") == "1"

BUSY_RE = re.compile(
    r"\b(429|500|502|503|504)\b|UNAVAILABLE|RESOURCE_EXHAUSTED|DEADLINE_EXCEEDED|"
    r"Bad Gateway|Timeout|timed out|ConnectionError|RemoteProtocolError",
    re.I,
)

# USD per 1M tokens (input, output including thoughts) for cost logging only
PRICING = {
    "gemini-helium": (1.50, 7.50),
    "gemini-4-helium": (1.50, 7.50),
    "gemini-4-hydrogen": (1.50, 7.50),
    "gemini-4-neon": (3.00, 15.00),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.1-flash-lite": (0.25, 1.50),
}


class BlogItemSummary(BaseModel):
    id: str = Field(description="与输入完全一致的文章 id。")
    brief_zh: str = Field(description="一句话核心结论。")
    background_zh: str = Field(description="背景，极短原文留空字符串。")
    points_zh: List[str] = Field(description="按重要性排序的要点列表，不编号。")
    conclusion_zh: str = Field(description="结论，极短原文留空字符串。")
    topics: List[str] = Field(description="1 到 3 个简短英文主题标签。")


class BlogBatchResponse(BaseModel):
    items: List[BlogItemSummary]


class VideoSummary(BaseModel):
    no_usable_transcript: bool = Field(
        default=False,
        description="仅当视频几乎没有有效旁白或系统未提供可用文字稿时设为 true，正常视频必须为 false。",
    )
    brief_zh: str = Field(default="", description="一句话核心结论。")
    background_zh: str = Field(default="", description="背景。")
    points_zh: List[str] = Field(default_factory=list, description="按重要性排序的要点列表，不编号。")
    conclusion_zh: str = Field(default="", description="结论。")
    topics: List[str] = Field(default_factory=list, description="1 到 3 个简短英文主题标签。")


def load_prompt(name):
    common = (ROOT / "prompts" / "common.md").read_text(encoding="utf-8").strip()
    return (ROOT / "prompts" / f"{name}.md").read_text(encoding="utf-8").replace("$COMMON", common)


def _clean_points(points):
    if isinstance(points, str):
        points = [p for p in points.splitlines() if p.strip()]
    return [p.strip() for p in (points or []) if isinstance(p, str) and p.strip()]


def _is_busy(err_text):
    return bool(BUSY_RE.search(err_text or ""))


class UsageTracker:
    def __init__(self):
        self._lock = threading.Lock()
        self.calls = 0
        self.prompt_tokens = 0
        self.output_tokens = 0
        self.thought_tokens = 0
        self.cost_usd = 0.0
        self.models = {}

    def record(self, model, resp):
        u = getattr(resp, "usage_metadata", None)
        p = (getattr(u, "prompt_token_count", 0) or 0) if u else 0
        o = (getattr(u, "candidates_token_count", 0) or 0) if u else 0
        t = (getattr(u, "thoughts_token_count", 0) or 0) if u else 0
        inp_r, out_r = PRICING.get(model, (1.50, 7.50))
        cost = (p * inp_r + (o + t) * out_r) / 1_000_000
        with self._lock:
            self.calls += 1
            self.prompt_tokens += p
            self.output_tokens += o
            self.thought_tokens += t
            self.cost_usd += cost
            self.models[model] = self.models.get(model, 0) + 1

    def summary(self):
        models_str = ", ".join(f"{m}={n}" for m, n in sorted(self.models.items())) or "none"
        return (
            f"LLM calls={self.calls} ({models_str}), "
            f"tokens in={self.prompt_tokens} out={self.output_tokens} thoughts={self.thought_tokens}, "
            f"est=${self.cost_usd:.3f}"
        )


def _make_client():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set")
    return genai.Client(api_key=api_key, http_options={"timeout": 180_000, "api_version": "v1beta"})


def _model_chain(cfg):
    llm = cfg.get("llm") or {}
    primary = llm.get("model", "gemini-helium")
    fallbacks = llm.get("fallback_models") or ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]
    chain = [primary] + [m for m in fallbacks if m != primary]
    return chain


def _call_with_fallback(client, models, contents, schema, thinking_level, tracker):
    """Try each model in order with transient backoff. Returns (parsed_dict, model_used, resp)."""
    last_errors = []
    for model in models:
        cfg_kwargs = {
            "response_mime_type": "application/json",
            "response_schema": schema,
        }
        # Only set thinking_config on models that support thinking levels (Gemini 4 / Helium / 3.5+)
        if thinking_level and not model.endswith("3.1-flash-lite"):
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
        gen_cfg = types.GenerateContentConfig(**cfg_kwargs)

        for attempt in range(2):
            try:
                resp = client.models.generate_content(model=model, contents=contents, config=gen_cfg)
                if not resp.text:
                    raise ValueError("empty model response")
                parsed = json.loads(resp.text)
                tracker.record(model, resp)
                return parsed, model, resp
            except Exception as e:
                msg = f"{type(e).__name__}: {str(e)[:200]}"
                last_errors.append(f"{model}: {msg}")
                if attempt == 0 and _is_busy(msg):
                    time.sleep(15)
                    continue
                break
    raise RuntimeError("; ".join(last_errors))


def apply_summary(it, data):
    it["brief_zh"] = (data.get("brief_zh") or "").strip()
    it["background_zh"] = (data.get("background_zh") or "").strip()
    it["conclusion_zh"] = (data.get("conclusion_zh") or "").strip()
    it["points_zh"] = _clean_points(data.get("points_zh"))
    it["topics"] = [t.strip() for t in (data.get("topics") or []) if isinstance(t, str) and t.strip()]


def summarize_blogs(items, cfg, tracker=None):
    tracker = tracker or UsageTracker()
    if not items:
        return tracker

    blog_cfg = cfg.get("blogs") or {}
    llm_cfg = cfg.get("llm") or {}
    size = blog_cfg.get("batch_size", 4)
    limit = blog_cfg.get("max_chars_per_item", 20000)
    concurrency = llm_cfg.get("concurrency", 4)
    thinking = llm_cfg.get("blog_thinking", "LOW")

    if FAKE:
        for it in items:
            apply_summary(it, {
                "brief_zh": f"[测试] {it['title']} 的核心结论。",
                "background_zh": "[测试] 背景说明。",
                "points_zh": ["[测试] 要点一。", "[测试] 要点二。"],
                "conclusion_zh": "[测试] 结论。",
                "topics": ["test"],
            })
        return tracker

    client = _make_client()
    models = _model_chain(cfg)
    template = load_prompt("blog")
    batches = [items[i:i + size] for i in range(0, len(items), size)]

    def _run_batch(idx, batch):
        posts = "\n\n".join(
            f"### id: {it['id']}\n来源：{it['source']}\n标题：{it['title']}\n正文：\n{it['text'][:limit]}"
            for it in batch
        )
        prompt = template.replace("$N", str(len(batch))).replace("$POSTS", posts)
        t0 = time.monotonic()
        try:
            parsed, used, resp = _call_with_fallback(client, models, prompt, BlogBatchResponse, thinking, tracker)
            by_id = {r.get("id"): r for r in parsed.get("items", []) if isinstance(r, dict)}
            ok = 0
            for it in batch:
                r = by_id.get(it["id"])
                if r:
                    apply_summary(it, r)
                    if it.get("brief_zh") and it.get("points_zh"):
                        ok += 1
            u = getattr(resp, "usage_metadata", None)
            tok = f"in={getattr(u, 'prompt_token_count', 0) or 0} out={getattr(u, 'candidates_token_count', 0) or 0} th={getattr(u, 'thoughts_token_count', 0) or 0}"
            print(f"  [blog batch {idx}] {ok}/{len(batch)} ok in {time.monotonic() - t0:.1f}s ({used}, {tok})", flush=True)
        except Exception as e:
            print(f"  [blog batch {idx}] FAILED: {str(e)[:220]}", flush=True)

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futs = [pool.submit(_run_batch, idx, b) for idx, b in enumerate(batches)]
        for f in as_completed(futs):
            f.result()
    return tracker


def summarize_videos(videos, cfg, tracker=None):
    """One-shot YouTube summarization using content_layers=[TRANSCRIPT].

    Returns dict[video_id -> {"outcome": "ok"|"no_transcript"|"busy"|"refused", "summary": ..., "error": ...}].
    """
    tracker = tracker or UsageTracker()
    if not videos:
        return {}, tracker

    llm_cfg = cfg.get("llm") or {}
    concurrency = min(llm_cfg.get("concurrency", 4), 3)
    thinking = llm_cfg.get("video_thinking", "MEDIUM")

    if FAKE:
        out = {}
        for v in videos:
            out[v["video_id"]] = {
                "outcome": "ok",
                "summary": {
                    "brief_zh": f"[测试] {v['title']} 的核心结论。",
                    "background_zh": "[测试] 视频背景。",
                    "points_zh": ["[测试] 视频要点一。", "[测试] 视频要点二。"],
                    "conclusion_zh": "[测试] 视频结论。",
                    "topics": ["test"],
                },
            }
        return out, tracker

    client = _make_client()
    models = _model_chain(cfg)
    template = load_prompt("video")

    def _run_one(v):
        vid = v["video_id"]
        prompt = (
            template.replace("$CHANNEL", v["channel"])
            .replace("$TITLE", v["title"])
            .replace("$DESCRIPTION", (v.get("description") or "（无）")[:3000])
        )
        part = types.Part(
            file_data=types.FileData(file_uri=v["url"], mime_type="video/mp4"),
            video_metadata=types.VideoMetadata(
                content_layers=[types.VideoMetadataContentLayer.TRANSCRIPT]
            ),
        )
        contents = types.Content(parts=[part, types.Part(text=prompt)])
        t0 = time.monotonic()
        try:
            parsed, used, resp = _call_with_fallback(client, models, contents, VideoSummary, thinking, tracker)
            dt = time.monotonic() - t0
            u = getattr(resp, "usage_metadata", None)
            tok = f"in={getattr(u, 'prompt_token_count', 0) or 0} out={getattr(u, 'candidates_token_count', 0) or 0} th={getattr(u, 'thoughts_token_count', 0) or 0}"
            brief = (parsed.get("brief_zh") or "").strip()
            pts = _clean_points(parsed.get("points_zh"))
            if parsed.get("no_usable_transcript") or not brief or not pts:
                print(f"  [video {vid}] no usable transcript ({dt:.1f}s, {used}, {tok}) - {v['channel']}", flush=True)
                return vid, {"outcome": "no_transcript"}
            print(f"  [video {vid}] ok ({len(pts)} pts, {dt:.1f}s, {used}, {tok}) - {v['channel']}", flush=True)
            return vid, {"outcome": "ok", "summary": parsed}
        except Exception as e:
            msg = str(e)[:240]
            outcome = "busy" if _is_busy(msg) else "refused"
            print(f"  [video {vid}] {outcome} ({time.monotonic() - t0:.1f}s) - {v['channel']}: {msg}", flush=True)
            return vid, {"outcome": outcome, "error": msg}

    results = {}
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futs = [pool.submit(_run_one, v) for v in videos]
        for f in as_completed(futs):
            vid, res = f.result()
            results[vid] = res
    return results, tracker
