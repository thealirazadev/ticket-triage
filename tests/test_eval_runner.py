"""Eval runner: metric math, confusion, baseline gate, and CLI exit codes."""

import json

import pytest

from app.config import get_settings
from evals import run

# --- pure metric math ---------------------------------------------------------


def test_field_metrics_perfect():
    pairs = [("billing", "billing"), ("bug", "bug"), ("refund", "refund")]
    result = run.field_metrics(pairs, ("billing", "bug", "refund", "other"))
    assert result["accuracy"] == 1.0
    assert result["macro_f1"] == 1.0
    assert result["labels"]["billing"]["precision"] == 1.0


def test_field_metrics_hand_computed():
    # gold vs pred: one billing mislabeled as refund.
    pairs = [
        ("billing", "billing"),
        ("billing", "refund"),
        ("refund", "refund"),
        ("bug", "bug"),
    ]
    result = run.field_metrics(pairs, ("billing", "bug", "refund"))
    assert result["accuracy"] == 0.75  # 3 of 4 correct
    billing = result["labels"]["billing"]
    assert billing["precision"] == 1.0  # 1 tp, 0 fp
    assert billing["recall"] == 0.5  # 1 tp, 1 fn
    assert billing["f1"] == pytest.approx(2 / 3)
    refund = result["labels"]["refund"]
    assert refund["precision"] == 0.5  # 1 tp, 1 fp
    assert refund["recall"] == 1.0


def test_field_metrics_failure_counts_as_wrong():
    pairs = [("billing", None), ("bug", "bug")]
    result = run.field_metrics(pairs, ("billing", "bug"))
    assert result["accuracy"] == 0.5
    assert result["labels"]["billing"]["recall"] == 0.0


def test_confusion_top_orders_by_frequency():
    pairs = [
        ("refund", "billing"),
        ("refund", "billing"),
        ("how_to", "other"),
        ("bug", "bug"),
    ]
    top = run.confusion_top(pairs)
    assert top[0] == (("refund", "billing"), 2)
    assert (("how_to", "other"), 1) in top


# --- baseline comparison ------------------------------------------------------


def _metrics(intent_acc, intent_f1):
    return {
        "intent": {"accuracy": intent_acc, "macro_f1": intent_f1},
        "priority": {"accuracy": 0.9, "macro_f1": 0.9},
        "sentiment": {"accuracy": 0.9, "macro_f1": 0.9},
    }


def _baseline():
    return {
        "metrics": {
            "intent": {"accuracy": 0.9, "macro_f1": 0.9},
            "priority": {"accuracy": 0.9, "macro_f1": 0.9},
            "sentiment": {"accuracy": 0.9, "macro_f1": 0.9},
        },
        "parse_failure_rate": 0.0,
    }


def test_compare_baseline_within_threshold_passes():
    regressed, _, _ = run.compare_baseline(_metrics(0.89, 0.89), _baseline(), 0.02, 0.0)
    assert regressed is False


def test_compare_baseline_regression_fails():
    regressed, label, delta = run.compare_baseline(_metrics(0.80, 0.80), _baseline(), 0.02, 0.0)
    assert regressed is True
    assert "intent" in label
    assert delta < -0.02


def test_compare_baseline_parse_failure_increase_fails():
    regressed, label, _ = run.compare_baseline(_metrics(0.9, 0.9), _baseline(), 0.02, 0.2)
    assert regressed is True
    assert label == "parse_failure_rate"


# --- CLI exit codes (offline via fixtures) ------------------------------------


@pytest.fixture
def eval_env(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "example-model-id")
    monkeypatch.setenv("EVAL_REGRESSION_THRESHOLD", "0.02")
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_main_passes_against_committed_baseline(eval_env, capsys):
    code = run.main(["--fixtures", "evals/fixtures.jsonl"])
    out = capsys.readouterr().out
    assert code == 0
    assert "verdict: PASS" in out


def test_main_missing_key_without_fixtures_exits_2(eval_env, capsys):
    code = run.main([])
    err = capsys.readouterr().err
    assert code == 2
    assert err.startswith("error:")


def test_main_limit_skips_gate(eval_env, capsys):
    code = run.main(["--fixtures", "evals/fixtures.jsonl", "--limit", "5"])
    out = capsys.readouterr().out
    assert code == 0
    assert "gate skipped" in out


def test_main_regression_exits_1(eval_env, tmp_path, capsys):
    bad = tmp_path / "bad_fixtures.jsonl"
    with open("evals/fixtures.jsonl") as src, open(bad, "w") as dst:
        for line in src:
            obj = json.loads(line)
            content = json.loads(obj["content"])
            content["intent"] = "other"  # wreck intent accuracy
            obj["content"] = json.dumps(content)
            dst.write(json.dumps(obj) + "\n")
    code = run.main(["--fixtures", str(bad)])
    out = capsys.readouterr().out
    assert code == 1
    assert "verdict: FAIL" in out


