"""Pricing tests for scripts/token_bench.py (DEE-72): per-model prices, legacy
pricing for runs without recorded models, unknown-model fallback, the fixed
judge model, and the models object on the debug usage event. No network."""

from __future__ import annotations

import json

import httpx
import pytest

from scripts import token_bench as tb

MTOK = 1_000_000
REC_1M = {
    "calls": 1,
    "input_tokens": MTOK,
    "output_tokens": MTOK,
    "cache_read_input_tokens": MTOK,
    "cache_creation_input_tokens": MTOK,
}
NEW = {"large": "claude-sonnet-5-5", "small": "claude-haiku-5-5"}


def _cost(p_in, p_out, read_mult, write_mult):
    return p_in + p_in * read_mult + p_in * write_mult + p_out


@pytest.fixture(autouse=True)
def _reset_warnings():
    tb._warned_unknown.clear()
    yield
    tb._warned_unknown.clear()


# ---------------------------------------------------------------------------
# Per-model site cost
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("model,expected", [
    ("claude-sonnet-5-5", _cost(2.0, 10.0, 0.05, 1.25)),
    ("claude-sonnet-4-6", _cost(3.0, 15.0, 0.1, 1.25)),
])
def test_large_site_prices(model, expected):
    assert tb._site_cost_usd("agent", REC_1M, {"large": model, "small": "claude-haiku-5-5"}) == pytest.approx(expected)


@pytest.mark.parametrize("model,expected", [
    ("claude-haiku-5-5", _cost(0.10, 0.50, 0.1, 1.25)),
    ("claude-haiku-4-5-20251001", _cost(1.0, 5.0, 0.1, 1.25)),
    ("claude-haiku-4-5", _cost(1.0, 5.0, 0.1, 1.25)),
])
def test_small_site_prices(model, expected):
    models = {"large": "claude-sonnet-5-5", "small": model}
    assert tb._site_cost_usd("enhancer", REC_1M, models) == pytest.approx(expected)
    assert tb._site_cost_usd("history_summarizer", REC_1M, models) == pytest.approx(expected)


def test_sonnet_5_5_cache_rates_exact():
    models = NEW
    read_only = {"cache_read_input_tokens": MTOK}
    write_only = {"cache_creation_input_tokens": MTOK}
    assert tb._site_cost_usd("agent", read_only, models) == pytest.approx(0.10)
    assert tb._site_cost_usd("agent", write_only, models) == pytest.approx(2.50)


def test_small_sites_use_small_model_others_large():
    models = {"large": "claude-sonnet-4-6", "small": "claude-haiku-5-5"}
    for site in ("agent", "generation_stream", "fiqh_sea", "fiqh_classifier", "intent_classifier", "translator"):
        assert tb._site_cost_usd(site, REC_1M, models) == pytest.approx(_cost(3.0, 15.0, 0.1, 1.25))
    assert tb.SMALL_LLM_SITES == {"enhancer", "history_summarizer"}


def test_either_slot_may_hold_any_priced_model():
    swapped = {"large": "claude-haiku-5-5", "small": "claude-sonnet-5-5"}
    assert tb._site_cost_usd("agent", REC_1M, swapped) == pytest.approx(_cost(0.10, 0.50, 0.1, 1.25))
    assert tb._site_cost_usd("enhancer", REC_1M, swapped) == pytest.approx(_cost(2.0, 10.0, 0.05, 1.25))


# ---------------------------------------------------------------------------
# Legacy pricing (runs without recorded models)
# ---------------------------------------------------------------------------

def _old_formula(site, rec):
    """The pre-DEE-72 formula, reproduced verbatim."""
    p_in, p_out = (1.0, 5.0) if site == "enhancer" else (3.0, 15.0)
    return (
        rec.get("input_tokens", 0) * p_in
        + rec.get("cache_read_input_tokens", 0) * p_in * 0.1
        + rec.get("cache_creation_input_tokens", 0) * p_in * 1.25
        + rec.get("output_tokens", 0) * p_out
    ) / MTOK


