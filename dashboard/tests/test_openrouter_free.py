"""openrouter_free: the spend guard, the stream parser, error rules and the
key lookup. A small local HTTP server stands in for OpenRouter, so the real
urllib path runs without any network call or any OpenRouter request.

    cd dashboard
    python -m pytest tests/test_openrouter_free.py -q
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import openrouter_free as orf  # noqa: E402


def sse(*events, done=True, comments=True):
    lines = []
    if comments:
        lines.append(": OPENROUTER PROCESSING")
        lines.append("")
    for ev in events:
        lines.append("data: " + json.dumps(ev))
        lines.append("")
    if done:
        lines.append("data: [DONE]")
        lines.append("")
    return [(l + "\n").encode("utf-8") for l in lines]


def chunk(content=None, tool_calls=None, finish=None, model="z-ai/glm-5:free", reasoning=None, usage=None):
    delta = {}
    if content is not None:
        delta["content"] = content
    if reasoning is not None:
        delta["reasoning"] = reasoning
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    ev = {"id": "gen-1", "model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage:
        ev["usage"] = usage
    return ev


# ── spend guard ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("mid,ok", [
    ("openrouter/free", True), ("OpenRouter/Free", True), ("meta-llama/llama-4-scout:free", True),
    ("openai/gpt-4o", False), ("openrouter/auto", False), (":free", False), ("free", False), ("", False),
    ("anthropic/claude-opus-5", False), ("deepseek/deepseek-r2:freebie", False),
])
def test_only_free_ids_pass(mid, ok):
    assert orf.is_free_model(mid) is ok


def test_build_body_refuses_paid_ids_and_caps_price_at_zero():
    with pytest.raises(ValueError):
        orf.build_body("openai/gpt-4o", [])
    b = orf.build_body("openrouter/free", [{"role": "user", "content": "hi"}],
                       tools=[{"type": "function", "function": {"name": "x"}}], tool_choice="none")
    assert b["provider"]["max_price"] == {"prompt": 0, "completion": 0}
    assert b["stream"] is True and b["tool_choice"] == "none" and len(b["tools"]) == 1
    assert "tool_choice" not in orf.build_body("openrouter/free", [], tool_choice="none")
    nocap = orf.without_price_cap(b)
    assert "provider" not in nocap and b["provider"]["max_price"] == {"prompt": 0, "completion": 0}


def test_chat_refuses_a_paid_id_before_any_request(monkeypatch):
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("no request may be sent"))
    with pytest.raises(ValueError):
        orf.chat({"model": "openai/gpt-4o", "messages": []}, "sk-or-test")


def test_headers_carry_no_attribution():
    h = orf.headers("sk-or-test")
    assert h["Authorization"] == "Bearer sk-or-test"
    assert not any(k.lower() in ("http-referer", "x-title", "x-openrouter-title") for k in h)


# ── stream parser ───────────────────────────────────────────────────────────

def test_text_stream_with_comments_usage_and_model():
    got = []
    res = orf.parse_stream(sse(chunk("Hel"), chunk("lo"), chunk(finish="stop"),
                               chunk(finish="stop", usage={"prompt_tokens": 12, "completion_tokens": 3})),
                           on_text=got.append)
    assert res.text == "Hello" and got == ["Hel", "lo"]
    assert (res.finish_reason, res.model, res.done) == ("stop", "z-ai/glm-5:free", True)
    assert res.usage == {"prompt_tokens": 12, "completion_tokens": 3}
    assert res.error is None and res.tool_calls == []


def test_tool_call_fragments_are_joined_by_index():
    res = orf.parse_stream(sse(
        chunk(tool_calls=[{"index": 0, "id": "call_a", "type": "function",
                           "function": {"name": "web_search", "arguments": '{"que'}}]),
        chunk(tool_calls=[{"index": 0, "function": {"arguments": 'ry": "tides"}'}}]),
        chunk(tool_calls=[{"index": 1, "type": "function", "function": {"name": "read_file", "arguments": ""}}]),
        chunk(tool_calls=[{"index": 1, "function": {"arguments": '{"path": "a.txt"}'}}]),
        chunk(finish="tool_calls")))
    assert [c["function"]["name"] for c in res.tool_calls] == ["web_search", "read_file"]
    assert orf.parse_arguments(res.tool_calls[0]["function"]["arguments"]) == {"query": "tides"}
    assert res.tool_calls[0]["id"] == "call_a"
    gen = res.tool_calls[1]["id"]
    assert len(gen) == 9 and gen.isalnum()          # a missing id gets a Mistral-safe one
    assert res.finish_reason == "tool_calls"


def test_whole_tool_call_without_index_and_dict_arguments():
    res = orf.parse_stream(sse(chunk(tool_calls=[
        {"id": "x1", "function": {"name": "web_search", "arguments": {"query": "a"}}},
        {"id": "x2", "function": {"name": "read_file", "arguments": {"path": "b"}}}]), chunk(finish="tool_calls")))
    assert [(c["id"], orf.parse_arguments(c["function"]["arguments"])) for c in res.tool_calls] == [
        ("x1", {"query": "a"}), ("x2", {"path": "b"})]


def test_reasoning_goes_to_its_own_channel():
    thought = []
    res = orf.parse_stream(sse(chunk(reasoning="thinking..."), chunk("answer"), chunk(finish="stop")),
                           on_reasoning=thought.append)
    assert res.text == "answer" and thought == ["thinking..."]


def test_mid_stream_error_chunk_stops_the_read():
    err = {"id": "c", "model": "x/y:free", "error": {"code": 502, "message": "Provider disconnected unexpectedly"},
           "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}]}
    res = orf.parse_stream(sse(chunk("partial "), err, chunk("never")))
    assert res.text == "partial "
    assert res.error["code"] == 502 and res.finish_reason == "error"


def test_stream_cut_short_is_not_done():
    res = orf.parse_stream(sse(chunk("half"), done=False))
    assert not res.done


def test_bad_arguments_become_empty():
    assert orf.parse_arguments("{not json") == {}
    assert orf.parse_arguments("[1,2]") == {}
    assert orf.parse_arguments("") == {}


# ── error rules ─────────────────────────────────────────────────────────────

NOW = 1_800_000_000.0


def err429(meta=None):
    e = {"code": 429, "message": "Rate limit exceeded", "metadata": {"error_type": "rate_limit_exceeded"}}
    if meta:
        e["metadata"].update(meta)
    return e


def test_daily_limit_from_headers_resets_at_their_time():
    reset_ms = int((NOW + 5 * 3600) * 1000)
    info = orf.classify_error(429, err429(), {"X-RateLimit-Limit": "50", "X-RateLimit-Remaining": "0",
                                              "X-RateLimit-Reset": str(reset_ms)}, now=NOW)
    assert info["kind"] == "daily" and info["resets_at"] == pytest.approx(NOW + 5 * 3600)
    assert not info["hold"]


def test_daily_limit_in_metadata_headers_and_utc_midnight_default():
    info = orf.classify_error(429, err429({"headers": {"X-RateLimit-Limit": "1000"}}), now=NOW)
    assert info["kind"] == "daily" and info["resets_at"] == orf.next_utc_midnight(NOW)


def test_per_minute_limit_waits_briefly():
    info = orf.classify_error(429, err429(), {"x-ratelimit-limit": "20",
                                              "x-ratelimit-reset": str(int((NOW + 8) * 1000))}, now=NOW)
    assert info["kind"] == "minute" and info["retry_after"] == pytest.approx(8)


def test_upstream_rate_limit_retries_on_the_router():
    info = orf.classify_error(429, err429({"provider_code": "rate_limited", "provider_name": "Chutes"}),
                              {"Retry-After": "4"}, now=NOW)
    assert info["kind"] == "upstream" and info["retry_after"] == 4


def test_unlabelled_429_is_left_for_the_key_check():
    assert orf.classify_error(429, err429(), now=NOW)["kind"] == "rate"


@pytest.mark.parametrize("status,msg,kind,hold", [
    (401, "No auth credentials found", "auth", True),
    (402, "Insufficient credits", "credits", True),
    (404, "No endpoints found matching your data policy (Free model training)", "privacy", True),
    (404, "No endpoints found that support tool use", "unavailable", False),
    (503, "There is no available model provider that meets your routing requirements", "unavailable", False),
    (502, "Provider returned error", "upstream", False),
    (408, "Your request timed out", "upstream", False),
    (400, "Invalid model specified", "other", False),
])
def test_other_errors(status, msg, kind, hold):
    info = orf.classify_error(status, {"code": status, "message": msg}, now=NOW)
    assert (info["kind"], info["hold"]) == (kind, hold)


def test_error_body_parsing():
    assert orf.error_from_body(401, '{"error":{"code":401,"message":"User not found."}}')["message"] == "User not found."
    assert orf.error_from_body(500, "<html>oops</html>") == {"code": 500, "message": "<html>oops</html>"}
    assert orf.error_from_body(403, '{"error":"flagged"}') == {"code": 403, "message": "flagged"}


def test_plain_reasons_never_push_a_purchase():
    for kind in ("daily", "minute", "rate", "upstream", "unavailable", "privacy", "auth", "credits", "other"):
        text = orf.plain_reason({"kind": kind, "message": "Add 10 credits to unlock 1000 free model requests"}
                                if kind != "other" else {"kind": kind})
        low = text.lower()
        assert "buy" not in low and "purchase" not in low and "add 10" not in low and "$" not in text, text
        assert "—" not in text


def test_next_utc_midnight():
    t = orf.next_utc_midnight(NOW)
    assert t > NOW and t - NOW <= 86400 and int(t) % 86400 == 0


def test_key_info_parsing():
    info = {"data": {"free_model_daily_requests": {"used": 47, "limit": 50, "remaining": 3}}}
    assert orf.daily_left(info) == 3 and orf.daily_usage(info) == (47, 50)
    assert orf.daily_left({}) is None and orf.daily_usage(None) is None


# ── key lookup ──────────────────────────────────────────────────────────────

def test_key_from_env_file_wins_and_updates_without_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-from-environ")
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nOPENROUTER_API_KEY=\"sk-or-v1-first\"\n", encoding="utf-8")
    assert orf.read_key(env) == "sk-or-v1-first"
    time.sleep(0.02)
    env.write_text("OPENROUTER_API_KEY=sk-or-v1-second\n", encoding="utf-8")
    os.utime(env, ns=(time.time_ns(), time.time_ns() + 5_000_000))
    assert orf.read_key(env) == "sk-or-v1-second"
    env.write_text("# nothing here\n", encoding="utf-8")
    os.utime(env, ns=(time.time_ns(), time.time_ns() + 10_000_000))
    assert orf.read_key(env) == "sk-or-from-environ"
    assert orf.read_key(tmp_path / "missing.env") == "sk-or-from-environ"
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert orf.read_key(None) == ""


def test_key_from_several_env_files_in_order(tmp_path, monkeypatch):
    # Retail DATA: the install folder's .env first, then the hermes one.
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    install, hermes = tmp_path / "install.env", tmp_path / "hermes.env"
    hermes.write_text("OPENROUTER_API_KEY=sk-or-v1-hermes\n", encoding="utf-8")
    assert orf.read_key([install, hermes]) == "sk-or-v1-hermes"      # first file missing
    install.write_text("OTHER=1\n", encoding="utf-8")
    assert orf.read_key((install, hermes)) == "sk-or-v1-hermes"      # first file has no key
    install.write_text("export OPENROUTER_API_KEY='sk-or-v1-install'\n", encoding="utf-8")
    os.utime(install, ns=(time.time_ns(), time.time_ns() + 5_000_000))
    assert orf.read_key([install, hermes]) == "sk-or-v1-install"     # first file wins
    assert orf.read_key(str(hermes)) == "sk-or-v1-hermes"            # a plain string path works
    assert orf.read_key([]) == ""


def test_mask_key_never_shows_the_key():
    m = orf.mask_key("sk-or-v1-0123456789abcdef0123456789")
    assert "0123456789abcdef" not in m and m.startswith("sk-or-v1")
    assert orf.mask_key("") == "missing"


# ── the real HTTP path, against a local stand-in ────────────────────────────

class _Fake(BaseHTTPRequestHandler):
    script = []          # (status, headers, body bytes or list of SSE lines)
    seen = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _Fake.seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                           "body": json.loads(self.rfile.read(n) or b"{}")})
        status, hdrs, body = _Fake.script.pop(0)
        self.send_response(status)
        for k, v in hdrs.items():
            self.send_header(k, v)
        self.end_headers()
        if isinstance(body, list):
            for line in body:
                self.wfile.write(line)
                self.wfile.flush()
        else:
            self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture()
def fake_openrouter(monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    monkeypatch.setattr(orf, "API_URL", f"http://127.0.0.1:{srv.server_address[1]}/api/v1/chat/completions")
    _Fake.script, _Fake.seen = [], []
    yield _Fake
    srv.shutdown()
    srv.server_close()


def test_chat_streams_over_http(fake_openrouter):
    fake_openrouter.script.append((200, {"Content-Type": "text/event-stream"},
                                   sse(chunk("Tides are "), chunk("caused by the moon."), chunk(finish="stop"))))
    got = []
    res, status, hdrs = orf.chat(orf.build_body("openrouter/free", [{"role": "user", "content": "tides?"}]),
                                 "sk-or-test", on_text=got.append, timeout=10)
    assert status == 200 and res.error is None and res.done
    assert "".join(got) == "Tides are caused by the moon."
    sent = fake_openrouter.seen[0]
    assert sent["auth"] == "Bearer sk-or-test"
    assert sent["body"]["model"] == "openrouter/free"
    assert sent["body"]["provider"]["max_price"] == {"prompt": 0, "completion": 0}


def test_chat_returns_http_errors_with_headers(fake_openrouter):
    body = json.dumps({"error": err429()}).encode()
    fake_openrouter.script.append((429, {"Content-Type": "application/json", "X-RateLimit-Limit": "50",
                                         "X-RateLimit-Remaining": "0",
                                         "X-RateLimit-Reset": str(int((time.time() + 3600) * 1000))}, body))
    res, status, hdrs = orf.chat(orf.build_body("openrouter/free", []), "sk-or-test", timeout=10)
    assert status == 429 and res.error["code"] == 429
    assert orf.classify_error(status, res.error, hdrs)["kind"] == "daily"


def test_chat_network_failure_is_an_error_not_an_exception(monkeypatch):
    monkeypatch.setattr(orf, "API_URL", "http://127.0.0.1:9/api/v1/chat/completions")
    res, status, hdrs = orf.chat(orf.build_body("openrouter/free", []), "sk-or-test", timeout=3)
    assert status == 0 and res.error and "could not reach OpenRouter" in res.error["message"]
    assert orf.classify_error(status, res.error)["kind"] == "other"


# ── review fixes (Riker, 2026-11-30) ────────────────────────────────────────

def test_parallel_calls_sharing_an_index_stay_separate():
    res = orf.parse_stream(sse(
        chunk(tool_calls=[{"index": 0, "id": "call_a",
                           "function": {"name": "web_search", "arguments": "{\"query\""}}]),
        chunk(tool_calls=[{"index": 0, "function": {"arguments": ": \"x\"}"}}]),
        chunk(tool_calls=[{"index": 0, "id": "call_b",
                           "function": {"name": "read_file", "arguments": "{\"path\": \"y\"}"}}]),
        chunk(finish="tool_calls")))
    assert [c["function"]["name"] for c in res.tool_calls] == ["web_search", "read_file"]
    assert [c["id"] for c in res.tool_calls] == ["call_a", "call_b"]
    assert orf.parse_arguments(res.tool_calls[0]["function"]["arguments"]) == {"query": "x"}
    assert orf.parse_arguments(res.tool_calls[1]["function"]["arguments"]) == {"path": "y"}


@pytest.mark.parametrize("code", [502, "server_error"])
def test_mid_stream_error_chunk_is_an_upstream_failure(code):
    err = {"id": "cmpl-abc123", "object": "chat.completion.chunk", "model": "openai/gpt-4o",
           "provider": "openai", "error": {"code": code, "message": "Provider disconnected unexpectedly"},
           "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}]}
    res = orf.parse_stream(sse(chunk("Hel"), err))
    assert res.text == "Hel" and res.error
    assert orf.classify_error(200, res.error, {}, now=NOW)["kind"] == "upstream"


def test_finish_reason_error_without_an_error_object_is_still_an_error():
    res = orf.parse_stream(sse(chunk("x"), chunk(finish="error")))
    assert res.error and res.finish_reason == "error"
    assert orf.classify_error(200, res.error, {}, now=NOW)["kind"] == "upstream"


def test_a_read_failure_keeps_the_partial_reply():
    def lines():
        yield ("data: " + json.dumps(chunk("partial")) + "\n").encode("utf-8")
        raise TimeoutError("The read operation timed out")
    res = orf.parse_stream(lines())
    assert res.text == "partial"
    assert res.error["code"] == 502 and "interrupted" in res.error["message"]
    assert orf.classify_error(200, res.error, {}, now=NOW)["kind"] == "upstream"


def test_a_provider_429_is_never_read_as_the_daily_limit():
    named = err429({"provider_name": "Chutes", "headers": {"X-RateLimit-Limit": "100",
                                                         "X-RateLimit-Remaining": "0"}})
    assert orf.classify_error(429, named, {}, now=NOW)["kind"] == "upstream"
    # OpenRouter's own limit headers (response or metadata, no provider) still decide.
    assert orf.classify_error(429, err429(), {"X-RateLimit-Limit": "50"}, now=NOW)["kind"] == "daily"
    own = err429({"provider_name": None, "headers": {"X-RateLimit-Limit": "50"}})
    assert orf.classify_error(429, own, {}, now=NOW)["kind"] == "daily"
    # The message naming the daily limit wins over everything.
    text = {"code": 429, "message": "Rate limit exceeded: free-models-per-day",
            "metadata": {"provider_name": "x"}}
    assert orf.classify_error(429, text, {}, now=NOW)["kind"] == "daily"


@pytest.mark.parametrize("code,kind", [("rate_limit_exceeded", "rate"), ("invalid_api_key", "auth"),
                                       ("timeout", "upstream"), ("bad_request", "other")])
def test_string_error_codes(code, kind):
    assert orf.classify_error(0, {"code": code, "message": "x"}, {}, now=NOW)["kind"] == kind


def test_daily_counter_resets_each_utc_day():
    orf._count.update(day="", n=0)
    assert orf.note_request(NOW) == 1 and orf.note_request(NOW + 10) == 2
    assert orf.requests_today(NOW) == 2
    assert orf.requests_today(NOW + 86400) == 0
    assert orf.note_request(NOW + 86400) == 1
    orf._count.update(day="", n=0)
