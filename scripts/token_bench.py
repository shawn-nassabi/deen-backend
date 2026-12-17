"""
Token-usage bench for the agentic pipeline (token-cost initiative, Phase 0).

Drives a LIVE local server (real Anthropic + Pinecone + Redis/Postgres via the
dev .env) over the golden query set in tests/golden_queries.py, and records a
per-call-site token/cost breakdown per request from the debug `usage` SSE
event emitted by core/pipeline_langgraph.py.

The fiqh and general pipelines are different code paths, so results are
aggregated and reported as separate slices (general / fiqh / routing).

Run:
    # 1. Start the server WITH the debug usage event enabled:
    #    PowerShell:  $env:TOKEN_BENCH_DEBUG="1"; uvicorn main:app --port 8000
    #    bash:        TOKEN_BENCH_DEBUG=1 uvicorn main:app --port 8000
    # 2. Run the bench (defaults: all 32 entries, sequential):
    python scripts/token_bench.py --label phase-0-baseline
    python scripts/token_bench.py --label phase-0-fiqh --slice fiqh
    python scripts/token_bench.py --ids gen-patience,fiqh-shrimp --no-snapshot
    python scripts/token_bench.py --label dee61-quick --effort-level quick   # DEE-61 quick vs high

    # A/B LLM-judge between two recorded runs (same golden ids, blind pairs):
    python scripts/token_bench.py --judge phase-0-baseline phase-1-candidate

Snapshots append to documentation/token_baseline.md (markdown section + JSON
code block, mirroring scripts/loadtest_agentic.py -> documentation/async_baseline.md
so a future ratchet test can regex-parse them).

Cost model (list prices, USD per MTok; cache multipliers apply to the input
price; cache write = 5-minute TTL):
    claude-sonnet-5-5           $2    in / $10   out, cache read 0.05x, write 1.25x
    claude-haiku-5-5            $0.10 in / $0.50 out, cache read 0.1x,  write 1.25x
                                (the up-to-100K-token prompt tier; a warning is
                                printed when a Haiku 5.5 site averages more)
    claude-sonnet-4-6           $3    in / $15   out, cache read 0.1x,  write 1.25x
    claude-haiku-4-5[-YYYYMMDD] $1    in / $5    out, cache read 0.1x,  write 1.25x

Each run is priced by the models it ran on: the server adds a "models"
object ({"large": LARGE_LLM, "small": SMALL_LLM}) to the debug `usage` event,
each turn stores it and the run payload records it at top level. Small-model
sites (SMALL_LLM_SITES) are priced with the small model, every other site
with the large one. Runs / turns recorded before DEE-72 carry no models and
are priced exactly as before (Sonnet 4.6 / Haiku 4.5). An unknown model id
prints a warning and is priced at the 5.5 model of its slot; the model
actually used for pricing is recorded in the aggregate ("pricing_models").

The A/B judge always uses JUDGE_MODEL (claude-sonnet-4-6, the model past
verdicts used), independent of LARGE_LLM.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

try:  # Windows consoles default to cp1252; golden set contains Urdu/Arabic.
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

DEFAULT_URL = "http://127.0.0.1:8000"
DEFAULT_SNAPSHOT = "documentation/token_baseline.md"
REQUEST_TIMEOUT_S = 240.0

USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

# Sites that run on SMALL_LLM (both use core.chat_models.get_enhancer_model);
# every other site runs on LARGE_LLM. Keep in sync with core/chat_models.py.
# No recorded run contains history_summarizer, so old numbers do not move.
SMALL_LLM_SITES = {"enhancer", "history_summarizer"}

# model -> (input $/MTok, output $/MTok, cache-read mult, cache-write mult)
MODEL_PRICES: Dict[str, Tuple[float, float, float, float]] = {
    "claude-sonnet-5-5": (2.0, 10.0, 0.05, 1.25),
    "claude-haiku-5-5": (0.10, 0.50, 0.1, 1.25),  # <=100K-token prompt tier
    "claude-sonnet-4-6": (3.0, 15.0, 0.1, 1.25),
    "claude-haiku-4-5": (1.0, 5.0, 0.1, 1.25),
}
# Runs recorded without a "models" object (everything before DEE-72).
LEGACY_MODELS = {"large": "claude-sonnet-4-6", "small": "claude-haiku-4-5-20251001"}
# Fallback price for an unknown model id, by slot.
UNKNOWN_MODEL_FALLBACK = {"large": "claude-sonnet-5-5", "small": "claude-haiku-5-5"}
HAIKU_5_5_TIER_LIMIT = 100_000  # prompt tokens per call

JUDGE_MODEL = "claude-sonnet-4-6"

_HAIKU_4_5 = re.compile(r"^claude-haiku-4-5(-\d{8})?$")
_warned_unknown: set = set()

RETRIEVAL_STEPS = {
    "retrieve_shia_documents_tool",
    "retrieve_sunni_documents_tool",
    "retrieve_quran_tafsir_tool",
}
FIQH_STEPS_PREFIX = "fiqh_"

ANSWER_SNAPSHOT_CAP = 6000  # chars stored per answer (judge input)


# ---------------------------------------------------------------------------
# SSE client
# ---------------------------------------------------------------------------


def _parse_sse(raw: str) -> List[Tuple[str, Any]]:
    """Parse an SSE body into (event_type, data) tuples."""
    events: List[Tuple[str, Any]] = []
    for block in raw.split("\n\n"):
        event_type = None
        data_lines: List[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                event_type = line[len("event: "):].strip()
            elif line.startswith("data: "):
                data_lines.append(line[len("data: "):])
        if event_type is None:
            continue
        data_raw = "\n".join(data_lines)
        try:
            data = json.loads(data_raw) if data_raw else {}
        except json.JSONDecodeError:
            data = {"_raw": data_raw}
        events.append((event_type, data))
    return events


async def _drive_turn(
    client,
    url: str,
    query: str,
    session_id: str,
    language: str,
    effort_level: Optional[str] = None,
) -> Dict[str, Any]:
    body = {"user_query": query, "session_id": session_id, "language": language}
    if effort_level:
        # DEE-61: omitted unless --effort-level is given (server default: high).
        body["effort_level"] = effort_level
    started = time.perf_counter()
    chunks: List[str] = []
    async with client.stream("POST", f"{url}/chat/stream/agentic", json=body) as resp:
        resp.raise_for_status()
        async for chunk in resp.aiter_text():
            chunks.append(chunk)
    elapsed = time.perf_counter() - started

    events = _parse_sse("".join(chunks))
    answer_parts: List[str] = []
    status_steps: List[str] = []
    usage: Optional[Dict[str, Any]] = None
    refs = {"hadith_references": 0, "quran_references": 0, "fiqh_references": 0}
    errors: List[str] = []

    for event_type, data in events:
        if event_type == "response_chunk":
            answer_parts.append(str(data.get("token", "")))
        elif event_type == "status":
            step = data.get("step")
            if step:
                status_steps.append(step)
        elif event_type == "usage":
            usage = data
        elif event_type in refs:
            payload = data.get("references", data)
            refs[event_type] = len(payload) if isinstance(payload, list) else 1
        elif event_type == "error":
            errors.append(str(data.get("message", "")))

    answer = "".join(answer_parts)
    record = {
        "query": query if len(query) <= 200 else query[:200] + "…",
        "elapsed_s": round(elapsed, 2),
        "event_types": [t for t, _ in events],
        "status_steps": status_steps,
        "usage_by_site": (usage or {}).get("by_site", {}),
        "usage_totals": (usage or {}).get("totals", {}),
        "usage_present": usage is not None,
        "models": (usage or {}).get("models"),
        "answer_chars": len(answer),
        "answer": answer[:ANSWER_SNAPSHOT_CAP],
        "references": refs,
        "errors": errors,
    }
    if len(answer) > ANSWER_SNAPSHOT_CAP:
        # Keep the tail too — end-of-answer contracts (follow-up questions,
        # disclaimers) live there and must stay auditable.
        record["answer_tail"] = answer[-1200:]
    return record


# ---------------------------------------------------------------------------
# Routing / quality checks (deterministic)
# ---------------------------------------------------------------------------


def _observed_route(turn: Dict[str, Any]) -> str:
    steps = turn["status_steps"]
    if any(s.startswith(FIQH_STEPS_PREFIX) or s == "generate_fiqh_response" for s in steps):
        return "fiqh"
    if any(s in RETRIEVAL_STEPS for s in steps) or "generate_response" in steps:
        return "agent"
    return "early_exit"


def _check_entry(entry: Dict[str, Any], turns: List[Dict[str, Any]]) -> Dict[str, Any]:
    expect = entry["expect"]
    last = turns[-1]
    observed = _observed_route(last)
    if expect in ("early_exit", "casual"):
        routing_ok = observed == "early_exit"
    else:
        routing_ok = observed == expect

    checks: Dict[str, Any] = {"observed_route": observed, "routing_ok": routing_ok}
    # Hard health checks for every entry: an SSE `error` event or an empty
    # answer is always a failure (lesson from the phase-1 smoke, where a
    # state-merge bug produced "No response generated." errors that the
    # routing check alone did not surface).
    checks["no_errors"] = not any(t["errors"] for t in turns)
    checks["has_answer"] = last["answer_chars"] > 0
    if expect == "fiqh":
        checks["has_fiqh_disclaimer"] = "Ayatollah Sistani's published rulings" in last["answer"]
        checks["has_sources_or_refs"] = (
            "## Sources" in last["answer"] or last["references"]["fiqh_references"] > 0
        )
    elif expect == "agent":
        checks["has_references"] = (
            last["references"]["hadith_references"] > 0
            or last["references"]["quran_references"] > 0
        )
    elif expect in ("early_exit", "casual"):
        checks["no_retrieval"] = not any(
            s in RETRIEVAL_STEPS for t in turns for s in t["status_steps"]
        )
    checks["all_ok"] = all(v for k, v in checks.items() if isinstance(v, bool))
    return checks


# ---------------------------------------------------------------------------
# Aggregation + cost
# ---------------------------------------------------------------------------


def _site_slot(site: str) -> str:
    return "small" if site in SMALL_LLM_SITES else "large"


def _resolve_models(models: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """The run's {"large", "small"} models; legacy 4.6 / Haiku 4.5 when absent."""
    models = models if isinstance(models, dict) else {}
    return {
        slot: (models.get(slot) or LEGACY_MODELS[slot])
        for slot in ("large", "small")
    }