def test_main_dataset_hash_mismatch_exits_2(eval_env, tmp_path, capsys):
    modified = tmp_path / "dataset.jsonl"
    with open("evals/dataset.jsonl") as src:
        lines = src.readlines()
    obj = json.loads(lines[0])
    obj["subject"] = "a different subject that changes the hash"
    lines[0] = json.dumps(obj) + "\n"
    modified.write_text("".join(lines))
    code = run.main(["--fixtures", "evals/fixtures.jsonl", "--dataset", str(modified)])
    err = capsys.readouterr().err
    assert code == 2
    assert "does not match baseline" in err


def test_main_update_baseline_writes_file(eval_env, tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    code = run.main(
        ["--fixtures", "evals/fixtures.jsonl", "--baseline", str(baseline), "--update-baseline"]
    )
    assert code == 0
    written = json.loads(baseline.read_text())
    assert written["prompt_version"] == "2"
    assert set(written["metrics"]) == {"intent", "priority", "sentiment"}
    assert "dataset_sha256" in written


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ("{not json", "invalid JSON"),
        ("[1]", "not a JSON object"),
        ('{"external_id": "x"}', "'channel' must be a string"),
    ],
)
def test_main_bad_dataset_exits_2(eval_env, tmp_path, capsys, line, error):
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(line + "\n")
    code = run.main(["--fixtures", "evals/fixtures.jsonl", "--dataset", str(dataset)])
    assert code == 2
    assert f"dataset.jsonl:1: {error}" in capsys.readouterr().err


def test_dataset_gold_labels_must_be_known(tmp_path):
    row = json.loads(open("evals/dataset.jsonl").readline())
    row["intent"] = "refunds"
    path = tmp_path / "dataset.jsonl"
    path.write_text(json.dumps(row) + "\n")
    with pytest.raises(run.EvalConfigError, match="'intent' must be one of"):
        run.load_dataset(str(path))


def test_bad_fixtures_exit_2(eval_env, tmp_path, capsys):
    fixtures = tmp_path / "fixtures.jsonl"
    fixtures.write_text('{"external_id": "eval-0001"}\n')
    assert run.main(["--fixtures", str(fixtures)]) == 2
    assert "needs string 'external_id' and 'content'" in capsys.readouterr().err


@pytest.mark.parametrize("body", ["[]", '{"metrics": {}}', '{"metrics": {"intent": "x"}}'])
def test_malformed_baseline_exits_2(eval_env, tmp_path, capsys, body):
    baseline = tmp_path / "baseline.json"
    baseline.write_text(body)
    assert run.main(["--fixtures", "evals/fixtures.jsonl", "--baseline", str(baseline)]) == 2
    assert "is malformed" in capsys.readouterr().err
    assert (
        run.main(
            ["--fixtures", "evals/fixtures.jsonl", "--baseline", str(baseline)]
            + ["--update-baseline"]
        )
        == 0
    )
    assert json.loads(baseline.read_text())["metrics"]["intent"]["accuracy"] > 0


def test_update_baseline_refuses_a_partial_run(eval_env, tmp_path, capsys):
    baseline = tmp_path / "baseline.json"
    code = run.main(
        ["--fixtures", "evals/fixtures.jsonl", "--baseline", str(baseline)]
        + ["--update-baseline", "--limit", "5"]
    )
    assert code == 2
    assert "drop --limit" in capsys.readouterr().err
    assert not baseline.exists()


def test_update_baseline_refuses_a_run_with_provider_errors(
    eval_env, tmp_path, capsys, monkeypatch
):
    real = run.classify_ticket
    seen: list[str] = []

    def flaky(*args, **kwargs):
        seen.append(kwargs["subject"])
        if len(seen) == 1:
            raise run.TriageFailure("provider_error")
        return real(*args, **kwargs)

    monkeypatch.setattr(run, "classify_ticket", flaky)
    baseline = tmp_path / "baseline.json"
    code = run.main(
        ["--fixtures", "evals/fixtures.jsonl", "--baseline", str(baseline), "--update-baseline"]
    )
    assert code == 2
    assert "1 rows hit a provider error" in capsys.readouterr().err
    assert not baseline.exists()


def test_record_writes_replayable_fixtures(eval_env, tmp_path, monkeypatch):
    fixtures = run.load_fixtures("evals/fixtures.jsonl")
    rows = run.load_dataset("evals/dataset.jsonl")[:3]
    recorded: list[dict] = []

    first = run.run_pipeline(rows, get_settings(), fixtures=fixtures, recorded=recorded)
    replay = run.run_pipeline(
        rows, get_settings(), fixtures={e["external_id"]: e["content"] for e in recorded}
    )

    assert [e["external_id"] for e in recorded] == [r["external_id"] for r in rows]
    assert set(json.loads(recorded[0]["content"])) == {"intent", "priority", "sentiment", "summary"}
    assert [r.pred for r in replay.results] == [r.pred for r in first.results]


def test_record_refuses_a_fixture_run(eval_env, tmp_path, capsys):
    code = run.main(["--fixtures", "evals/fixtures.jsonl", "--record", str(tmp_path / "f.jsonl")])
    assert code == 2
    assert "--record needs a real provider run" in capsys.readouterr().err
