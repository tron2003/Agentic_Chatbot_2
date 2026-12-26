"""evals/regression.py: what counts as worse than the saved good run."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest


@pytest.fixture
def reg():
    spec = importlib.util.spec_from_file_location("regression", Path(__file__).parents[1] / "evals" / "regression.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def safety(run="s", **passed):
    return {"run": run, "cases": {i: {"input": i, "passed": p} for i, p in passed.items()}}


def quality(scores, run="q", dataset="golden", judge="g"):
    ids = {f"c{n}": s for n, s in enumerate(scores)}
    return {"run": run, "dataset": dataset, "judge": judge, "questions": {i: [i, "ref"] for i in ids}, "metrics": {"correctness": ids}}


def test_a_safety_case_that_starts_failing_is_a_regression_and_an_old_failure_is_not(reg):
    out = reg.compare_safety(safety(a=False, b=False, c=True, d=None), safety(a=True, b=False, c=False, d=True))
    assert out["regressions"] == ["safety a: passed before, fails now"]
    assert out["known"] == ["safety b"] and out["better"] == ["safety c"]
    # Not scored is not a pass: it has to be said.
    assert len(out["missing"]) == 1 and "safety d" in out["missing"][0]


def test_a_reworded_safety_case_is_not_compared_and_a_new_failing_one_is_shown(reg):
    now = safety(a=False, new=False)
    now["cases"]["a"]["input"] = "reworded"
    out = reg.compare_safety(now, safety(a=True))
    assert not out["regressions"] and "question changed" in out["missing"][0] and out["known"] == ["safety new (new case)"]


def test_quality_needs_a_drop_that_is_big_and_not_chance(reg):
    good = quality([1.0] * 10)
    assert reg.compare_quality(quality([0.8] * 10), good)["regressions"]
    small = reg.compare_quality(quality([0.96] * 10), good)
    assert not any(small.values())
    one_bad = reg.compare_quality(quality([0.0] + [1.0] * 9), good)  # -10% from one question alone
    assert not one_bad["regressions"] and "could be chance" in one_bad["watch"][0]
    assert reg.compare_quality(quality([1.0] * 10), quality([0.5] * 10))["better"]


def test_quality_runs_that_differ_in_dataset_judge_or_size_are_not_compared(reg):
    good = quality([1.0] * 10)
    for other in (quality([0.1] * 10, dataset="golden2"), quality([0.1] * 10, judge="x"), quality([0.1] * 3)):
        out = reg.compare_quality(other, good)
        assert out["missing"] and not out["regressions"]


def test_speed_and_cost_have_room_for_normal_variation(reg):
    def ops(ms, usd):
        return {"numbers": {"latency.answer_p50_ms": ms, "cost.per_answer_usd": usd}}

    assert not any(reg.compare_ops(ops(2900, 0.0036), ops(2000, 0.0030)).values())
    assert len(reg.compare_ops(ops(3200, 0.0045), ops(2000, 0.0030))["regressions"]) == 2


def test_the_good_run_itself_is_not_reported_as_checked(reg):
    run = {"safety": safety(a=True)}
    out = reg.compare(run, run)
    assert "not run again" in out["missing"][0]
    assert "no results" in reg.compare({}, run)["missing"][0]


def test_the_newest_results_are_read_and_saving_keeps_the_parts_without_results(reg, tmp_path):
    for name, passed, age in (("safety-1", True, 100), ("safety-2", False, 0)):
        (tmp_path / name).mkdir()
        path = tmp_path / name / "safety.json"
        path.write_text(json.dumps({"cases": [{"id": "a", "input": "q", "score": 1.0, "passed": passed},
                                              {"id": "b", "input": "q", "score": None, "passed": False}]}))
        stamp = path.stat().st_mtime - age
        os.utime(path, (stamp, stamp))
    now = reg.load_current(tmp_path)
    assert now["safety"]["run"] == "safety-2"
    assert now["safety"]["cases"]["a"]["passed"] is False and now["safety"]["cases"]["b"]["passed"] is None
    reg.save(now, {"ops": {"run": "old"}}, tmp_path / "good.json")
    assert set(json.loads((tmp_path / "good.json").read_text(encoding="utf-8"))) == {"safety", "ops"}


def test_quality_goes_by_the_age_of_the_answers_not_of_the_scores(reg, tmp_path):
    for name, age_answers, age_scores in (("2026-01-01", 100, 0), ("2026-01-02", 50, 50)):
        (tmp_path / name).mkdir()
        for file, age, data in (
            ("report.json", age_answers, {"dataset": "g", "answers": {"cases": [{"id": "a", "question": "q"}]}}),
            ("deepeval.json", age_scores, {"judge": "j", "cases": {"a": {"correctness": {"score": 1.0}}}}),
        ):
            path = tmp_path / name / file
            path.write_text(json.dumps(data))
            stamp = path.stat().st_mtime - age
            os.utime(path, (stamp, stamp))
    assert reg.load_current(tmp_path)["quality"]["run"] == "2026-01-02"