_SAMPLE_BY_SITE = {
    "agent": {"calls": 3, "input_tokens": 1234, "output_tokens": 456, "cache_read_input_tokens": 7890, "cache_creation_input_tokens": 321},
    "enhancer": {"calls": 1, "input_tokens": 400, "output_tokens": 30, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
    "generation_stream": {"calls": 1, "input_tokens": 5000, "output_tokens": 900, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 0},
}


@pytest.mark.parametrize("models", [None, {}])
def test_no_models_prices_exactly_as_before(models):
    for site, rec in _SAMPLE_BY_SITE.items():
        assert tb._site_cost_usd(site, rec, models) == pytest.approx(_old_formula(site, rec), rel=0, abs=1e-15)


def _entry(turns):
    return {"id": "e", "slice": "general", "expect": "agent", "turns": turns}


def test_aggregate_legacy_run_matches_old_cost():
    turns = [{"usage_by_site": _SAMPLE_BY_SITE}]  # no "models" key: a pre-DEE-72 record
    agg = tb._aggregate([_entry(turns)])
    expected = sum(_old_formula(s, r) for s, r in _SAMPLE_BY_SITE.items())
    assert agg["cost_usd"] == round(expected, 4)
    assert agg["pricing_models"] == {"large": "claude-sonnet-4-6", "small": "claude-haiku-4-5"}


def test_aggregate_prices_each_turn_by_its_models():
    rec = {"agent": dict(REC_1M)}
    turns = [{"usage_by_site": rec, "models": NEW}, {"usage_by_site": rec}]  # second turn: legacy
    agg = tb._aggregate([_entry(turns)])
    assert agg["cost_usd"] == pytest.approx(_cost(2.0, 10.0, 0.05, 1.25) + _cost(3.0, 15.0, 0.1, 1.25))


def test_aggregate_uses_run_models_when_turn_has_none():
    turns = [{"usage_by_site": {"agent": dict(REC_1M)}}]
    agg = tb._aggregate([_entry(turns)], NEW)
    assert agg["cost_usd"] == pytest.approx(_cost(2.0, 10.0, 0.05, 1.25))
    assert agg["models"] == NEW
    assert agg["pricing_models"] == NEW


def test_usage_table_uses_models():
    table = tb._usage_table_md({"agent": dict(REC_1M)}, NEW)
    assert f"| {_cost(2.0, 10.0, 0.05, 1.25):.4f} |" in table
    legacy = tb._usage_table_md({"agent": dict(REC_1M)})
    assert f"| {_cost(3.0, 15.0, 0.1, 1.25):.4f} |" in legacy


# ---------------------------------------------------------------------------
# Unknown models / Haiku 5.5 tier warning
# ---------------------------------------------------------------------------

def test_unknown_model_warns_and_uses_slot_5_5_price(capsys):
    models = {"large": "claude-opus-9", "small": "claude-mystery"}
    assert tb._site_cost_usd("agent", REC_1M, models) == pytest.approx(_cost(2.0, 10.0, 0.05, 1.25))
    assert tb._site_cost_usd("enhancer", REC_1M, models) == pytest.approx(_cost(0.10, 0.50, 0.1, 1.25))
    out = capsys.readouterr().out
    assert "claude-opus-9" in out and "claude-mystery" in out and "WARNING" in out
    agg = tb._aggregate([_entry([{"usage_by_site": {"agent": dict(REC_1M)}, "models": models}])], models)
    assert agg["pricing_models"] == {"large": "claude-sonnet-5-5", "small": "claude-haiku-5-5"}
    assert agg["models"] == models


def test_haiku_5_5_over_100k_prompt_warns(capsys):
    big = {"calls": 2, "input_tokens": 150_000, "cache_read_input_tokens": 60_000,
           "cache_creation_input_tokens": 0, "output_tokens": 10}
    small = {"calls": 2, "input_tokens": 1_000, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0, "output_tokens": 10}
    flagged = tb._warn_haiku_5_5_tier({"enhancer": big, "agent": big}, NEW)
    assert flagged == ["enhancer"]  # agent is Sonnet 5.5 here
    assert "WARNING" in capsys.readouterr().out
    assert tb._warn_haiku_5_5_tier({"agent": big}, {"large": "claude-haiku-5-5", "small": "claude-haiku-5-5"}) == ["agent"]
    assert tb._warn_haiku_5_5_tier({"enhancer": small}, NEW) == []


# ---------------------------------------------------------------------------
# Judge model
# ---------------------------------------------------------------------------

def test_judge_model_is_fixed_and_ignores_large_llm(monkeypatch, tmp_path):
    import dotenv
    import anthropic

    assert tb.JUDGE_MODEL == "claude-sonnet-4-6"
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setenv("LARGE_LLM", "claude-sonnet-5-5")
    calls = []

    class _Msgs:
        def create(self, **kwargs):
            calls.append(kwargs)
            verdict = {"a": {"groundedness": 4}, "b": {"groundedness": 4}, "winner": "tie", "reason": "r"}
            from types import SimpleNamespace
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(verdict))])

    class _Client:
        def __init__(self, *a, **k):
            self.messages = _Msgs()

    monkeypatch.setattr(anthropic, "Anthropic", _Client)

    def run(label):
        return {"mode": "token-bench", "label": label, "entries": [
            {"id": "gen-x", "turns": [{"query": "q", "answer": f"answer {label}"}]}]}

    snap = tmp_path / "snap.md"
    snap.write_text("".join(f"```json\n{json.dumps(run(l))}\n```\n" for l in ("base", "cand")), encoding="utf-8")
    args = tb.parse_args(["--judge", "base", "cand", "--emit-snapshot", str(snap)])
    assert tb.run_judge(args) == 0
    assert [c["model"] for c in calls] == ["claude-sonnet-4-6"]
    assert calls[0]["max_tokens"] == 500
    for key in ("thinking", "temperature", "output_config"):
        assert key not in calls[0]


