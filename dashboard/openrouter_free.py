"""OpenRouter free models: the cloud backup Auto uses after Gemini's free
tier and before the model on this computer (router 1.4.0).

One OpenAI-style endpoint, the `openrouter/free` router, picks among
OpenRouter's free models that support what a request needs (tool calling
here). This module holds everything that does not depend on the bridge: the
key lookup, the request body, the streaming parser, error classification and
a daily request counter. The bridge owns the tool loop (ask_openrouter_stream).
Shared with retail DATA: keep it free of bridge imports.

Spend guard, in layers. Nothing here can pay for anything:
1. Only free model ids are ever sent: `openrouter/free` or an id ending in
   `:free` (is_free_model). build_body raises on anything else, before a
   request exists.
2. Every request caps the price at zero (provider.max_price), so OpenRouter
   refuses a paid endpoint even if a free id were ever repointed.
3. Nothing here buys credits or reads billing. A key on an account with no
   credits cannot be charged.

Privacy: free endpoints may log or train on what they are sent. The bridge
sends the compact local briefing, the recent conversation and read-only tool
results, and refuses to read secret files on this provider's behalf.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Iterable, Optional

API_URL = "https://openrouter.ai/api/v1/chat/completions"
KEY_URL = "https://openrouter.ai/api/v1/key"
FREE_ROUTER = "openrouter/free"
ENV_NAME = "OPENROUTER_API_KEY"
KEYS_PAGE = "https://openrouter.ai/settings/keys"
PRIVACY_PAGE = "https://openrouter.ai/settings/privacy"
# Free-model requests a day on an account that never bought credits (1,000
# after a one-time credit purchase, which this module never suggests). The
# counter resets at UTC midnight. OpenRouter's own 429 is what enforces it.
FREE_DAILY_REQUESTS = 50

_KEY_RE = re.compile(r"^\s*(?:export\s+)?OPENROUTER_API_KEY\s*=\s*(.*?)\s*$")


# ── Spend guard ─────────────────────────────────────────────────────────────

def is_free_model(model_id: str) -> bool:
    """True only for the free router or an explicit `:free` model id."""
    m = (model_id or "").strip().lower()
    return m == FREE_ROUTER or (m.endswith(":free") and "/" in m)


# ── Key lookup ──────────────────────────────────────────────────────────────

_key_lock = threading.Lock()
_key_cache: dict = {}      # str(path) -> (mtime_ns, key)


def _key_from_file(path: Path) -> str:
    """The key one .env file holds, or ''. Re-read only when the file's
    modified time changes."""
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return ""
    with _key_lock:
        hit = _key_cache.get(str(path))
        if hit is not None and hit[0] == mtime:
            return hit[1]
    key = ""
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = _KEY_RE.match(line)
            if m:
                key = m.group(1).strip().strip('"').strip("'")
    except OSError:
        key = ""
    with _key_lock:
        _key_cache[str(path)] = (mtime, key)
    return key


def read_key(env_file=None) -> str:
    """The OpenRouter key. `env_file` is one .env path or several, checked in
    order (retail DATA: the install folder's .env, then the hermes one). A
    .env file wins over the process environment, so a key added or replaced
    while the bridge runs is picked up without a restart."""
    if env_file is None:
        files = ()
    elif isinstance(env_file, (str, os.PathLike)):
        files = (env_file,)
    else:
        files = tuple(env_file)
    for f in files:
        key = _key_from_file(Path(f))
        if key:
            return key
    return (os.environ.get(ENV_NAME) or "").strip()


def mask_key(key: str) -> str:
    """For logs: never the key itself."""
    return f"{key[:8]}...{key[-4:]}" if key and len(key) > 16 else ("set" if key else "missing")


# ── Request body ────────────────────────────────────────────────────────────

def build_body(model: str, messages: list, tools: Optional[list] = None,
               tool_choice: Optional[str] = None, max_tokens: Optional[int] = None) -> dict:
    """Chat-completions body for a free model. Raises ValueError for any
    model id that is not free (spend guard layer 1)."""
    if not is_free_model(model):
        raise ValueError(f"refusing to send a non-free OpenRouter model id: {model!r}")
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        # Spend guard layer 2: never route to an endpoint that charges.
        "provider": {"max_price": {"prompt": 0, "completion": 0}},
    }
    if tools:
        body["tools"] = tools
        if tool_choice:
            body["tool_choice"] = tool_choice
    if max_tokens:
        body["max_tokens"] = int(max_tokens)
    return body


def headers(key: str) -> dict:
    # No attribution headers (HTTP-Referer, X-OpenRouter-Title): they are
    # optional and would only tell OpenRouter more about this machine.
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
            "Accept": "text/event-stream"}


def without_price_cap(body: dict) -> dict:
    """The same body without provider.max_price. Used once, only if
    OpenRouter says no endpoint meets the routing requirements: the model id
    is still a free one, so this cannot cost anything."""
    out = dict(body)
    prov = dict(out.get("provider") or {})
    prov.pop("max_price", None)
    if prov:
        out["provider"] = prov
    else:
        out.pop("provider", None)
    return out


# ── Streaming parser ────────────────────────────────────────────────────────

class StreamResult:
    __slots__ = ("text", "reasoning", "tool_calls", "finish_reason", "model", "usage",
                 "error", "done", "chunks")

    def __init__(self):
        self.text = ""
        self.reasoning = ""
        self.tool_calls: list = []
        self.finish_reason = ""
        self.model = ""
        self.usage: dict = {}
        self.error: Optional[dict] = None
        self.done = False          # saw [DONE] or a finish_reason
        self.chunks = 0


def _new_call_id() -> str:
    # Nine letters and digits: the strictest id format any OpenRouter
    # provider enforces (Mistral), and valid everywhere else.
    return uuid.uuid4().hex[:9]


def parse_stream(lines: Iterable, on_text: Optional[Callable[[str], None]] = None,
                 on_reasoning: Optional[Callable[[str], None]] = None) -> StreamResult:
    """Read an OpenAI-style server-sent-event stream. Comment lines (such as
    OpenRouter's ': OPENROUTER PROCESSING' keep-alive) are skipped. Tool-call
    fragments are joined by their index. An error object, top level or inside
    a chunk, ends the read and lands on .error."""
    res = StreamResult()
    calls: dict = {}           # slot key -> {"id", "name", "arguments"}
    order: list = []
    by_index: dict = {}        # stream index -> slot key it currently feeds
    try:
        for raw in lines:
            line = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            line = line.strip()
            if not line or line.startswith(":") or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                res.done = True
                break
            try:
                ev = json.loads(data)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            res.chunks += 1
            if ev.get("model"):
                res.model = str(ev["model"])
            if isinstance(ev.get("usage"), dict):
                res.usage = ev["usage"]
            if ev.get("error"):
                err = ev["error"]
                res.error = err if isinstance(err, dict) else {"message": str(err)}
                res.finish_reason = "error"
                break
            for ch in ev.get("choices") or []:
                if not isinstance(ch, dict):
                    continue
                delta = ch.get("delta") or {}
                piece = delta.get("content")
                if isinstance(piece, str) and piece:
                    res.text += piece
                    if on_text:
                        on_text(piece)
                think = delta.get("reasoning")
                if isinstance(think, str) and think:
                    res.reasoning += think
                    if on_reasoning:
                        on_reasoning(think)
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index")
                    tid = str(tc.get("id") or "")
                    if idx is None:
                        match = next((k for k in order if tid and calls[k]["id"] == tid), None)
                        key = match if match is not None else (None if (tid or not order) else order[-1])
                    else:
                        key = by_index.get(idx)
                        # Some providers send parallel calls that all carry
                        # index 0: a new id on the same index is a new call.
                        if key is not None and tid and calls[key]["id"] and calls[key]["id"] != tid:
                            key = None
                    if key is None:
                        key = len(order)
                        calls[key] = {"id": "", "name": "", "arguments": ""}
                        order.append(key)
                    if idx is not None:
                        by_index[idx] = key
                    slot = calls[key]
                    if tid:
                        slot["id"] = tid
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] = str(fn["name"])
                    args = fn.get("arguments")
                    if isinstance(args, str):
                        slot["arguments"] += args
                    elif isinstance(args, dict):
                        slot["arguments"] = json.dumps(args)
                fr = ch.get("finish_reason")
                if fr:
                    res.finish_reason = str(fr)
                    res.done = True
                    if fr == "error":
                        err = ch.get("error")
                        res.error = (err if isinstance(err, dict)
                                     else {"code": 502, "message": str(err) if err
                                           else "the model stopped with an error"})
    except Exception as e:   # read timeout, connection reset, broken chunked encoding
        # Keep what already arrived; the caller treats it as a dropped stream.
        res.error = {"code": 502, "message": f"the stream was interrupted ({e.__class__.__name__})"}
        res.finish_reason = "error"
    for i in order:
        slot = calls[i]
        if not slot["name"]:
            continue
        res.tool_calls.append({"id": slot["id"] or _new_call_id(), "type": "function",
                               "function": {"name": slot["name"],
                                            "arguments": slot["arguments"] or "{}"}})
    return res


def parse_arguments(raw) -> dict:
    """A tool call's arguments as a dict; {} when they are not valid JSON."""
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(raw or "{}")
    except ValueError:
        return {}
    return val if isinstance(val, dict) else {}


# ── Errors ──────────────────────────────────────────────────────────────────

def next_utc_midnight(now: Optional[float] = None) -> float:
    now = time.time() if now is None else now
    d = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date() + datetime.timedelta(days=1)
    return datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.timezone.utc).timestamp()


def _header(hdrs: dict, name: str):
    name = name.lower()
    for k, v in (hdrs or {}).items():
        if str(k).lower() == name:
            return v
    return None


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _reset_epoch(hdrs: dict, now: float) -> Optional[float]:
    n = _num(_header(hdrs, "x-ratelimit-reset"))
    if n is None:
        return None
    n = n / 1000.0 if n > 1e11 else n          # epoch ms (documented) or seconds
    return n if n > now else None


# String error codes seen in mid-stream error chunks and error_type fields.
_STRING_CODES = {
    "server_error": 502, "provider_error": 502, "upstream_error": 502, "bad_gateway": 502,
    "internal_error": 502, "service_unavailable": 503, "overloaded": 503, "timeout": 408,
    "request_timeout": 408, "rate_limit": 429, "rate_limited": 429, "rate_limit_exceeded": 429,
    "too_many_requests": 429, "unauthorized": 401, "invalid_api_key": 401, "authentication_error": 401,
    "payment_required": 402, "insufficient_credits": 402, "not_found": 404, "bad_request": 400,
    "invalid_request": 400, "invalid_request_error": 400,
}


def error_from_body(status: int, body: str) -> dict:
    """The error object from a non-200 response body, best effort."""
    try:
        data = json.loads(body or "{}")
    except ValueError:
        return {"code": status, "message": (body or "").strip()[:300]}
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        err.setdefault("code", status)
        return err
    if isinstance(err, str):
        return {"code": status, "message": err}
    return {"code": status, "message": str(data)[:300]}


def classify_error(status: int, err: Optional[dict], resp_headers: Optional[dict] = None,
                   now: Optional[float] = None) -> dict:
    """What a failed request means for Auto. Returns
    {kind, resets_at, retry_after, message, hold, code}:

      daily        free daily request limit; resets at OpenRouter's reset
                   time, else the next UTC midnight
      minute       per-minute limit; worth a short wait and one retry
      upstream     a free model's own provider is busy; retry on the router
      rate         a 429 that names neither limit (the caller asks the key
                   endpoint which one it was)
      unavailable  no endpoint meets the request (404 / 503)
      privacy      account privacy settings rule out every free model
      auth         key refused
      credits      account balance is negative (402)
      other        anything else

    OpenRouter's documented 429 body is the generic "Rate limit exceeded"
    for both free limits, so the headers decide: X-RateLimit-Limit of 20 is
    the per-minute limit, 50 or 1000 the daily one. A 429 that names a free
    model's provider is checked first: that provider's limit headers never
    mean OpenRouter's daily allowance is gone. A mid-stream error (HTTP 200, then an error chunk with a string
    code such as "server_error") is a provider failure. `hold` marks a setup
    problem: Auto stops offering OpenRouter for a while instead of treating
    it as a usage limit."""
    now = time.time() if now is None else now
    err = err if isinstance(err, dict) else {}
    meta = err.get("metadata") if isinstance(err.get("metadata"), dict) else {}
    raw_code = err.get("code")
    try:
        code = int(raw_code)
    except (TypeError, ValueError):
        named = str(raw_code or meta.get("error_type") or "").strip().lower()
        code = _STRING_CODES.get(named, 0) or int(status or 0)
    if status == 200 and code in (0, 200):
        code = 502                     # failed after the stream had started
    msg = str(err.get("message") or "").strip()
    low = msg.lower()
    raw = str(meta.get("raw") or "").lower()
    upstream = bool(meta.get("provider_code") or meta.get("provider_name")
                    or "upstream" in low or "upstream" in raw)
    meta_hdrs = meta.get("headers") if isinstance(meta.get("headers"), dict) else {}
    # With no provider named, metadata.headers are OpenRouter's own (its free
    # limit 429 carries them there). With a provider named they are that
    # provider's, and must not be read as OpenRouter's allowance.
    hdrs = dict(resp_headers or {}) if upstream else {**meta_hdrs, **dict(resp_headers or {})}
    reset = _reset_epoch(hdrs, now)
    cap = _num(_header(hdrs, "x-ratelimit-limit"))
    retry_hint = _num(_header(hdrs, "retry-after")) or _num(_header(meta_hdrs, "retry-after"))
    out = {"kind": "other", "resets_at": None, "retry_after": None, "message": msg, "hold": False,
           "code": code}

    if code == 429 or status == 429:
        if "per-day" in low or "per day" in low or "per_day" in low:
            out.update(kind="daily", resets_at=reset or next_utc_midnight(now))
        elif "per-min" in low or "per min" in low or "per_min" in low:
            out.update(kind="minute", resets_at=reset or now + 60,
                       retry_after=max(1.0, (reset or now + 15) - now))
        elif upstream:
            # A free model's own provider is rate limited. Another free model
            # may well be available right now.
            out.update(kind="upstream", resets_at=now + 120,
                       retry_after=min(max(retry_hint or 2.0, 1.0), 30.0))
        elif cap is not None and cap >= 50:
            out.update(kind="daily", resets_at=reset or next_utc_midnight(now))
        elif (cap is not None and cap <= 20) or (reset is not None and reset - now <= 120):
            out.update(kind="minute", resets_at=reset or now + 60,
                       retry_after=max(1.0, (reset or now + 15) - now))
        else:
            out.update(kind="rate", resets_at=reset or now + 60, retry_after=retry_hint)
        return out
    if code == 401:
        out.update(kind="auth", hold=True)
        return out
    if code == 402:
        out.update(kind="credits", hold=True)
        return out
    if code == 404 and ("data policy" in low or "privacy" in low or "training" in low
                        or "data_collection" in low or "zdr" in low):
        out.update(kind="privacy", hold=True)
        return out
    if code == 404 or (code == 503 and ("routing requirements" in low or "no available model" in low)):
        out.update(kind="unavailable", resets_at=now + 300)
        return out
    if code in (408, 502, 503, 504) or "upstream" in low:
        out.update(kind="upstream", resets_at=now + 120, retry_after=2.0)
        return out
    return out


def daily_left(key_info: Optional[dict]) -> Optional[int]:
    """Free-model requests left today from GET /api/v1/key, or None."""
    data = (key_info or {}).get("data") if isinstance(key_info, dict) else None
    fmr = data.get("free_model_daily_requests") if isinstance(data, dict) else None
    if isinstance(fmr, dict) and fmr.get("remaining") is not None:
        try:
            return int(fmr["remaining"])
        except (TypeError, ValueError):
            return None
    return None


def daily_usage(key_info: Optional[dict]) -> Optional[tuple]:
    """(used, limit) of today's free-model requests, or None."""
    data = (key_info or {}).get("data") if isinstance(key_info, dict) else None
    fmr = data.get("free_model_daily_requests") if isinstance(data, dict) else None
    try:
        return int(fmr["used"]), int(fmr["limit"])
    except (TypeError, ValueError, KeyError):
        return None


def plain_reason(info: dict) -> str:
    """One sentence for the Captain. Never suggests buying credits."""
    kind = info.get("kind")
    if kind == "daily":
        return "OpenRouter's free daily request allowance is used up (it resets at midnight UTC)"
    if kind in ("minute", "rate"):
        return "OpenRouter's free per-minute allowance is used up"
    if kind == "upstream":
        return "OpenRouter's free models are busy right now"
    if kind == "unavailable":
        return "No free OpenRouter model can take this request right now"
    if kind == "privacy":
        return ("OpenRouter's privacy settings rule out the free models. Allow free endpoints "
                f"that may train on inputs at {PRIVACY_PAGE} then it works")
    if kind == "auth":
        return f"OpenRouter refused the API key. Create a new one at {KEYS_PAGE} then it works"
    if kind == "credits":
        return "OpenRouter reports a negative account balance, so it is refusing requests"
    msg = str(info.get("message") or "").strip()
    return f"OpenRouter returned an error: {msg[:200]}" if msg else "OpenRouter returned an error"


# ── Local daily counter ─────────────────────────────────────────────────────
# Requests this process sent today (UTC). Only a fallback for telling the
# daily limit from the per-minute one when the key endpoint cannot be read.

_count_lock = threading.Lock()
_count = {"day": "", "n": 0}


def _utc_day(now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    return datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime("%Y-%m-%d")


def note_request(now: Optional[float] = None) -> int:
    day = _utc_day(now)
    with _count_lock:
        if _count["day"] != day:
            _count.update(day=day, n=0)
        _count["n"] += 1
        return _count["n"]


def requests_today(now: Optional[float] = None) -> int:
    day = _utc_day(now)
    with _count_lock:
        return _count["n"] if _count["day"] == day else 0


# ── Key info (free requests left today) ────────────────────────────────────

def fetch_key_info(key: str, timeout: float = 6.0) -> Optional[dict]:
    """GET /api/v1/key. It carries free_model_daily_requests {used, limit,
    remaining} and does not count against the free-model allowance. None on
    any failure."""
    if not key:
        return None
    import urllib.request
    req = urllib.request.Request(KEY_URL, headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


# ── One streamed call ───────────────────────────────────────────────────────

def chat(body: dict, key: str, on_text: Optional[Callable[[str], None]] = None,
         on_reasoning: Optional[Callable[[str], None]] = None,
         timeout: float = 120.0) -> tuple:
    """POST one chat-completions request and read the stream. Returns
    (StreamResult, http_status, response_headers). An HTTP error status or a
    network failure comes back as a result whose .error is set, never as an
    exception. Re-checks the spend guard, so a hand-built body with a paid
    model id is refused here too."""
    import urllib.error
    import urllib.request
    if not is_free_model(str(body.get("model") or "")):
        raise ValueError(f"refusing to send a non-free OpenRouter model id: {body.get('model')!r}")
    req = urllib.request.Request(API_URL, data=json.dumps(body).encode("utf-8"),
                                 headers=headers(key), method="POST")
    note_request()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = dict(resp.headers.items())
            return parse_stream(resp, on_text, on_reasoning), int(resp.status), hdrs
    except urllib.error.HTTPError as e:
        hdrs = dict(e.headers.items()) if e.headers else {}
        try:
            text = e.read().decode("utf-8", errors="replace")
        except Exception:
            text = ""
        res = StreamResult()
        res.error = error_from_body(e.code, text)
        res.finish_reason = "error"
        return res, int(e.code), hdrs
    except Exception as e:     # URLError, timeout, connection reset
        res = StreamResult()
        res.error = {"code": 0, "message": f"could not reach OpenRouter ({e})"}
        res.finish_reason = "error"
        return res, 0, {}
