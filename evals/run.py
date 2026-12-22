"""Eval runner: execute the classification pipeline over a labeled dataset and
report per-field accuracy, per-label precision/recall/F1, a confusion summary,
and parse-failure/cost accounting.

Run offline with recorded fixtures (no provider key needed):

    uv run python -m evals.run --fixtures evals/fixtures.jsonl

Or against the real provider (costs money; used by the CI eval job):

    uv run python -m evals.run

The pipeline is the real one (real prompt, real client through TriageResult); a
throwaway in-memory database only exists so per-call cost/latency is recorded.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings, get_settings
from app.models import Base, LlmCall
from app.prompts import PROMPT_VERSION
from app.schemas.triage import INTENTS, PRIORITIES, SENTIMENTS
from app.services.classifier import TriageFailure, classify_ticket
from app.services.llm_client import LlmClient

FIELDS = ("intent", "priority", "sentiment")
LABELS: dict[str, tuple[str, ...]] = {
    "intent": INTENTS,
    "priority": PRIORITIES,
    "sentiment": SENTIMENTS,
}


class EvalConfigError(Exception):
    """A configuration or runtime problem that should exit with code 2."""


@dataclass
class RowResult:
    external_id: str
    gold: dict[str, str]
    pred: dict[str, str] | None
    failure: str | None  # parse_failed | provider_error | circuit_open


@dataclass
class RunOutput:
    results: list[RowResult]
    calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    elapsed_s: float
    provider_errors: int
    parse_failures: int


# --- data loading -------------------------------------------------------------


_TEXT_FIELDS = ("external_id", "channel", "sender", "subject", "body")


def _read_jsonl(path: str, what: str) -> list[tuple[int, dict]]:
    """Every non-blank line as a JSON object. A bad file is a config error (exit 2):
    a traceback would exit 1, which the gate uses to mean a regression."""
    rows = []
    try:
        with open(path, encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise EvalConfigError(
                        f"{what} {path}:{number}: invalid JSON ({exc.msg})"
                    ) from None
                if not isinstance(row, dict):
                    raise EvalConfigError(f"{what} {path}:{number}: not a JSON object")
                rows.append((number, row))
    except OSError as exc:
        raise EvalConfigError(f"cannot read {what} {path}: {exc}") from exc
    return rows


def load_dataset(path: str) -> list[dict]:
    rows = _read_jsonl(path, "dataset")
    if not rows:
        raise EvalConfigError(f"dataset {path} is empty")
    for number, row in rows:
        for key in _TEXT_FIELDS:
            if not isinstance(row.get(key), str):
                raise EvalConfigError(f"dataset {path}:{number}: '{key}' must be a string")
        for field in FIELDS:
            if row.get(field) not in LABELS[field]:
                # An unknown gold label can never be predicted, so it would only lower
                # accuracy without showing up in any per-label row.
                raise EvalConfigError(
                    f"dataset {path}:{number}: '{field}' must be one of "
                    f"{', '.join(LABELS[field])}"
                )
    return [row for _, row in rows]


def dataset_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        digest.update(handle.read())
    return digest.hexdigest()


def load_fixtures(path: str) -> dict[str, str]:
    fixtures = {}
    for number, entry in _read_jsonl(path, "fixtures"):
        if not isinstance(entry.get("external_id"), str) or not isinstance(
            entry.get("content"), str
        ):
            raise EvalConfigError(
                f"fixtures {path}:{number}: needs string 'external_id' and 'content'"
            )
        fixtures[entry["external_id"]] = entry["content"]
    return fixtures


# --- pipeline execution -------------------------------------------------------


def _in_memory_session_factory() -> sessionmaker:
    # StaticPool keeps a single connection so the in-memory DB persists across
    # the per-row sessions used to record llm_calls.
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _fixture_client(settings: Settings, content: str | None) -> LlmClient:
    def handler(request: httpx.Request) -> httpx.Response:
        text = content if content is not None else ""
        approx_prompt = len(request.content) // 4
        body = {
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": approx_prompt, "completion_tokens": 40},
        }
        return httpx.Response(200, json=body)

    return LlmClient(settings, transport=httpx.MockTransport(handler))


def run_pipeline(
    rows: list[dict],
    settings: Settings,
    *,
    fixtures: dict[str, str] | None,
    limit: int | None = None,
    progress: bool = False,
    recorded: list[dict] | None = None,
) -> RunOutput:
    session_factory = _in_memory_session_factory()
    shared_client = None if fixtures is not None else LlmClient(settings)
    selected = rows[:limit] if limit else rows
    results: list[RowResult] = []
    provider_errors = 0
    parse_failures = 0
    started = time.monotonic()

    for index, row in enumerate(selected, start=1):
        if progress:
            print(f"  {index}/{len(selected)}", end="\r", file=sys.stderr)
        gold = {f: row[f] for f in FIELDS}
        if fixtures is not None:
            client = _fixture_client(settings, fixtures.get(row["external_id"]))
        else:
            client = shared_client
        pred: dict[str, str] | None = None
        failure: str | None = None
        with session_factory() as db:
            try:
                outcome = classify_ticket(
                    db,
                    client,
                    ticket_id=None,
                    subject=row["subject"],
                    sender=row["sender"],
                    channel=row["channel"],
                    body=row["body"],
                )
                pred = {
                    "intent": outcome.result.intent,
                    "priority": outcome.result.priority,
                    "sentiment": outcome.result.sentiment,
                }
                if recorded is not None:
                    content = {**pred, "summary": outcome.result.summary}
                    recorded.append(
                        {"external_id": row["external_id"], "content": json.dumps(content)}
                    )
            except TriageFailure as exc:
                failure = exc.reason
                if exc.reason == "parse_failed":
                    parse_failures += 1
                else:
                    provider_errors += 1
            db.commit()
        if fixtures is not None:
            client.close()
        results.append(RowResult(row["external_id"], gold, pred, failure))

    if shared_client is not None:
        shared_client.close()

    calls, input_tokens, output_tokens, cost = _aggregate_calls(session_factory)
    if progress:
        print(" " * 20, end="\r", file=sys.stderr)
    return RunOutput(
        results=results,
        calls=calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost,
        elapsed_s=time.monotonic() - started,
        provider_errors=provider_errors,
        parse_failures=parse_failures,
    )


def _aggregate_calls(session_factory: sessionmaker) -> tuple[int, int, int, float]:
    with session_factory() as db:
        calls = db.query(LlmCall).all()
        input_tokens = sum(c.input_tokens or 0 for c in calls)
        output_tokens = sum(c.output_tokens or 0 for c in calls)
        cost = float(sum(c.cost_usd for c in calls))
        return len(calls), input_tokens, output_tokens, cost


# --- metrics ------------------------------------------------------------------


def field_metrics(pairs: list[tuple[str, str | None]], labels: tuple[str, ...]) -> dict:
    """Accuracy, macro-F1, and per-label precision/recall/F1/support for one
    field. A None prediction (triage failure) counts as wrong everywhere."""
    total = len(pairs)
    correct = sum(1 for gold, pred in pairs if pred is not None and gold == pred)
    accuracy = correct / total if total else 0.0

    per_label: dict[str, dict] = {}
    f1_scores: list[float] = []
    for label in labels:
        tp = sum(1 for gold, pred in pairs if pred == label and gold == label)
        fp = sum(1 for gold, pred in pairs if pred == label and gold != label)
        fn = sum(1 for gold, pred in pairs if gold == label and pred != label)
        support = sum(1 for gold, _ in pairs if gold == label)
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
        per_label[label] = {
            "precision": precision,
            "recall": recall,
            "f1": f1,
            "support": support,
        }
        if support > 0:
            f1_scores.append(f1)
    macro_f1 = sum(f1_scores) / len(f1_scores) if f1_scores else 0.0
    return {"accuracy": accuracy, "macro_f1": macro_f1, "labels": per_label}


def confusion_top(
    pairs: list[tuple[str, str | None]], k: int = 5
) -> list[tuple[tuple[str, str], int]]:
    counter = Counter((gold, pred) for gold, pred in pairs if pred is not None and gold != pred)
    return counter.most_common(k)


def compute_metrics(output: RunOutput) -> dict:
    metrics: dict[str, dict] = {}
    for field in FIELDS:
        pairs = [(r.gold[field], (r.pred[field] if r.pred else None)) for r in output.results]
        metrics[field] = field_metrics(pairs, LABELS[field])
        metrics[field]["confusion"] = confusion_top(pairs)
    return metrics


def parse_failure_rate(output: RunOutput) -> float:
    n = len(output.results)
    return output.parse_failures / n if n else 0.0


# --- reporting ----------------------------------------------------------------


def _color_enabled() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _paint(text: str, code: str) -> str:
    if not _color_enabled():
        return text
    return f"\033[{code}m{text}\033[0m"


def render_report(
    output: RunOutput,
    metrics: dict,
    *,
    dataset_path: str,
    sha: str,
    model: str,
    quiet: bool,
    verbose: bool,
) -> str:
    lines: list[str] = []
    n = len(output.results)
    lines.append("ticket-triage eval")
    lines.append(f"  dataset   {dataset_path}  ({n} rows, sha256 {sha[:8]})")
    lines.append(f"  model     {model}     prompt v{PROMPT_VERSION}")
    lines.append("")

    if not quiet:
        for field in FIELDS:
            data = metrics[field]
            lines.append(
                f"{field:<11} accuracy {data['accuracy']:.2f}  macro-F1 {data['macro_f1']:.2f}"
            )
            lines.append("  label             prec   rec    f1     n")
            for label in LABELS[field]:
                stat = data["labels"][label]
                lines.append(
                    f"  {label:<16} {stat['precision']:.2f}   {stat['recall']:.2f}   "
                    f"{stat['f1']:.2f}   {stat['support']}"
                )
            if data["confusion"]:
                summary = ", ".join(
                    f"{gold} -> {pred} x{count}" for (gold, pred), count in data["confusion"]
                )
                lines.append(f"  confusion (top): {summary}")
            lines.append("")

    if verbose:
        for result in output.results:
            if result.pred is None:
                lines.append(f"  {result.external_id}  FAILED ({result.failure})")
                continue
            for field in FIELDS:
                if result.gold[field] != result.pred[field]:
                    lines.append(
                        f"  {result.external_id}  {field} gold={result.gold[field]} "
                        f"pred={result.pred[field]}"
                    )
        lines.append("")

    lines.append(
        f"parse failures: {output.parse_failures} of {n}   "
        f"provider errors: {output.provider_errors}"
    )
    lines.append(
        f"cost: {output.input_tokens:,} in / {output.output_tokens:,} out tokens   "
        f"${output.cost_usd:.4f}   elapsed {output.elapsed_s:.1f}s"
    )
    return "\n".join(lines)


# --- baseline gate ------------------------------------------------------------


def load_baseline(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            baseline = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise EvalConfigError(f"cannot read baseline {path}: {exc}") from exc
    try:
        values = [baseline["metrics"][f][m] for f in FIELDS for m in ("accuracy", "macro_f1")]
        values.append(baseline.get("parse_failure_rate", 0.0))
    except (KeyError, TypeError, AttributeError):
        values = [None]
    if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in values):
        raise EvalConfigError(f"baseline {path} is malformed; rerun with --update-baseline")
    return baseline


def build_baseline(metrics: dict, output: RunOutput, *, sha: str, model: str) -> dict:
    from datetime import UTC, datetime

    return {
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": model,
        "prompt_version": PROMPT_VERSION,
        "dataset_sha256": sha,
        "n": len(output.results),
        "metrics": {
            field: {
                "accuracy": round(metrics[field]["accuracy"], 4),
                "macro_f1": round(metrics[field]["macro_f1"], 4),
            }
            for field in FIELDS
        },
        "parse_failure_rate": round(parse_failure_rate(output), 4),
    }


def write_baseline(path: str, baseline: dict) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(baseline, handle, indent=2, sort_keys=True)
        handle.write("\n")


def compare_baseline(
    metrics: dict, baseline: dict, threshold: float, pf_rate: float
) -> tuple[bool, str, float]:
    """Return (regressed, largest_drop_label, largest_drop_delta).

    delta is current - baseline, so a value below -threshold is a regression;
    for the parse-failure rate an *increase* is the regression.
    """
    deltas: list[tuple[str, float]] = []
    for field in FIELDS:
        for metric in ("accuracy", "macro_f1"):
            current = metrics[field][metric]
            base = baseline["metrics"][field][metric]
            deltas.append((f"{field} {metric}", current - base))
    base_pf = baseline.get("parse_failure_rate", 0.0)
    deltas.append(("parse_failure_rate", base_pf - pf_rate))

    regressed = any(delta < -threshold for _, delta in deltas)
    label, delta = min(deltas, key=lambda item: item[1])
    return regressed, label, delta


# --- CLI ----------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="evals.run", description="Run the classification eval.")
    parser.add_argument("--dataset", default="evals/dataset.jsonl")
    parser.add_argument("--baseline", default="evals/baseline.json")
    parser.add_argument("--fixtures", default=os.environ.get("EVAL_FIXTURES_PATH"))
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--update-baseline", action="store_true")
    parser.add_argument(
        "--record",
        metavar="PATH",
        help="write each validated provider answer as a fixtures file (real-provider runs only)",
    )
    parser.add_argument("--no-fail-on-regression", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("-q", "--quiet", action="store_true")
    return parser


def _require_provider(settings: Settings, fixtures: dict | None) -> None:
    if fixtures is None and not (settings.llm_api_key and settings.llm_base_url):
        raise EvalConfigError(
            "set LLM_API_KEY and LLM_BASE_URL in .env or the environment, "
            "or pass --fixtures for an offline run"
        )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = get_settings()
    threshold = settings.eval_regression_threshold
    try:
        rows = load_dataset(args.dataset)
        sha = dataset_sha256(args.dataset)
        fixtures = load_fixtures(args.fixtures) if args.fixtures else None
        _require_provider(settings, fixtures)
        if args.record and fixtures is not None:
            raise EvalConfigError("--record needs a real provider run; drop --fixtures")
        if args.update_baseline and args.limit:
            # The baseline keeps the full dataset's hash, so later full runs would be
            # gated against metrics from a handful of rows.
            raise EvalConfigError("--update-baseline needs the full dataset; drop --limit")
        try:
            baseline = load_baseline(args.baseline)
        except EvalConfigError:
            if not args.update_baseline:
                raise
            baseline = None  # being replaced anyway
        # A changed dataset invalidates the comparison: fail fast before spending
        # on provider calls, unless we are explicitly rewriting the baseline.
        if baseline is not None and not args.update_baseline:
            if baseline.get("dataset_sha256") != sha:
                raise EvalConfigError(
                    f"dataset sha256 {sha[:12]} does not match baseline "
                    f"{str(baseline.get('dataset_sha256'))[:12]}; rerun with --update-baseline"
                )
    except EvalConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    recorded: list[dict] | None = [] if args.record else None
    output = run_pipeline(
        rows,
        settings,
        fixtures=fixtures,
        limit=args.limit,
        progress=sys.stderr.isatty(),
        recorded=recorded,
    )
    metrics = compute_metrics(output)
    model = settings.llm_model or "(none)"
    report = render_report(
        output,
        metrics,
        dataset_path=args.dataset,
        sha=sha,
        model=model,
        quiet=args.quiet,
        verbose=args.verbose,
    )
    print(report)

    if output.provider_errors and (args.update_baseline or args.record):
        # Rows lost to an outage score as wrong (or go unrecorded), so writing them
        # would lower the bar every later run is gated against.
        print(
            f"error: {output.provider_errors} rows hit a provider error; "
            "nothing written, rerun when the provider is healthy",
            file=sys.stderr,
        )
        return 2
    if args.record and recorded is not None:
        with open(args.record, "w", encoding="utf-8") as handle:
            handle.writelines(json.dumps(entry) + "\n" for entry in recorded)
    if args.update_baseline:
        new_baseline = build_baseline(metrics, output, sha=sha, model=model)
        _print_baseline_change(baseline, new_baseline)
        write_baseline(args.baseline, new_baseline)
        print(f"wrote baseline {args.baseline}")
        return 0

    if baseline is None:
        print(_paint("warning: no baseline found; gate skipped", "33"))
        return 0
    if args.limit:
        print(_paint(f"warning: partial run (--limit {args.limit}); gate skipped", "33"))
        return 0

    pf_rate = parse_failure_rate(output)
    regressed, drop_label, drop_delta = compare_baseline(metrics, baseline, threshold, pf_rate)
    verdict = "FAIL" if regressed else "PASS"
    painted = _paint(verdict, "31" if regressed else "32")
    print(
        f"verdict: {painted}  (threshold {threshold:.2f}; "
        f"largest drop: {drop_label} {drop_delta:+.2f})"
    )
    if regressed and not args.no_fail_on_regression:
        return 1
    return 0


def _print_baseline_change(old: dict | None, new: dict) -> None:
    if old is None:
        print("baseline: creating new baseline")
        return
    for field in FIELDS:
        for metric in ("accuracy", "macro_f1"):
            was = old.get("metrics", {}).get(field, {}).get(metric)
            now = new["metrics"][field][metric]
            print(f"  {field} {metric}: {was} -> {now}")


if __name__ == "__main__":
    sys.exit(main())