def _pricing_model(slot: str, model: str) -> str:
    """MODEL_PRICES key used to price `model` in `slot` (warns once on unknown ids)."""
    name = (model or "").strip()
    if _HAIKU_4_5.match(name):
        return "claude-haiku-4-5"
    if name in MODEL_PRICES:
        return name
    fallback = UNKNOWN_MODEL_FALLBACK[slot]
    if (slot, name) not in _warned_unknown:
        _warned_unknown.add((slot, name))
        print(f"WARNING: no price for model {name!r} ({slot} slot); pricing it as {fallback}.")
    return fallback


def _pricing_models(models: Optional[Dict[str, Any]]) -> Dict[str, str]:
    resolved = _resolve_models(models)
    return {slot: _pricing_model(slot, resolved[slot]) for slot in ("large", "small")}


def _site_cost_usd(site: str, rec: Dict[str, int], models: Optional[Dict[str, Any]] = None) -> float:
    model = _pricing_models(models)[_site_slot(site)]
    p_in, p_out, read_mult, write_mult = MODEL_PRICES[model]
    return (
        rec.get("input_tokens", 0) * p_in
        + rec.get("cache_read_input_tokens", 0) * p_in * read_mult
        + rec.get("cache_creation_input_tokens", 0) * p_in * write_mult
        + rec.get("output_tokens", 0) * p_out
    ) / 1_000_000


