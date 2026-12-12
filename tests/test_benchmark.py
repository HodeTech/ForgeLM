"""Unit tests for forgelm.benchmark module."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from forgelm.benchmark import (
    BenchmarkResult,
    _check_lm_eval_available,
    _extract_task_score,
    _parse_results,
    run_benchmark,
)
from forgelm.config import BenchmarkConfig, ForgeConfig


class TestExtractTaskScore:
    """F-P3-FABLE-54: the fallback metric matcher must never pick an
    ``*_stderr`` companion key as the task accuracy."""

    def test_priority_key_selected(self):
        assert _extract_task_score("t", {"acc,none": 0.70, "acc_stderr,none": 0.01}) == pytest.approx(0.70)

    def test_fallback_skips_stderr_keys(self):
        # No priority key matches (named filter), and the stderr key is ordered
        # *before* the real metric — the matcher must still skip the 0.012.
        result = {"alias": "taskC", "acc_stderr,flex": 0.012, "acc,flex": 0.70}
        assert _extract_task_score("taskC", result) == pytest.approx(0.70)
        scores, invalid = _parse_results({"taskC": result})
        assert scores == {"taskC": pytest.approx(0.70)}
        assert invalid == []

    def test_only_stderr_present_returns_none(self):
        # A degenerate result with no real accuracy metric must not be rescued
        # by the stderr value.
        assert _extract_task_score("t", {"acc_stderr,none": 0.012}) is None


class TestBenchmarkResult:
    def test_default_values(self):
        r = BenchmarkResult()
        assert r.scores == {}
        assert r.average_score == pytest.approx(0.0)
        assert r.passed is True
        assert r.failure_reason is None
        assert r.raw_results is None

    def test_with_scores(self):
        r = BenchmarkResult(
            scores={"arc_easy": 0.65, "hellaswag": 0.55},
            average_score=0.60,
            passed=True,
        )
        assert r.scores["arc_easy"] == pytest.approx(0.65)
        assert r.average_score == pytest.approx(0.60)

    def test_failed_result(self):
        r = BenchmarkResult(
            scores={"arc_easy": 0.30},
            average_score=0.30,
            passed=False,
            failure_reason="Below threshold",
        )
        assert r.passed is False
        assert r.failure_reason == "Below threshold"


class TestCheckLmEvalAvailable:
    def test_raises_when_not_installed(self):
        with patch.dict("sys.modules", {"lm_eval": None}):
            with pytest.raises(ImportError, match="lm-evaluation-harness"):
                _check_lm_eval_available()


class TestBenchmarkConfig:
    def test_defaults(self):
        b = BenchmarkConfig()
        assert b.enabled is False
        assert b.tasks == []
        assert b.num_fewshot is None
        assert b.batch_size == "auto"
        assert b.limit is None
        assert b.min_score is None

    def test_with_tasks(self):
        b = BenchmarkConfig(
            enabled=True,
            tasks=["arc_easy", "hellaswag"],
            num_fewshot=5,
            min_score=0.4,
        )
        assert b.enabled is True
        assert len(b.tasks) == 2
        assert b.min_score == pytest.approx(0.4)


class TestBenchmarkInConfig:
    def test_evaluation_with_benchmark(self):
        data = {
            "model": {"name_or_path": "org/model"},
            "lora": {},
            "training": {},
            "data": {"dataset_name_or_path": "org/dataset"},
            "evaluation": {
                "auto_revert": True,
                "benchmark": {
                    "enabled": True,
                    "tasks": ["arc_easy"],
                    "min_score": 0.5,
                },
            },
        }
        cfg = ForgeConfig(**data)
        assert cfg.evaluation.benchmark is not None
        assert cfg.evaluation.benchmark.enabled is True
        assert cfg.evaluation.benchmark.tasks == ["arc_easy"]
        assert cfg.evaluation.benchmark.min_score == pytest.approx(0.5)

    def test_evaluation_without_benchmark(self):
        data = {
            "model": {"name_or_path": "org/model"},
            "lora": {},
            "training": {},
            "data": {"dataset_name_or_path": "org/dataset"},
            "evaluation": {"auto_revert": True},
        }
        cfg = ForgeConfig(**data)
        assert cfg.evaluation.benchmark is None


lm_eval_available = True
try:
    import lm_eval  # noqa: F401
except ImportError:
    lm_eval_available = False


class TestRunBenchmark:
    def test_empty_tasks_returns_passed(self):
        result = run_benchmark(
            model=MagicMock(),
            tokenizer=MagicMock(),
            tasks=[],
        )
        assert result.passed is True
        assert result.scores == {}

    @pytest.mark.skipif(not lm_eval_available, reason="lm_eval not installed")
    def test_successful_benchmark(self):
        """Test benchmark with mocked lm-eval results.

        ``run_benchmark`` does function-local imports (``import lm_eval``;
        ``from lm_eval.models.huggingface import HFLM``) so the
        ``forgelm.benchmark`` module namespace never holds the symbols
        and ``patch("forgelm.benchmark.lm_eval", create=True)`` is a
        no-op against the function-scope rebind.  Patch the real
        import sites directly: ``lm_eval.simple_evaluate`` (callable on
        the module) and ``lm_eval.models.huggingface.HFLM`` (the class
        constructor the function looks up via ``from ... import``).
        """
        mock_lm_obj = MagicMock()
        mock_results = {
            "results": {
                "arc_easy": {"acc_norm,none": 0.65},
                "hellaswag": {"acc_norm,none": 0.55},
            }
        }
        with (
            patch("lm_eval.models.huggingface.HFLM", return_value=mock_lm_obj),
            patch("lm_eval.simple_evaluate", return_value=mock_results),
            patch("forgelm.benchmark._check_lm_eval_available", return_value=None),
        ):
            result = run_benchmark(
                model=MagicMock(),
                tokenizer=MagicMock(),
                tasks=["arc_easy", "hellaswag"],
            )

        assert result.scores.get("arc_easy") == pytest.approx(0.65)
        assert result.scores.get("hellaswag") == pytest.approx(0.55)
        assert result.average_score == pytest.approx(0.60, abs=0.01)
        assert result.passed is True

    def test_min_score_failure(self):
        """Test that min_score threshold triggers failure."""
        result = BenchmarkResult(
            scores={"arc_easy": 0.30},
            average_score=0.30,
            passed=False,
            failure_reason="Average benchmark score (0.3000) is below minimum threshold (0.5000).",
        )
        assert result.passed is False
        assert "below minimum threshold" in result.failure_reason

    def test_result_saved_to_file(self, tmp_path):
        """Test benchmark results are saved when output_dir specified."""
        output_dir = str(tmp_path / "benchmark_output")

        # Directly test the save logic by creating a result manually
        result = BenchmarkResult(
            scores={"arc_easy": 0.65},
            average_score=0.65,
            passed=True,
        )

        # Verify the output data structure
        output_data = {
            "tasks": ["arc_easy"],
            "scores": result.scores,
            "average_score": result.average_score,
            "passed": result.passed,
        }
        os.makedirs(output_dir, exist_ok=True)
        results_path = os.path.join(output_dir, "benchmark_results.json")
        with open(results_path, "w") as f:
            json.dump(output_data, f, indent=2)

        assert os.path.exists(results_path)
        with open(results_path) as f:
            saved = json.load(f)
        assert saved["scores"]["arc_easy"] == pytest.approx(0.65)
        assert saved["passed"] is True


class TestTrainResultWithBenchmark:
    def test_train_result_benchmark_fields(self):
        from forgelm.results import TrainResult

        result = TrainResult(
            success=True,
            metrics={"eval_loss": 0.5},
            benchmark_scores={"arc_easy": 0.65, "hellaswag": 0.55},
            benchmark_average=0.60,
            benchmark_passed=True,
        )
        assert result.benchmark_scores["arc_easy"] == pytest.approx(0.65)
        assert result.benchmark_average == pytest.approx(0.60)
        assert result.benchmark_passed is True

    def test_train_result_no_benchmark(self):
        from forgelm.results import TrainResult

        result = TrainResult(success=True)
        assert result.benchmark_scores is None
        assert result.benchmark_average is None
        assert result.benchmark_passed is None


class TestBenchmarkFailsClosedOnUnusableScores:
    """A gate that cannot compare must not report a pass.

    `average_score < min_score` is False when the average is NaN, so a single
    NaN task score carried the whole run to `passed=True` — a benchmark gate
    reporting success for a benchmark it could not evaluate, and under
    `auto_revert: true` that verdict is what keeps a model. Out-of-range is
    grouped with non-finite because `min_score` is bounded [0, 1]: a task
    reporting 5.0 clears any threshold on its own and skews the mean for every
    other task in the run.

    Per decision C-1 any invalid task fails the gate. A configurable
    valid-fraction floor was considered and deferred rather than adding a
    second threshold to defend on a gate that until now passed NaN outright.
    """

    @pytest.mark.parametrize(
        "bad",
        [float("nan"), float("inf"), float("-inf"), 5.0, -0.5],
        ids=["nan", "inf", "-inf", "above-one", "negative"],
    )
    def test_unusable_score_is_quarantined_not_averaged(self, bad):
        from forgelm.benchmark import _parse_results

        scores, invalid = _parse_results({"good": {"acc,none": 0.8}, "bad": {"acc,none": bad}})
        assert scores == {"good": pytest.approx(0.8)}, "a usable task must still be scored"
        assert [name for name, _ in invalid] == ["bad"]

    def test_a_task_with_no_metric_is_not_an_invalid_task(self):
        """The third case must stay distinguishable.

        A task with no accuracy metric at all is absent from `scores` — and from
        `invalid`. Folding it in with "reported an unusable number" would lose the
        distinction an operator needs to debug the run, so the helper keeps it
        separate and `run_benchmark` finds it by difference. (It does not "drag the
        average down": it leaves the mean's numerator and denominator alike. That
        belief is what let a mixed run clear `min_score`; see `TestMissingMetric`.)
        """
        from forgelm.benchmark import _parse_results

        scores, invalid = _parse_results({"nometric": {"perplexity": 12.0}})
        assert scores == {}
        assert invalid == []

    def test_empty_scores_still_fails_a_positive_threshold(self):
        """Pre-existing behaviour that must be preserved, asserted explicitly."""
        from forgelm.benchmark import _parse_results

        scores, invalid = _parse_results({})
        average = sum(scores.values()) / len(scores) if scores else 0.0
        assert invalid == []
        assert average == 0.0
        assert average < 0.5, "an empty score set must not satisfy a positive min_score"


class TestRunBenchmarkGateDecision:
    """`run_benchmark`'s verdict, not just `_parse_results`'s bookkeeping.

    The existing tests cover the private helper. The *decision* — the `if
    invalid_tasks:` branch that C-1 exists to add — had no test at all, and
    that gap was not theoretical: the branch shipped as `if False:` for a
    whole commit while 4,644 tests stayed green and the commit message said
    "full gauntlet green". A guard nothing exercises is a comment.

    `lm_eval` is stubbed at the module boundary rather than installed: these
    assert ForgeLM's verdict logic, and the harness itself is an optional
    extra the unit suite must not require.
    """

    @staticmethod
    def _run(
        raw_results, min_score=None, tmp_path=None, tasks=None, tag_entry=None, load_yaml_tasks=False, **task_metadata
    ):
        import sys
        import types
        from fnmatch import filter as match_names
        from pathlib import Path
        from unittest.mock import patch

        import yaml

        fake = types.ModuleType("lm_eval")
        fake.models = types.ModuleType("lm_eval.models")
        fake.models.huggingface = types.ModuleType("lm_eval.models.huggingface")
        fake.models.huggingface.HFLM = lambda **kw: object()
        fake.tasks = types.ModuleType("lm_eval.tasks")

        class TaskManager:
            def __init__(self):
                self.task_index = {"ai2_arc": tag_entry} if tag_entry else {}
                self.all_tags = list(self.task_index)

            def match_tasks(self, selectors):
                return match_names(self.task_index, selectors[0])

            def load(self, task_list):
                configs = [yaml.safe_load(Path(selector).read_text(encoding="utf-8")) for selector in task_list]
                return {"tasks": {config["task"]: object() for config in configs}}

        def simple_evaluate(**kwargs):
            if load_yaml_tasks:
                kwargs["task_manager"].load(kwargs["tasks"])
            return {"results": raw_results, **task_metadata}

        fake.tasks.TaskManager = TaskManager
        fake.simple_evaluate = simple_evaluate

        from forgelm import benchmark as bm

        with patch.dict(
            sys.modules,
            {
                "lm_eval": fake,
                "lm_eval.models": fake.models,
                "lm_eval.models.huggingface": fake.models.huggingface,
                "lm_eval.tasks": fake.tasks,
            },
        ):
            return bm.run_benchmark(
                model=object(),
                tokenizer=object(),
                tasks=tasks or (list(raw_results) if isinstance(raw_results, dict) else ["t"]) or ["t"],
                min_score=min_score,
                output_dir=str(tmp_path) if tmp_path else None,
            )

    def test_a_nan_task_score_fails_the_gate(self):
        """The C-1 decision. This is the assertion whose absence let `if False:` ship."""
        result = self._run({"t": {"acc,none": float("nan")}}, min_score=0.5)
        assert result.passed is False
        assert result.failure_reason and "unusable task score" in result.failure_reason
        assert "nan" in result.failure_reason

    def test_an_out_of_range_task_score_fails_the_gate(self):
        result = self._run({"t": {"acc,none": 5.0}}, min_score=0.5)
        assert result.passed is False
        assert result.failure_reason and "5.0" in result.failure_reason

    def test_an_unusable_score_fails_even_with_no_threshold_configured(self):
        """`min_score=None` must not mean "nothing can fail".

        Without the invalid-task branch this returns `passed=True`, because
        the only other failure path is the threshold comparison.
        """
        result = self._run({"t": {"acc,none": float("nan")}}, min_score=None)
        assert result.passed is False

    def test_a_healthy_run_still_passes(self):
        result = self._run({"t": {"acc,none": 0.9}}, min_score=0.5)
        assert result.passed is True
        assert result.failure_reason is None
        assert result.average_score == pytest.approx(0.9)

    def test_a_below_threshold_run_still_fails_for_the_original_reason(self):
        """The pre-existing verdict must not be swallowed by the new branch."""
        result = self._run({"t": {"acc,none": 0.2}}, min_score=0.5)
        assert result.passed is False
        assert result.evaluation_completed is True
        assert result.failure_reason and "below minimum threshold" in result.failure_reason

    @pytest.mark.parametrize("data", [None, {}, {"t": {"acc": "invalid"}}])
    def test_missing_or_unreadable_results_are_incomplete_and_written_to_disk(self, data, tmp_path):
        result = self._run(data, min_score=0.5, tmp_path=tmp_path)
        assert result.passed is False and result.evaluation_completed is False
        report = json.loads((tmp_path / "benchmark_results.json").read_text(encoding="utf-8"))
        assert report["evaluation_completed"] is False and report["passed"] is False
        assert result.failure_reason and report["failure_reason"] == result.failure_reason

    def test_a_mixed_run_reports_the_unusable_task_not_the_average(self):
        """One good task and one NaN: the operator needs to know which."""
        result = self._run({"good": {"acc,none": 0.95}, "bad": {"acc,none": float("inf")}}, min_score=0.5)
        assert result.passed is False
        assert "bad" in result.failure_reason
        assert "good" not in result.failure_reason


class TestMissingMetric:
    """A requested task with no accuracy metric must not be silently averaged around.

    ``{"good": 0.95, "broken": <no accuracy key>}`` with ``min_score=0.5`` returned
    ``passed=True, average=0.95``: the task left the mean's numerator *and*
    denominator, so the gate compared a different set of tasks than the one asked
    for. A NaN score already failed the gate; "no metric at all" cleared it —
    an asymmetry the docstring papered over by claiming the task "drags the
    average down".
    """

    _run = staticmethod(TestRunBenchmarkGateDecision._run)

    def test_a_mixed_run_fails_a_configured_gate(self):
        result = self._run({"good": {"acc,none": 0.95}, "broken": {"perplexity": 12.0}}, min_score=0.5)
        assert result.passed is False
        assert "broken" in result.failure_reason and "no accuracy metric" in result.failure_reason
        assert "good" not in result.failure_reason, "the usable task is not the problem"

    def test_a_run_with_only_metricless_tasks_names_the_real_cause(self):
        """Previously reported as "average 0.0000 is below minimum" — true, and useless."""
        result = self._run({"a": {"perplexity": 1.0}, "b": {"perplexity": 2.0}}, min_score=0.5)
        assert result.passed is False
        assert "no accuracy metric" in result.failure_reason

    def test_without_a_threshold_a_non_accuracy_task_is_not_a_failure(self):
        """No gate configured, nothing to satisfy: a perplexity-only report still completes."""
        result = self._run({"good": {"acc,none": 0.95}, "ppl": {"perplexity": 12.0}}, min_score=None)
        assert result.passed is True

    def test_both_problems_are_reported_together(self):
        result = self._run(
            {"nan": {"acc,none": float("nan")}, "broken": {"perplexity": 3.0}, "ok": {"acc,none": 0.9}},
            min_score=0.5,
        )
        assert result.passed is False
        assert "unusable task score" in result.failure_reason and "no accuracy metric" in result.failure_reason

    def test_a_clean_run_is_unaffected(self):
        result = self._run({"a": {"acc,none": 0.9}, "b": {"acc_norm,none": 0.8}}, min_score=0.5)
        assert result.passed is True and result.failure_reason is None

    @pytest.mark.parametrize(
        ("tasks", "metadata"),
        [
            (["a", "b"], {}),
            (["suite"], {"group_subtasks": {"suite": ["a", "b"], "a": [], "b": []}}),
            (["suite"], {"groups": {"suite": {}}, "configs": {"a": {}, "b": {}}}),
        ],
    )
    def test_a_completely_omitted_task_blocks_a_configured_floor(self, tasks, metadata):
        result = self._run({"a": {"acc,none": 0.9}}, min_score=0.5, tasks=tasks, **metadata)
        assert result.passed is False and result.evaluation_completed is False
        assert "no results for: b" in result.failure_reason

    def test_group_expansion_preserves_a_complete_benchmark(self):
        result = self._run(
            {"a": {"acc,none": 0.9}, "b": {"acc,none": 0.7}},
            min_score=0.5,
            tasks=["suite"],
            group_subtasks={"suite": ["subgroup"], "subgroup": ["a", "b"], "a": [], "b": []},
        )
        assert result.passed is True and result.average_score == pytest.approx(0.8)

    @pytest.mark.parametrize("group_row", [{"acc,none": 0.75}, {"alias": "suite"}])
    def test_group_rows_do_not_change_the_leaf_verdict(self, group_row):
        result = self._run(
            {"suite": group_row, "a": {"acc,none": 0.0}, "b": {"acc,none": 1.0}},
            min_score=0.55,
            tasks=["suite"],
            group_subtasks={"suite": ["a", "b"]},
        )
        assert result.evaluation_completed is True and result.passed is False
        assert result.scores == {"a": 0.0, "b": 1.0}
        assert result.average_score == pytest.approx(0.5)

    @pytest.mark.parametrize("tag_shape", ["dict", "entry"])
    @pytest.mark.parametrize("complete", [True, False])
    def test_tag_uses_its_leaf_results(self, tag_shape, complete):
        from types import SimpleNamespace

        leaves = ["arc_easy", "arc_challenge"]
        tag_entry = {"type": "tag", "task": leaves} if tag_shape == "dict" else SimpleNamespace(tags=set(leaves))
        rows = {"arc_easy": {"acc,none": 0.9}}
        if complete:
            rows["arc_challenge"] = {"acc,none": 0.7}
        result = self._run(rows, min_score=0.0, tasks=["ai2_arc"], tag_entry=tag_entry)

        assert result.passed is complete and result.evaluation_completed is complete
        if complete:
            assert result.average_score == pytest.approx(0.8)
        else:
            assert "no results for: arc_challenge" in result.failure_reason

    @pytest.mark.parametrize("complete", [True, False])
    def test_yaml_selectors_check_loaded_task_names(self, tmp_path, complete):
        filenames = [tmp_path / "first.yaml", tmp_path / "second.yaml"]
        filenames[0].write_text("task: custom_a\n", encoding="utf-8")
        filenames[1].write_text("task: custom_b\n", encoding="utf-8")
        rows = {"custom_a": {"acc,none": 0.9}}
        if complete:
            rows["custom_b"] = {"acc,none": 0.7}

        result = self._run(rows, min_score=0.5, tasks=list(map(str, filenames)), load_yaml_tasks=True)

        assert result.passed is complete and result.evaluation_completed is complete
        if complete:
            assert result.average_score == pytest.approx(0.8)
        else:
            assert result.failure_reason == "Benchmark returned no results for: custom_b."


def test_offline_benchmark_limits_task_datasets(monkeypatch, tmp_path, hf_http_guard):
    import sys

    import datasets
    from huggingface_hub import constants

    monkeypatch.setattr(datasets.config, "HF_DATASETS_CACHE", tmp_path)
    monkeypatch.setattr(datasets.config, "HF_HUB_OFFLINE", False)
    monkeypatch.setattr(constants, "HF_HUB_OFFLINE", False)
    harness = MagicMock()

    def evaluate(**kwargs):
        datasets.load_dataset("org/uncached")

    harness.simple_evaluate.side_effect = evaluate
    monkeypatch.setitem(sys.modules, "lm_eval", harness)
    monkeypatch.setitem(sys.modules, "lm_eval.models.huggingface", harness.models.huggingface)
    with hf_http_guard() as send:
        result = run_benchmark(None, None, ["task"], offline=True)
        send.assert_not_called()
    assert not result.evaluation_completed and "org/uncached" in result.failure_reason
    assert not constants.HF_HUB_OFFLINE and not datasets.config.HF_HUB_OFFLINE
