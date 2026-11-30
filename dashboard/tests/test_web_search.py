"""web_search chain (ported from LCARS 2026-11-29).

Keyed APIs first when a free key is set, scraped engines rejected when their
rows do not match the query, Wikipedia as the last resort, and an honest TOOL
FAILURE when nothing usable comes back. No network: every backend is stubbed.
"""
import importlib.util
import sys
from pathlib import Path

DASH = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DASH))
_spec = importlib.util.spec_from_file_location("bridge_server_websearch", str(DASH / "bridge_server.py"))
bs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bs)


# ── relevance guard ─────────────────────────────────────────────────────────

JUNK_BING = [  # what Bing served this machine on 2026-11-29
    ("Welcome to Python.org", "https://www.python.org/", "The official home of the Python Programming Language"),
    ("Download Python | Python.org", "https://www.python.org/downloads/", ""),
]
GOOD = [("asyncio.gather vs asyncio.wait - Stack Overflow", "https://stackoverflow.com/q/1",
         "gather returns results in order; wait returns done and pending sets")]


def test_terms_drop_stopwords_and_operators():
    assert bs._ws_terms("site:workaway.info best farm stay in Nepal vs Bhutan") == ["farm", "stay", "nepal", "bhutan"]
    assert bs._ws_terms("c++ vs c#") == ["c++"]     # symbols kept, two-letter words dropped
    assert bs._ws_relevant("c++ vs c#", [("C++ vs C# compared", "u", "")])
    assert bs._ws_relevant("is it on", JUNK_BING)    # nothing to judge by: accepted


def test_junk_rows_rejected_and_real_rows_kept():
    q = "python asyncio gather vs wait"
    assert not bs._ws_relevant(q, JUNK_BING)
    assert bs._ws_relevant(q, GOOD)
    vampire = [("Vampire Weekend - Wikipedia", "https://en.wikipedia.org/wiki/Vampire_Weekend",
                "American rock band formed in New York City")]
    assert not bs._ws_relevant("Kalimpong monastery guest house", vampire)
    assert bs._ws_relevant("Kalimpong", [("Kalimpong", "u", "a town in West Bengal")])


# ── search chain ────────────────────────────────────────────────────────────

def _chain(monkeypatch, results: dict, keys=()):
    """Stub every backend: results[name] is a row list or an Exception."""
    for env in ("OLLAMA_API_KEY", "TAVILY_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    for env in keys:
        monkeypatch.setenv(env, "test-key")
    calls = []

    def make(name):
        def fn(query, limit):
            calls.append(name)
            r = results.get(name, [])
            if isinstance(r, Exception):
                raise r
            return r
        return fn

    for attr, name in (("_ws_ollama", "ollama"), ("_ws_tavily", "tavily"), ("_ws_bing", "bing"),
                       ("_ws_duckduckgo", "ddg"), ("_ws_lite_ddg", "lite"), ("_ws_wikipedia", "wiki")):
        monkeypatch.setattr(bs, attr, make(name))
    return calls


def test_keyed_backends_only_with_a_key(monkeypatch):
    _chain(monkeypatch, {})
    assert [n for n, _, _ in bs._web_search_backends()] == ["Bing", "DuckDuckGo", "DuckDuckGo Lite", "Wikipedia"]
    _chain(monkeypatch, {}, keys=("OLLAMA_API_KEY", "TAVILY_API_KEY"))
    names = [n for n, _, keyed in bs._web_search_backends() if keyed]
    assert names == ["Ollama web search", "Tavily"]


def test_keyed_api_answers_first_and_is_trusted(monkeypatch):
    rows = [("Anything", "https://x.test", "semantic match")]
    calls = _chain(monkeypatch, {"ollama": rows, "bing": GOOD}, keys=("OLLAMA_API_KEY",))
    out = bs.tool_web_search("python asyncio gather vs wait")
    assert calls == ["ollama"] and "https://x.test" in out


def test_failing_key_falls_through(monkeypatch):
    calls = _chain(monkeypatch, {"tavily": RuntimeError("HTTP 432 credits used up"), "bing": GOOD},
                   keys=("TAVILY_API_KEY",))
    out = bs.tool_web_search("python asyncio gather vs wait")
    assert calls == ["tavily", "bing"] and "stackoverflow" in out


def test_junk_is_skipped_not_served(monkeypatch):
    calls = _chain(monkeypatch, {"bing": JUNK_BING, "wiki": GOOD})
    out = bs.tool_web_search("python asyncio gather vs wait")
    assert calls == ["bing", "ddg", "lite", "wiki"]
    assert "python.org" not in out
    assert out.startswith("Source: Wikipedia search only")


def test_nothing_usable_is_an_honest_failure(monkeypatch):
    _chain(monkeypatch, {"bing": JUNK_BING, "ddg": ConnectionError("blocked")})
    out = bs.tool_web_search("python asyncio gather vs wait")
    assert out.startswith("TOOL FAILURE")
    assert "Bing (unrelated results)" in out and "DuckDuckGo (ConnectionError)" in out
    assert "unverified" in out