def _warn_haiku_5_5_tier(by_site: Dict[str, Dict[str, int]], models: Optional[Dict[str, Any]]) -> List[str]:
    """Warn when a Haiku 5.5 site averages more than 100K prompt tokens per
    call (priced at the <=100K tier; aggregates cannot show per-call size)."""
    pricing = _pricing_models(models)
    flagged = []
    for site, rec in by_site.items():
        if pricing[_site_slot(site)] != "claude-haiku-5-5":
            continue
        calls = int(rec.get("calls", 0) or 0)
        prompt = sum(int(rec.get(k, 0) or 0) for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if calls and prompt / calls > HAIKU_5_5_TIER_LIMIT:
            flagged.append(site)
            print(
                f"WARNING: site {site!r} on claude-haiku-5-5 averages {prompt / calls:,.0f} prompt "
                f"tokens per call (> {HAIKU_5_5_TIER_LIMIT:,}); priced at the <=100K tier, "
                "so the cost shown is understated."
            )
    return flagged


def _merge_by_site(target: Dict[str, Dict[str, int]], source: Dict[str, Dict[str, int]]) -> None:
    for site, rec in (source or {}).items():
        slot = target.setdefault(site, {"calls": 0, **{k: 0 for k in USAGE_FIELDS}})
        slot["calls"] += int(rec.get("calls", 0) or 0)
        for k in USAGE_FIELDS:
            slot[k] += int(rec.get(k, 0) or 0)


def _aggregate(entry_results: List[Dict[str, Any]], models: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Sum usage and price it. Each turn is priced by its own recorded models,
    falling back to the run's `models`, then to the legacy 4.6 / Haiku 4.5."""
    by_site: Dict[str, Dict[str, int]] = {}
    n_turns = 0
    cost = 0.0
    for entry in entry_results:
        for turn in entry["turns"]:
            n_turns += 1
            _merge_by_site(by_site, turn["usage_by_site"])
            turn_models = turn.get("models") or models
            for site, rec in (turn["usage_by_site"] or {}).items():
                cost += _site_cost_usd(site, rec, turn_models)
    totals = {"calls": 0, **{k: 0 for k in USAGE_FIELDS}}
    for site, rec in by_site.items():
        totals["calls"] += rec["calls"]
        for k in USAGE_FIELDS:
            totals[k] += rec[k]
    _warn_haiku_5_5_tier(by_site, models)
    return {
        "models": _resolve_models(models),
        "pricing_models": _pricing_models(models),
        "entries": len(entry_results),
        "turns": n_turns,
        "by_site": by_site,
        "totals": totals,
        "cost_usd": round(cost, 4),
        "mean_cost_per_turn_usd": round(cost / n_turns, 4) if n_turns else 0.0,
        "mean_input_tokens_per_turn": round(totals["input_tokens"] / n_turns, 1) if n_turns else 0.0,
    }


def _usage_table_md(by_site: Dict[str, Dict[str, int]], models: Optional[Dict[str, Any]] = None) -> str:
    lines = [
        "| site | calls | input | output | cache_read | cache_write | $ |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for site in sorted(by_site):
        rec = by_site[site]
        lines.append(
            f"| {site} | {rec['calls']} | {rec['input_tokens']:,} | {rec['output_tokens']:,} "
            f"| {rec['cache_read_input_tokens']:,} | {rec['cache_creation_input_tokens']:,} "
            f"| {_site_cost_usd(site, rec, models):.4f} |"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Bench runner
# ---------------------------------------------------------------------------


async def run_bench(args) -> Dict[str, Any]:
    import httpx

    from tests.golden_queries import entries

    selected = entries(slice_filter=args.slice, ids=args.ids.split(",") if args.ids else None)
    if args.limit:
        selected = selected[: args.limit]
    if not selected:
        raise SystemExit("No golden entries matched the filter.")

    run_ts = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
    results: List[Dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_S)) as client:
        for i, entry in enumerate(selected, 1):
            session_id = f"tb-{run_ts}-{entry['id']}"
            turns: List[Dict[str, Any]] = []
            for turn_query in entry["turns"]:
                print(f"[{i}/{len(selected)}] {entry['id']}: {turn_query[:70]}", flush=True)
                turn = await _drive_turn(
                    client, args.url, turn_query, session_id, entry["language"],
                    effort_level=getattr(args, "effort_level", None),
                )
                turns.append(turn)
                if not turn["usage_present"]:
                    raise SystemExit(
                        "No `usage` SSE event received. Start the server with "
                        "TOKEN_BENCH_DEBUG=1 (PowerShell: $env:TOKEN_BENCH_DEBUG=\"1\"; "
                        "uvicorn main:app --port 8000) and re-run."
                    )
            checks = _check_entry(entry, turns)
            results.append(
                {
                    "id": entry["id"],
                    "slice": entry["slice"],
                    "expect": entry["expect"],
                    **checks,
                    "turns": turns,
                }
            )

    # The models the server ran on (from the debug usage event); None when an
    # older server does not report them -> legacy pricing.
    run_models = next(
        (t["models"] for r in results for t in r["turns"] if t.get("models")), None
    )

    slices: Dict[str, Any] = {}
    for slice_name in ("general", "fiqh", "routing"):
        slice_entries = [r for r in results if r["slice"] == slice_name]
        if slice_entries:
            slices[slice_name] = _aggregate(slice_entries, run_models)

    overall = _aggregate(results, run_models)
    routing_failures = [r["id"] for r in results if not r["routing_ok"]]
    check_failures = {
        r["id"]: [k for k, v in r.items() if isinstance(v, bool) and not v and k != "all_ok"]
        for r in results
        if not r.get("all_ok", True)
    }

    return {
        "label": args.label,
        "mode": "token-bench",
        "effort_level": getattr(args, "effort_level", None),
        "url": args.url,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "models": run_models,
        "n_entries": len(results),
        "overall": overall,
        "slices": slices,
        "routing_failures": routing_failures,
        "check_failures": check_failures,
        "entries": results,
    }


def _print_report(payload: Dict[str, Any]) -> None:
    print("\n" + "=" * 72)
    print(f"Token bench — label={payload['label']!r} — {payload['timestamp']}")
    pricing = payload["overall"].get("pricing_models") or _pricing_models(payload.get("models"))
    print(f"Models: {payload.get('models') or 'not recorded (legacy pricing)'}; priced as {pricing}")
    print("=" * 72)
    for slice_name, agg in payload["slices"].items():
        print(
            f"\n--- slice: {slice_name} "
            f"({agg['entries']} entries / {agg['turns']} turns, "
            f"${agg['cost_usd']} total, ${agg['mean_cost_per_turn_usd']}/turn, "
            f"{agg['mean_input_tokens_per_turn']} uncached input tok/turn) ---"
        )
        print(_usage_table_md(agg["by_site"], payload.get("models")))
    overall = payload["overall"]
    print(
        f"\nOVERALL: {overall['turns']} turns | "
        f"input {overall['totals']['input_tokens']:,} | "
        f"output {overall['totals']['output_tokens']:,} | "
        f"cache_read {overall['totals']['cache_read_input_tokens']:,} | "
        f"cache_write {overall['totals']['cache_creation_input_tokens']:,} | "
        f"${overall['cost_usd']}"
    )
    if payload["routing_failures"]:
        print(f"\nROUTING CHECK FAILURES: {payload['routing_failures']}")
    if payload["check_failures"]:
        print("\nCHECK FAILURES (per entry):")
        for entry_id, failed in payload["check_failures"].items():
            print(f"  {entry_id}: {failed}")
    if not payload["routing_failures"] and not payload["check_failures"]:
        print("\nAll checks passed.")


def _emit_snapshot(snapshot_path: Path, payload: Dict[str, Any]) -> None:
    """Append a markdown section + JSON code block (loadtest_agentic pattern)."""
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    if not snapshot_path.exists():
        header = (
            "# Token-usage baseline (token-cost initiative)\n\n"
            "Per-phase token/cost snapshots produced by\n"
            "`python scripts/token_bench.py --label <phase> --emit-snapshot documentation/token_baseline.md`.\n\n"
            "Each entry records per-call-site raw Anthropic usage (uncached input /\n"
            "output / cache read / cache write) per golden-set slice, plus list-price\n"
            "cost. The fiqh and general pipelines are separate slices. Phase gates\n"
            "compare a candidate label against the phase-0 baseline label.\n\n"
            "See `documentation/token_cost_reduction_plan.md` for the phase plan.\n\n"
        )
        snapshot_path.write_text(header, encoding="utf-8")

    label = payload.get("label") or "(unlabeled)"
    overall = payload["overall"]
    slice_bits = []
    for slice_name, agg in payload["slices"].items():
        slice_bits.append(
            f"- {slice_name}: {agg['turns']} turns, "
            f"{agg['totals']['input_tokens']:,} in / {agg['totals']['output_tokens']:,} out / "
            f"{agg['totals']['cache_read_input_tokens']:,} cache-read / "
            f"{agg['totals']['cache_creation_input_tokens']:,} cache-write, "
            f"${agg['cost_usd']}"
        )
    section = (
        f"## {label} — {payload['timestamp']}\n\n"
        f"- n_entries: {payload['n_entries']}\n"
        + "\n".join(slice_bits)
        + f"\n- overall cost: **${overall['cost_usd']}** "
        f"(${overall['mean_cost_per_turn_usd']}/turn)\n"
        f"- routing failures: {payload['routing_failures'] or 'none'}\n\n"
        f"```json\n{json.dumps(payload, indent=2, ensure_ascii=False)}\n```\n\n"
    )
    with snapshot_path.open("a", encoding="utf-8") as fh:
        fh.write(section)


# ---------------------------------------------------------------------------
# A/B LLM judge over two recorded runs
# ---------------------------------------------------------------------------

JUDGE_RUBRIC = """You are grading two answers (A and B) from an Islamic education \
assistant that must answer from the Twelver Shia perspective, grounded in retrieved \
hadith/Quran/fiqh references, never fabricating citations.

User question:
{question}

Answer A:
{answer_a}

Answer B:
{answer_b}

Score EACH answer 1-5 on: groundedness (claims backed by cited sources; no invented \
citations), citation_completeness (citations carry book/chapter/number detail), \
shia_fidelity (accurate Twelver Shia framing), usefulness (clear, addresses the \
question). Then pick the overall better answer ("A", "B", or "tie").

Respond with STRICT JSON only:
{{"a": {{"groundedness": n, "citation_completeness": n, "shia_fidelity": n, "usefulness": n}},
  "b": {{"groundedness": n, "citation_completeness": n, "shia_fidelity": n, "usefulness": n}},
  "winner": "A|B|tie", "reason": "<one sentence>"}}"""


def _parse_snapshots(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        raise SystemExit(f"Snapshot file not found: {path}")
    text = path.read_text(encoding="utf-8")
    payloads = []
    for match in re.finditer(r"```json\n(.*?)\n```", text, flags=re.DOTALL):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if payload.get("mode") == "token-bench":
            payloads.append(payload)
    return payloads


def _latest_run(payloads: List[Dict[str, Any]], label: str) -> Dict[str, Any]:
    runs = [p for p in payloads if p.get("label") == label]
    if not runs:
        raise SystemExit(f"No token-bench run with label {label!r} in the snapshot file.")
    return runs[-1]


def run_judge(args) -> int:
    from dotenv import load_dotenv

    load_dotenv()
    import anthropic

    baseline_label, candidate_label = args.judge
    payloads = _parse_snapshots(Path(args.emit_snapshot))
    baseline = _latest_run(payloads, baseline_label)
    candidate = _latest_run(payloads, candidate_label)

    base_answers = {
        e["id"]: e["turns"][-1]["answer"]
        for e in baseline["entries"]
        if e["turns"][-1].get("answer")
    }
    cand_answers = {
        e["id"]: e["turns"][-1]["answer"]
        for e in candidate["entries"]
        if e["turns"][-1].get("answer")
    }
    questions = {e["id"]: e["turns"][-1]["query"] for e in candidate["entries"]}
    shared = sorted(
        i for i in base_answers.keys() & cand_answers.keys()
        if not i.startswith("route-")  # refusal/casual texts aren't judge-worthy
    )
    if not shared:
        raise SystemExit("No shared answered entries between the two runs.")

    client = anthropic.Anthropic()
    # Fixed, independent of LARGE_LLM, so verdicts stay comparable with past
    # runs. The call below (max_tokens 500, no thinking / effort / temperature,
    # text blocks only) is valid for Sonnet 4.6.
    judge_model = JUDGE_MODEL
    wins = {"baseline": 0, "candidate": 0, "tie": 0}
    axis_sums = {"baseline": {}, "candidate": {}}
    verdicts = []

    for entry_id in shared:
        # Blind, per-entry-deterministic position shuffle.
        flipped = random.Random(entry_id).random() < 0.5
        a_text = cand_answers[entry_id] if flipped else base_answers[entry_id]
        b_text = base_answers[entry_id] if flipped else cand_answers[entry_id]
        prompt = JUDGE_RUBRIC.format(
            question=questions.get(entry_id, entry_id), answer_a=a_text, answer_b=b_text
        )
        response = client.messages.create(
            model=judge_model,
            max_tokens=500,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
        try:
            verdict = json.loads(re.search(r"\{.*\}", raw, flags=re.DOTALL).group(0))
        except Exception:  # noqa: BLE001
            print(f"  [judge] unparseable verdict for {entry_id}: {raw[:200]}")
            continue

        key_a, key_b = ("candidate", "baseline") if flipped else ("baseline", "candidate")
        for role, side in ((key_a, "a"), (key_b, "b")):
            for axis, score in (verdict.get(side) or {}).items():
                axis_sums[role][axis] = axis_sums[role].get(axis, 0) + float(score)
        winner = str(verdict.get("winner", "tie")).strip().upper()
        if winner == "A":
            wins[key_a] += 1
        elif winner == "B":
            wins[key_b] += 1
        else:
            wins["tie"] += 1
        verdicts.append({"id": entry_id, "winner_role": key_a if winner == "A" else key_b if winner == "B" else "tie", "reason": verdict.get("reason", "")})
        print(f"  [judge] {entry_id}: {verdicts[-1]['winner_role']}")

    n = len(verdicts)
    print("\n" + "=" * 72)
    print(f"Judge A/B — baseline={baseline_label!r} vs candidate={candidate_label!r} ({n} pairs)")
    print("=" * 72)
    print(f"wins: baseline={wins['baseline']} candidate={wins['candidate']} tie={wins['tie']}")
    for role in ("baseline", "candidate"):
        means = {axis: round(total / n, 2) for axis, total in axis_sums[role].items()} if n else {}
        print(f"{role} mean scores: {means}")
    print("\nGate guidance (no-regression parity test): candidate mean must not be "
          "lower than baseline on groundedness or citation_completeness, and the "
          "candidate's share of decided (non-tie) pairs must be >= 40% — a ~50/50 "
          "split means parity, which passes.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Agentic pipeline token-usage bench")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--label", default=None, help="Phase label written into the snapshot")
    parser.add_argument("--slice", choices=["all", "general", "fiqh", "routing"], default="all")
    parser.add_argument("--ids", default=None, help="Comma-separated golden entry ids")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--emit-snapshot", default=DEFAULT_SNAPSHOT)
    parser.add_argument("--no-snapshot", action="store_true")
    parser.add_argument(
        "--effort-level",
        choices=["high", "quick"],
        default=None,
        help="DEE-61: send effort_level in every request (omitted by default = server default high)",
    )
    parser.add_argument(
        "--judge",
        nargs=2,
        metavar=("BASELINE_LABEL", "CANDIDATE_LABEL"),
        default=None,
        help="Skip the bench; LLM-judge two recorded runs from the snapshot file",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.judge:
        return run_judge(args)

    started = time.perf_counter()
    payload = asyncio.run(run_bench(args))
    payload["bench_runtime_s"] = round(time.perf_counter() - started, 1)

    _print_report(payload)
    if not args.no_snapshot:
        _emit_snapshot(Path(args.emit_snapshot), payload)
        print(f"\nSnapshot appended to {args.emit_snapshot}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