# ---------------------------------------------------------------------------
# Server -> bench: the models object on the usage event
# ---------------------------------------------------------------------------

def test_usage_event_carries_models(monkeypatch):
    import core.config as config
    from core import pipeline_langgraph as pipeline_mod

    monkeypatch.setenv("TOKEN_BENCH_DEBUG", "1")
    monkeypatch.setattr(config, "LARGE_LLM", "claude-sonnet-5-5")
    monkeypatch.setattr(config, "SMALL_LLM", "claude-haiku-4-5-20251001")
    event = pipeline_mod._maybe_usage_sse()
    data = json.loads(event.split("data: ", 1)[1])
    assert data["models"] == {"large": "claude-sonnet-5-5", "small": "claude-haiku-4-5-20251001"}


def _sse_body(models):
    usage = {"by_site": {"agent": dict(REC_1M)}, "totals": {}}
    if models is not None:
        usage["models"] = models
    events = [("response_chunk", {"token": "hi"}), ("usage", usage), ("done", {})]
    return "".join(f"event: {t}\ndata: {json.dumps(d)}\n\n" for t, d in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("models", [NEW, None])
async def test_drive_turn_stores_models(models):
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=_sse_body(models)))
    async with httpx.AsyncClient(transport=transport) as client:
        turn = await tb._drive_turn(client, "http://bench.invalid", "q", "s", "english")
    assert turn["models"] == models
    assert turn["usage_present"] is True


def test_run_bench_writes_models_at_top_level(monkeypatch):
    import asyncio
    import tests.golden_queries as golden

    monkeypatch.setattr(golden, "entries", lambda slice_filter=None, ids=None: [
        {"id": "gen-a", "slice": "general", "expect": "agent", "language": "english", "turns": ["q"]}])
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=_sse_body(NEW)))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw))
    payload = asyncio.run(tb.run_bench(tb.parse_args(["--no-snapshot"])))
    assert payload["models"] == NEW
    assert payload["overall"]["pricing_models"] == NEW
    assert payload["overall"]["cost_usd"] == round(_cost(2.0, 10.0, 0.05, 1.25), 4)
