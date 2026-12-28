"""A loop advances on a validated result, independently of launch retries."""

from __future__ import annotations

import gzip
import json
import os
import shutil
from collections.abc import Callable
from compression import zstd
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from metaproc.adapters.registry import ADAPTER_REGISTRY
from metaproc.cli import app
from metaproc.commands.run_process import _ScalarLaunchResult
from metaproc.engine import repeat
from metaproc.engine.dep_state import compute_step_state, infer_dep_states
from metaproc.engine.retry import RetryVerdict, classify_output_failures
from metaproc.engine.run_status import RepeatStatusSummary, scan_run_status, scan_step_progress
from metaproc.engine.spend_cap import read_spend_ledger
from metaproc.engine.validation import validate_item_outputs_detailed
from metaproc.errors import CLIError
from metaproc.io import read_yaml_file
from metaproc.io.state_io import (
    read_attempt_history_at,
    read_repeat_at,
    read_status_at,
    write_repeat_at,
)
from metaproc.models.authored import IOSpec, ProcessStep
from metaproc.models.plan import ResolvedDep
from metaproc.models.runtime import OutputFailureKind, RepeatRecord, ResultRecord, StepState
from metaproc.paths import step_task_state_dir
from metaproc.runtime_projection import scan_task_output_projection
from metaproc.viz import build_viz_model
from metaproc.viz_loader import load_plan_bundle, load_plan_bundle_from_run

_PROCESS = """\
---
process:
  name: refinements
  steps:
    - id: refine
      mode: code
      handler: "handlers.py:refine"
      repeat: POLICY
      outputs:
        decision: {path: "{{run.dir}}/decision.json", kind: file, format: json}
    - id: publish
      mode: code
      needs: [refine]
      handler: "handlers.py:publish"
      inputs:
        decision: {ref: refine.decision}
      outputs:
        final: {path: "{{run.dir}}/final.json", kind: file, format: json}
---
"""

_HANDLERS = """\
import gzip
import json
from pathlib import Path

def refine(context, step):
    base = Path(context["RUNS_DIR"])
    i = int(context.get("step.iteration", 1))
    with (base / "calls").open("a") as fh:
        fh.write(str(i))
    if (base / f"fail-{i}").exists():
        raise ValueError("interrupted")
    done = "false" if (base / "invalid").exists() else i == 2
    if (base / "no-write").exists():
        return
    decision = base / "r1" / "decision.json"
    data = json.dumps({"done": done, "value": i}).encode()
    if (base / "compress").exists():
        decision.with_suffix(".json.gz").write_bytes(gzip.compress(data))
    else:
        decision.write_bytes(data)
    if (base / "fail-after-write").exists():
        raise ValueError("interrupted after write")

def publish(context, step):
    base = Path(context["RUNS_DIR"])
    with (base / "calls").open("a") as fh:
        fh.write("P")
    (base / "r1" / "final.json").write_bytes((base / "r1" / "decision.json").read_bytes())
"""


class Workflow:
    def __init__(self, root: Path, policy: str = "{max_iterations: 3}") -> None:
        self.root = root
        self.path = root / "test.process.md"
        self.run = root / "r1"
        self.task = step_task_state_dir(self.run, "refine")
        self.path.write_text(_PROCESS.replace("POLICY", policy))
        (root / "handlers.py").write_text(_HANDLERS)

    def launch(self, *flags: str, failure: bool = False) -> str:
        result = CliRunner().invoke(
            app,
            [
                "run-process",
                str(self.path),
                "--var",
                f"RUNS_DIR={self.root}",
                "--var",
                "RUN_ID=r1",
                *flags,
            ],
        )
        assert (result.exit_code != 0) == failure, (result.output, result.exception)
        return f"{result.output}\n{result.exception}" if result.exception else result.output

    @property
    def calls(self) -> str:
        return (self.root / "calls").read_text()


def test_iteration_bound_and_reuse(tmp_path: Path) -> None:
    job = Workflow(tmp_path)
    job.launch()
    assert job.calls == "123P"
    assert len(read_attempt_history_at(job.task)) == 3
    assert read_yaml_file(job.run / "final.json")["value"] == 3
    job.launch()
    assert job.calls == "123P"
    job.launch("--force")
    assert job.calls == "123P123P"


def test_result_can_end_a_loop_early(tmp_path: Path) -> None:
    job = Workflow(tmp_path, "{max_iterations: 10, until: decision}")
    job.launch()
    assert job.calls == "12P"
    assert read_yaml_file(job.task / "repeat.yaml")["stop_reason"] == "until"


def test_resume_retries_only_the_failed_iteration(tmp_path: Path) -> None:
    job = Workflow(tmp_path)
    failure = tmp_path / "fail-2"
    failure.touch()
    job.launch(failure=True)
    assert job.calls == "12"
    job.launch("--only", "publish", failure=True)
    failure.unlink()
    job.launch()
    assert job.calls == "1223P"


def test_bad_signal_does_not_publish_or_count(tmp_path: Path) -> None:
    job = Workflow(tmp_path, "{max_iterations: 4, until: decision}")
    invalid = tmp_path / "invalid"
    invalid.touch()
    job.launch(failure=True)
    assert job.calls == "1"
    invalid.unlink()
    job.launch()
    assert job.calls == "112P"


@pytest.mark.parametrize(
    "policy",
    [
        {},
        {"until": "decision"},
        {"max_iterations": 0},
        {"max_iterations": True},
        {"max_duration_s": -1},
        {"max_duration_s": 60, "until": "missing"},
    ],
)
def test_reject_unbounded_or_invalid_loop(policy: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="repeat"):
        ProcessStep.model_validate({"id": "x", "mode": "code", "command": "true", "repeat": policy})


def test_deadline_allows_active_pass_to_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    start = datetime(2026, 1, 1, tzinfo=UTC)

    def clock() -> datetime:
        return start + timedelta(seconds=5 if (tmp_path / "calls").exists() else 0)

    monkeypatch.setattr(repeat, "_now", clock)
    job = Workflow(tmp_path, "{max_duration_s: 5}")
    job.launch()
    assert job.calls == "1P"
    assert read_yaml_file(job.task / "repeat.yaml")["stop_reason"] == "max_duration_s"
    job.launch()
    assert job.calls == "1P"


def test_resume_cannot_reset_clock_or_claim_an_older_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    start = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(repeat, "_now", lambda: start)
    job = Workflow(tmp_path, "{max_duration_s: 5, max_iterations: 3}")
    (tmp_path / "fail-2").touch()
    job.launch(failure=True)
    monkeypatch.setattr(repeat, "_now", lambda: start + timedelta(hours=1))
    job.launch(failure=True)
    assert job.calls == "12"
    assert not (job.run / "final.json").exists()


def test_change_of_policy_restarts_loop_and_invalidates_consumer(tmp_path: Path) -> None:
    job = Workflow(tmp_path)
    job.launch()
    job.path.write_text(_PROCESS.replace("POLICY", "{max_iterations: 2}"))
    job.launch()
    assert job.calls == "123P12P"


def interrupt_checkpoint(job: Workflow, monkeypatch: pytest.MonkeyPatch, after: int) -> None:
    def interrupted(state_dir: Path, record: RepeatRecord) -> Path:
        if record.completed == after:
            raise OSError("checkpoint interrupted")
        return write_repeat_at(state_dir, record)

    with monkeypatch.context() as patch:
        patch.setattr(repeat, "write_repeat_at", interrupted)
        job.launch(failure=True)


@pytest.mark.parametrize("after", [1, 3])
def test_interrupted_checkpoint_reconciles_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    job = Workflow(tmp_path)
    interrupt_checkpoint(job, monkeypatch, after)
    assert job.calls == "123"[:after]
    job.launch("--only", "publish", failure=True)
    job.launch()
    assert job.calls == "123P"


@pytest.mark.parametrize(
    "attrs",
    [
        {"mode": "manual"},
        {
            "mode": "composite",
            "uses": "deps.child",
            "for_each": {"over": "roster", "bind": "x", "bind_fields": ["x"]},
        },
        {"mode": "agent", "for_each": {"over": "roster", "bind": "x", "bind_fields": ["x"]}},
    ],
)
def test_sequential_and_mapped_work_are_distinct(attrs: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="repeat requires a scalar"):
        ProcessStep.model_validate({"id": "x", "repeat": {"max_iterations": 2}, **attrs})


def test_recovery_cannot_publish_a_missing_last_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Workflow(tmp_path, "{max_iterations: 1}")
    interrupt_checkpoint(job, monkeypatch, after=1)
    (job.run / "decision.json").unlink()
    job.launch()
    assert job.calls == "11P"


def test_preview_does_not_accept_intermediate_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Workflow(tmp_path)
    interrupt_checkpoint(job, monkeypatch, 1)
    task = scan_task_output_projection(job.run).tasks[0]
    assert task.state == "pending"
    assert not task.accepted_outputs
    assert task.unaccepted_outputs[0].reason == "task-not-successful"
    job.launch()
    task = next(t for t in scan_task_output_projection(job.run).tasks if t.key.step_id == "refine")
    assert task.state == "completed"
    assert [output.name for output in task.accepted_outputs] == ["decision"]


def test_unfinished_output_is_not_a_present_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = Workflow(tmp_path)
    interrupt_checkpoint(job, monkeypatch, 1)
    bundle = load_plan_bundle_from_run(job.run)
    assert bundle is not None
    bundle.plan.deps["draft"] = ResolvedDep(
        path=str(job.run / "decision.json"), produced_by="refine.decision"
    )
    assert infer_dep_states(bundle.plan, job.run)["draft"] == "missing"
    job.launch()
    assert infer_dep_states(bundle.plan, job.run)["draft"] == "present"


def test_removing_repeat_leaves_an_ordinary_step_current(tmp_path: Path) -> None:
    job = Workflow(tmp_path)
    job.launch()
    job.path.write_text(_PROCESS.replace("      repeat: POLICY\n", ""))
    job.launch()
    bundle = load_plan_bundle_from_run(job.run)
    assert bundle is not None
    assert compute_step_state(job.run, bundle.plan, "refine") == StepState.current


def test_cannot_use_a_decision_from_a_failed_attempt(tmp_path: Path) -> None:
    job = Workflow(tmp_path, "{max_iterations: 1, until: decision}")
    marker = tmp_path / "fail-after-write"
    marker.touch()
    job.launch(failure=True)
    marker.unlink()
    (tmp_path / "no-write").touch()
    job.launch(failure=True)
    assert job.calls == "11"


@pytest.mark.parametrize("replacement", ["{}", '{"done": false}'])
def test_resume_rechecks_interrupted_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replacement: str
) -> None:
    job = Workflow(tmp_path, "{max_iterations: 3, until: decision}")
    interrupt_checkpoint(job, monkeypatch, 2)
    (job.run / "decision.json").write_text(replacement)
    job.launch()
    assert job.calls == "122P"


def test_only_rechecks_completed_decision(tmp_path: Path) -> None:
    job = Workflow(tmp_path, "{max_iterations: 3, until: decision}")
    job.launch()
    (job.run / "decision.json").write_text("{}")
    job.launch("--only", "publish", failure=True)
    assert job.calls == "12P"
    job.launch()
    assert job.calls == "12P12P"


def test_compressed_decision_can_end_loop(tmp_path: Path) -> None:
    job = Workflow(tmp_path, "{max_iterations: 3, until: decision}")
    (tmp_path / "compress").touch()
    job.launch("--only", "refine")
    assert job.calls == "12"


_PASS = """\
---
process:
  name: pass
  steps:
    - id: draft
      mode: code
      handler: handlers.py:refine
      outputs:
        draft: {path: "{{run.dir}}/../decision.json", kind: file, format: json}
    - id: review
      mode: code
      handler: handlers.py:review
      needs: [draft]
      outputs:
        stop: {path: "{{run.dir}}/stop.json", kind: file, format: json}
---
"""


def composite_job(root: Path, policy: str = "max_iterations: 3") -> Workflow:
    job = Workflow(root, "{" + policy + ", until: stop, preserve_outputs: {decision: drafts}}")
    parent = job.path.read_text().replace(
        "  steps:", "  deps:\n    child: {path: ./pass.process.md, as: path}\n  steps:"
    )
    parent = parent.replace(
        'mode: code\n      handler: "handlers.py:refine"', "mode: composite\n      uses: deps.child"
    )
    job.path.write_text(
        parent.replace(
            "        decision: {path:",
            '        stop: {path: "{{run.dir}}/refine/stop.json", kind: file, format: json}\n        decision: {path:',
        )
    )
    (root / "pass.process.md").write_text(_PASS)
    (root / "handlers.py").write_text(
        _HANDLERS
        + """
def review(context, step):
    base = Path(context["RUNS_DIR"])
    if (base / "interrupt").exists():
        raise RuntimeError("review interrupted")
    proposal = base / "r1/decision.json"
    decision = json.loads(proposal.read_bytes())
    if (base / "tamper").exists():
        proposal.write_text("{}")
    if (base / "cutoff").exists():
        decision["latest_start"] = (base / "cutoff").read_text()
    (Path(context["run.dir"]) / "stop.json").write_text(json.dumps(decision))
"""
    )
    return job


def test_composite_resumes_failed_review_without_repeating_draft(tmp_path: Path) -> None:
    job = composite_job(tmp_path)
    marker = tmp_path / "interrupt"
    marker.touch()
    job.launch(failure=True)
    assert job.calls == "1"
    job.launch("--only", "publish", failure=True)
    marker.unlink()
    job.launch()
    job.launch()
    assert job.calls == "12P"
    drafts = read_attempt_history_at(step_task_state_dir(job.run / "refine", "draft"))
    assert len(drafts) == 2
    assert read_yaml_file(job.run / "drafts" / f"{drafts[0].attempt_id}.json")["value"] == 1
    assert read_yaml_file(job.run / "final.json")["value"] == 2
    assert read_yaml_file(job.task / "repeat.yaml")["stop_reason"] == "until"


@pytest.mark.parametrize("damage", ["missing", "replaced", "decision", "receipt"])
def test_counted_pass_requires_recoverable_evidence_before_advancing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    job = composite_job(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    (tmp_path / "cutoff").write_text((start + timedelta(minutes=2)).isoformat())
    monkeypatch.setattr(repeat, "_now", lambda: start)

    def interrupt(*args: object, **kwargs: object) -> None:
        raise OSError("interrupted before archive copy")

    with monkeypatch.context() as patch:
        patch.setattr(repeat, "copyfile_atomic", interrupt)
        assert "interrupted before archive copy" in job.launch(failure=True)
    assert read_yaml_file(job.task / "repeat.yaml")["completed"] == 1
    path = {
        "decision": job.run / "refine/stop.json",
        "receipt": job.task / "result.yaml",
    }.get(damage, job.run / "decision.json")
    original = path.read_bytes()
    if damage in {"missing", "receipt"}:
        path.unlink()
    else:
        path.write_text('{"done":false,"value":99}')
    if damage == "decision":
        monkeypatch.setattr(repeat, "_now", lambda: start + timedelta(minutes=3))
    assert "Cannot recover counted iteration" in job.launch(failure=True)
    assert job.calls == "1"
    assert not (job.run / "final.json").exists()
    path.write_bytes(original)
    job.launch()
    if damage == "decision":
        assert job.calls == "1P"
        assert read_yaml_file(job.task / "repeat.yaml")["stop_reason"] == "latest_start"
    else:
        assert job.calls == "12P"
        (archived,) = (job.run / "drafts").glob("*.json")
        assert read_yaml_file(archived)["value"] == 1


@pytest.mark.parametrize("reference", ["deps.brief", "./draft.md"])
def test_child_prompt_edit_replaces_completed_loop_and_consumer(
    tmp_path: Path, reference: str
) -> None:
    job = composite_job(tmp_path)
    prompt = tmp_path / "draft.md"
    prompt.write_text("original")
    (tmp_path / "pass.process.md").write_text(
        _PASS.replace(
            "  steps:", "  deps:\n    brief: {path: ./draft.md, as: path}\n  steps:"
        ).replace(
            "      handler: handlers.py:refine",
            f"      handler: handlers.py:refine\n      prompt_paths: [{reference}]",
        )
    )
    job.launch()
    job.launch()
    assert job.calls == "12P"
    prompt.write_text("revised")
    job.launch("--only", "publish", failure=True)
    job.launch()
    job.launch()
    assert job.calls == "12P12P"


@pytest.mark.parametrize("cutoff", [90, "90", "2026-01-01T00:00:00"])
def test_latest_start_requires_iso_time_with_offset(tmp_path: Path, cutoff: int | str) -> None:
    path = tmp_path / "signal.json"
    path.write_text(json.dumps({"done": False, "latest_start": cutoff}))
    with pytest.raises(CLIError, match="latest_start"):
        repeat.repeat_decision(path, None)


@pytest.mark.parametrize("expire", ["deadline", "latest_start"])
def test_composite_rechecks_clock_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expire: str
) -> None:
    job = composite_job(tmp_path, 'deadline: {path: "{{run.dir}}/window.json", extract: end}')
    job.run.mkdir()
    (job.run / "window.json").write_text('{"end":"2026-01-01T00:05:00Z"}')
    if expire == "latest_start":
        (tmp_path / "cutoff").write_text("2026-01-01T00:02:00Z")
    monkeypatch.setattr(repeat, "_now", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    interrupt_checkpoint(job, monkeypatch, 1)
    assert job.calls == "1"
    (job.run / "window.json").write_text('{"end":"2030-01-01T00:00:00Z"}')
    minute = 5 if expire == "deadline" else 3
    monkeypatch.setattr(repeat, "_now", lambda: datetime(2026, 1, 1, 0, minute, tzinfo=UTC))
    job.launch()
    assert job.calls == "1P"
    assert read_yaml_file(job.task / "repeat.yaml")["stop_reason"] == expire


def test_preservation_requires_fresh_output(tmp_path: Path) -> None:
    job = Workflow(tmp_path, "{max_iterations: 2, preserve_outputs: {decision: drafts}}")
    (tmp_path / "no-write").touch()
    job.run.mkdir()
    (job.run / "decision.json").write_text("{}")
    job.launch(failure=True)
    assert job.calls == "1"
    assert not (job.run / "drafts").exists()
    assert not (job.run / "final.json").exists()


@pytest.mark.parametrize(
    "policy",
    [
        {"deadline": ""},
        {"max_iterations": 2, "preserve_outputs": {"missing": "drafts"}},
        {"max_iterations": 2, "preserve_outputs": {"decision": "../outside"}},
        {"max_iterations": 2, "preserve_outputs": {"decision": "/absolute"}},
    ],
)
def test_invalid_preservation_policy(policy: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="repeat"):
        ProcessStep.model_validate(
            {
                "id": "x",
                "mode": "code",
                "command": "true",
                "repeat": policy,
                "outputs": {"decision": {"path": "x.json", "kind": "file"}},
            }
        )


def test_closed_or_naive_deadline_never_launches(tmp_path: Path) -> None:
    for value in ("2000-01-01T00:00:00Z", "2099-01-01T00:00:00"):
        job = Workflow(tmp_path, f'{{deadline: "{value}"}}')
        job.launch(failure=True)
        assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    ("policy", "replacement"),
    [
        ("preserve_outputs: {decision: drafts}", '{"done": false, "value": "replacement"}'),
        ("until: decision", '{"done": true}'),
    ],
)
def test_status_and_reuse_agree_on_changed_output(
    tmp_path: Path, policy: str, replacement: str
) -> None:
    job = Workflow(tmp_path, f"{{max_iterations: 1, {policy}}}")
    job.launch()
    bundle = load_plan_bundle_from_run(job.run)
    assert bundle is not None
    plan = bundle.plan
    path = job.run / "decision.json"
    plan.deps["draft"] = ResolvedDep(path=str(path), produced_by="refine.decision")
    original = path.read_bytes()
    snapshot = tmp_path / "snapshot"
    shutil.copytree(job.run, snapshot)
    path.write_text(replacement)
    copied = next(
        t for t in scan_task_output_projection(snapshot).tasks if t.key.step_id == "refine"
    )
    assert copied.state == "completed" and copied.accepted_outputs
    assert compute_step_state(job.run, plan, "refine") == StepState.missing
    assert infer_dep_states(plan, job.run)["draft"] == "missing"
    assert scan_step_progress(job.run, plan).nodes["refine"].state == "pending"
    task = next(t for t in scan_task_output_projection(job.run).tasks if t.key.step_id == "refine")
    assert task.state == "pending" and not task.accepted_outputs
    job.launch("--only", "publish", failure=True)
    path.write_bytes(original)
    assert compute_step_state(job.run, plan, "refine") == StepState.current
    job.launch()
    assert job.calls == "1P"
    path.write_text(replacement)
    job.launch()
    assert job.calls == "1P1P"


def test_archive_collision_does_not_overwrite_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = composite_job(tmp_path)
    interrupt_checkpoint(job, monkeypatch, 1)
    (job.run / "drafts").mkdir()
    archive = (
        job.run
        / "drafts"
        / (
            read_attempt_history_at(step_task_state_dir(job.run / "refine", "draft"))[0].attempt_id
            + ".json"
        )
    )
    archive.write_text("conflict")
    job.launch(failure=True)
    assert archive.read_text() == "conflict"
    assert job.calls == "1"


@pytest.mark.parametrize("marker", ["invalid", "tamper", "no-write"])
def test_composite_cannot_publish_invalid_or_stale_results(tmp_path: Path, marker: str) -> None:
    job = composite_job(tmp_path)
    (tmp_path / marker).touch()
    job.run.mkdir()
    (job.run / "decision.json").write_text('{"done":false}')
    job.launch(failure=True)
    assert job.calls == "1"
    assert not (job.run / "final.json").exists()


@pytest.mark.parametrize("damage", ["repeat.yaml", "result.yaml", "decision.json"])
def test_replacing_a_completed_loop_invalidates_prior_consumers(
    tmp_path: Path, damage: str
) -> None:
    job = Workflow(tmp_path, "{max_iterations: 1, until: decision}")
    job.launch()
    if damage == "decision.json":
        (job.run / damage).write_text('{"done": true}')
        # Selecting only the loop defers its consumers until the next full resume.
        job.launch("--only", "refine")
        assert job.calls == "1P1"
    else:
        (job.task / damage).unlink()
    job.launch()
    job.launch()
    assert job.calls == "1P1P"


def test_false_repeat_condition_runs_one_pass_without_a_deadline(tmp_path: Path) -> None:
    job = composite_job(tmp_path, 'condition: "RUN_ID == other", deadline: "2000-01-01T00:00:00Z"')
    job.launch()
    job.launch()
    assert job.calls == "1P"
    assert read_yaml_file(job.task / "result.yaml")["repeat_digests"]["decision"]
    assert read_yaml_file(job.run / "refine" / "stop.json")["value"] == 1


def test_repeat_condition_selects_iterations(tmp_path: Path) -> None:
    job = Workflow(tmp_path, '{condition: "RUN_ID == r1", max_iterations: 2}')
    job.launch()
    assert job.calls == "12P"


def test_unknown_condition_variable_cannot_bypass_deadline(tmp_path: Path) -> None:
    job = Workflow(tmp_path, '{condition: "TYPO == r1", deadline: "2000-01-01T00:00:00Z"}')
    assert "unknown repeat.condition variable 'TYPO'" in job.launch(failure=True)
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("failed_step", ["draft", "review"])
def test_expired_pass_can_finish_review_but_cannot_start_a_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_step: str,
) -> None:
    job = composite_job(tmp_path, "max_duration_s: 30")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(repeat, "_now", lambda: start)
    marker = tmp_path / ("fail-1" if failed_step == "draft" else "interrupt")
    marker.touch()
    job.launch(failure=True)
    assert job.calls == "1"
    marker.unlink()
    monkeypatch.setattr(repeat, "_now", lambda: start + timedelta(minutes=1))
    job.launch(failure=failed_step == "draft")
    assert job.calls == ("1" if failed_step == "draft" else "1P")


def test_composite_cannot_reuse_a_modified_child_after_review_failure(tmp_path: Path) -> None:
    job = composite_job(tmp_path)
    marker = tmp_path / "interrupt"
    marker.touch()
    job.launch(failure=True)
    marker.unlink()
    (job.run / "decision.json").write_text('{"done":true,"value":99}')
    job.launch()
    assert job.calls == "112P"


def test_composite_cannot_skip_review_by_selecting_a_child(tmp_path: Path) -> None:
    job = composite_job(tmp_path)
    job.launch("--only-scope-step", "refine/draft", "--only", "refine", failure=True)
    assert not (tmp_path / "calls").exists()


# ── Repeat hardening regressions (mp-eyow) ───────────────────────


_REPEAT_AGENT = "repeat-test-agent"
_OK_LOG = '{"type":"result","status":"success"}\n'
_COST_LOG = (
    '{"type":"system","subtype":"init","model":"claude-sonnet-4-5"}\n'
    '{"type":"result","subtype":"success","is_error":false,"total_cost_usd":0.60}\n'
)
_DRAFT_DEC_OUTS = (
    '{draft: {path: "{{run.dir}}/draft.json", kind: file, format: json}, '
    'decision: {path: "{{run.dir}}/decision.json", kind: file, format: json}}'
)


class _RepeatStubAdapter:
    adapter_type = short_name = _REPEAT_AGENT
    default_model = None
    slot_credential_filename = "credential.txt"
    compatible_fallback_adapters: list[str] = []  # noqa: RUF012

    def build_command(self, prompt_file: Path, *_args: object) -> list[str]:
        return ["true", str(prompt_file)]

    def prepare_env(self, env: dict[str, str], *_args: object) -> dict[str, str]:
        return env

    def working_directory(self, *_args: object) -> Path | None:
        return None

    def parse_result_event(self, _line: str) -> dict[str, object] | None:
        return None

    def check_auth(self) -> object:
        return object()

    def auth_info(self) -> str:
        return ""

    def validate_config(self, *_args: object) -> list[object]:
        return []

    def bootstrap(self, _home: Path) -> None:
        return None


def _agent_spec(
    root: Path, steps_yaml: str, *, retries: int = 0, filename: str = "agent.process.md"
) -> Path:
    retry = f"    retry: {{max_retries: {retries}, initial_backoff_s: 0}}\n" if retries else ""
    spec = root / filename
    spec.write_text(
        f"---\nprocess:\n  name: agent-repeat\n  defaults:\n    default_adapter: {_REPEAT_AGENT}\n"
        f"    adapters: {{{_REPEAT_AGENT}: {{type: {_REPEAT_AGENT}}}}}\n{retry}  steps:\n{steps_yaml}---\n"
    )
    return spec


def _refine_step(
    repeat_yaml: str,
    outputs: str = '{decision: {path: "{{run.dir}}/decision.json", kind: file, format: json}}',
    extra: str = "",
) -> str:
    return (
        f"    - id: refine\n      mode: agent\n      repeat: {{{repeat_yaml}}}\n"
        f'      prompt_prefix: "Pass {{{{step.iteration}}}}."\n{extra}      outputs: {outputs}\n'
    )


def _run_spec(
    spec: Path, root: Path, *extra: str, run_id: str = "r1", failure: bool = False
) -> str:
    args = ["run-process", str(spec), "--var", f"RUNS_DIR={root}", "--var", f"RUN_ID={run_id}"]
    res = CliRunner().invoke(app, [*args, *extra])
    assert (res.exit_code != 0) == failure, (res.output, res.exception)
    return f"{res.output}\n{res.exception}" if res.exception else res.output


def _status_out(run_dir: Path, *flags: str) -> str:
    res = CliRunner().invoke(app, ["status", str(run_dir), *flags])
    assert res.exit_code == 0, res.output
    return res.output


def _first_stop(run_dir: Path) -> Any:
    stops = scan_run_status(run_dir, include_system=False, plan=None).dispatch_stops
    assert stops
    return stops[0]


def _scripted_agent(
    monkeypatch: pytest.MonkeyPatch,
    run_dir: Path,
    actions: list[tuple[dict[str, str], int]] | Callable[[str, int], tuple[dict[str, str], int]],
    *,
    log_text: str = _OK_LOG,
) -> tuple[list[str], list[str]]:
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT, _RepeatStubAdapter())
    prompts, log_names = [], []

    async def _fake(cmd: list[str], *_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        idx = len(prompts)
        lp = Path(kwargs["log_path"])
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(log_text, encoding="utf-8")
        log_names.append(lp.name)
        prompt = Path(cmd[1]).read_text(encoding="utf-8")
        prompts.append(prompt)
        files, rc = actions(prompt, idx) if callable(actions) else actions[idx]
        for rel, body in files.items():
            dest = run_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if body == "<DIR>":
                dest.mkdir(exist_ok=True)
            else:
                dest.write_text(body, encoding="utf-8")
        return _ScalarLaunchResult(exit_code=rc, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _fake)
    return prompts, log_names


def test_agent_repeat_retries_anchoring_dedup_and_failure_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content retries, A3 anchoring/crash-reset, B4 dedup, and A5 failure kinds."""
    outs = _DRAFT_DEC_OUTS[:-1] + ', notes: {path: "{{run.dir}}/notes.md", kind: file}}'
    spec = _agent_spec(
        tmp_path,
        _refine_step("max_iterations: 4, until: decision, preserve_outputs: {draft: drafts}", outs),
        retries=2,
    )
    # 1. Malformed `until` + untouched `preserve_outputs` trigger content retries with feedback.
    prompts, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r1",
        [
            ({"draft.json": '{"v":1}', "decision.json": '{"s":"no"}', "notes.md": "ok"}, 0),
            ({"draft.json": '{"v":1,"fix":true}', "decision.json": '{"done":false}'}, 0),
            ({"decision.json": '{"done":true}'}, 0),
            ({"draft.json": '{"v":2}', "decision.json": '{"done":true}'}, 0),
        ],
    )
    _run_spec(spec, tmp_path)
    assert len(prompts) == 4
    assert "Pass 1." in prompts[0] and ("repeat.until" in prompts[1] or "done" in prompts[1])
    assert "Pass 2." in prompts[2] and "Attempt did not update preserved output" in prompts[3]
    rec = read_yaml_file(step_task_state_dir(tmp_path / "r1", "refine") / "repeat.yaml")
    assert (rec["stop_reason"], rec["completed"]) == ("until", 2)
    archived = next((tmp_path / "r1/drafts").glob("*.json"))
    assert json.loads(archived.read_text()) == {"v": 1, "fix": True}

    # 2. A3: symmetric anchoring (retry fixes only notes.md) + crash-retry baseline reset.
    sym_p, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r_sym",
        [({"draft.json": '{"v":1}', "decision.json": '{"done":true}'}, 0), ({"notes.md": "ok"}, 0)],
    )
    _run_spec(spec, tmp_path, run_id="r_sym")
    assert len(sym_p) == 2

    crash_p, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r_crash",
        [
            ({"draft.json": '{"p":1}', "decision.json": '{"done":true}'}, 1),
            ({}, 0),
            ({"draft.json": '{"c":1}', "decision.json": '{"done":true}', "notes.md": "ok"}, 0),
        ],
    )
    _run_spec(spec, tmp_path, run_id="r_crash")
    assert len(crash_p) == 3
    assert all(t in crash_p[2] for t in ("notes.md", "repeat.fresh_output", "repeat.until"))

    # 3. B4 deduplication + A5 semantic/structural/unreadable OutputFailureKind routing.
    bundle = load_plan_bundle(spec, params={"RUNS_DIR": str(tmp_path), "RUN_ID": "r_sym"})
    target = next(s for s in bundle.plan.steps if s.step_id == "refine")
    svars = repeat.repeat_step_variables(target, {"RUNS_DIR": str(tmp_path), "RUN_ID": "r_sym"})
    dec_p, drf_p = tmp_path / "r_sym/decision.json", tmp_path / "r_sym/draft.json"
    dec_s, drf_s = repeat.decision_stamp(dec_p), repeat.decision_stamp(drf_p)
    dups = repeat.validate_repeat_outputs(
        target,
        svars,
        before_decision=dec_s,
        before_outputs={"draft": (drf_p, drf_s), "decision": (dec_p, dec_s)},
    )
    assert [(f.output, f.invariant, f.kind) for f in dups] == [
        ("draft", "repeat.fresh_output", OutputFailureKind.semantic),
        ("decision", "repeat.until", OutputFailureKind.semantic),
    ]
    unr_fail = {"draft": IOSpec(path="draft.json", on_invalid={"unreadable": "fail"})}
    assert classify_output_failures([dups[0]], unr_fail) == RetryVerdict.RETRY
    for body, kind, opt in (
        ('{"s":"no done"}', OutputFailureKind.structural, "structural"),
        ("{not-json", OutputFailureKind.unreadable, "unreadable"),
    ):
        dec_p.write_text(body)
        got = repeat.validate_repeat_outputs(
            target, svars, before_decision=dec_s, before_outputs={}
        )
        assert len(got) == 1 and got[0].kind == kind and got[0].invariant == "repeat.until"
        assert classify_output_failures(got, target.outputs) == RetryVerdict.RETRY
        opt_spec = {"decision": IOSpec(path="decision.json", on_invalid={opt: "fail"})}
        assert classify_output_failures(got, opt_spec) == RetryVerdict.FAIL


def test_agent_inside_repeated_composite_and_review_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated composite with a mode:agent writer reuses its draft after review failure."""
    _agent_spec(
        tmp_path,
        '    - id: draft\n      mode: agent\n      prompt_prefix: "Pass {{step.iteration}}."\n'
        '      outputs: {draft: {path: "{{run.dir}}/../draft.json", kind: file, format: json}}\n'
        '    - id: review\n      mode: code\n      needs: [draft]\n      handler: "handlers.py:review"\n'
        '      outputs: {stop: {path: "{{run.dir}}/stop.json", kind: file, format: json}}\n',
        filename="child.process.md",
    )
    parent = tmp_path / "parent.process.md"
    parent.write_text(
        "---\nprocess:\n  name: acr\n  deps: {child: {path: ./child.process.md, as: path}}\n"
        "  steps:\n    - id: refine\n      mode: composite\n      uses: deps.child\n"
        "      repeat: {max_iterations: 3, until: stop, preserve_outputs: {draft: drafts}}\n"
        '      outputs: {draft: {path: "{{run.dir}}/draft.json", kind: file, format: json}, '
        'stop: {path: "{{run.dir}}/refine/stop.json", kind: file, format: json}}\n---\n'
    )
    (tmp_path / "handlers.py").write_text(
        "import json\nfrom pathlib import Path\ndef review(ctx, step):\n"
        '    base = Path(ctx["RUNS_DIR"])\n'
        '    if (base / "fail").exists(): raise RuntimeError("review failed")\n'
        '    d = json.loads((base / "r1/draft.json").read_text())\n'
        '    (Path(ctx["run.dir"]) / "stop.json").write_text(json.dumps({"done": d["p"] >= 2}))\n'
    )
    passes: list[int] = []

    def _draft(pr: str, _i: int) -> tuple[dict[str, str], int]:
        n = 1 if "Pass 1." in pr else 2
        passes.append(n)
        return ({"draft.json": json.dumps({"p": n})}, 0)

    _, logs = _scripted_agent(monkeypatch, tmp_path / "r1", _draft)
    (tmp_path / "fail").touch()
    _run_spec(parent, tmp_path, failure=True)
    assert passes == [1]
    (tmp_path / "fail").unlink()
    _run_spec(parent, tmp_path)
    assert (
        passes == [1, 2] and any("-pass1" in n for n in logs) and any("-pass2" in n for n in logs)
    )
    assert (
        read_yaml_file(step_task_state_dir(tmp_path / "r1", "refine") / "repeat.yaml")["completed"]
        == 2
    )


def test_repeat_spend_cap_clock_wording_resume_and_nested_composite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spend-cap gating: A1 clock safety, A4 wording/singular, B5 same-cap resume & composite."""
    # 1. A1: Pre-dispatch refusal never creates repeat.yaml or starts max_duration_s clock.
    clk_spec = _agent_spec(
        tmp_path,
        '    - id: prep\n      mode: agent\n      prompt_prefix: "Prep."\n'
        '      outputs: {seed: {path: "{{run.dir}}/seed.json", kind: file, format: json}}\n'
        + _refine_step(
            "max_iterations: 2, max_duration_s: 30, until: decision", extra="      needs: [prep]\n"
        ),
        filename="clock.process.md",
    )
    start = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    now = [start]
    monkeypatch.setattr(repeat, "_now", lambda: now[0])
    clk_p, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r_clk",
        lambda pr, _: (
            {"seed.json": '{"ok":true}'} if "Prep." in pr else {"decision.json": '{"done":true}'},
            0,
        ),
        log_text=_COST_LOG,
    )
    _run_spec(clk_spec, tmp_path, "--max-spend-usd", "0.50", run_id="r_clk", failure=True)
    assert (
        len(clk_p) == 1
        and not (step_task_state_dir(tmp_path / "r_clk", "refine") / "repeat.yaml").exists()
    )
    assert _first_stop(tmp_path / "r_clk").phase == "pre-dispatch"
    now[0] = start + timedelta(seconds=60)
    _run_spec(clk_spec, tmp_path, "--max-spend-usd", "5.00", run_id="r_clk")
    assert len(clk_p) == 2

    # 2. Iteration-bounded spend-cap stop, status wording, and higher-cap resume.
    iter_spec = _agent_spec(tmp_path, _refine_step("max_iterations: 3"), filename="iter.process.md")
    iter_p, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r_iter",
        lambda _p, i: ({"decision.json": json.dumps({"done": False, "pass": i + 1})}, 0),
        log_text=_COST_LOG,
    )
    _run_spec(iter_spec, tmp_path, "--max-spend-usd", "0.50", run_id="r_iter", failure=True)
    ledger = read_spend_ledger(tmp_path / "r_iter")
    assert len(iter_p) == 1 and ledger is not None and ledger.measured_usd >= 0.60
    st_iter = _status_out(tmp_path / "r_iter")
    assert "Status: BUDGET-STOPPED" in st_iter
    assert (
        "Stopped: step 'refine' is budget-stopped (in-run), 2 iterations not dispatched" in st_iter
    )
    _run_spec(iter_spec, tmp_path, "--max-spend-usd", "5.00", run_id="r_iter")
    assert len(iter_p) == 3

    # 3. A4/B5: Time-bounded repeat omits not_dispatched, singular "1 iteration", same-cap pre-dispatch.
    time_spec = _agent_spec(
        tmp_path, _refine_step("max_duration_s: 3600"), filename="time.process.md"
    )
    time_p, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r_time",
        lambda _p, i: ({"decision.json": json.dumps({"done": False, "pass": i + 1})}, 0),
        log_text=_COST_LOG,
    )
    _run_spec(time_spec, tmp_path, "--max-spend-usd", "0.50", run_id="r_time", failure=True)
    st_time = _status_out(tmp_path / "r_time")
    assert "Stopped: step 'refine' is budget-stopped (in-run)" in st_time
    assert (
        "items not dispatched" not in st_time
        and "1 iteration" in st_time
        and "1 iterations" not in st_time
    )
    _run_spec(time_spec, tmp_path, run_id="r_time", failure=True)
    same = _first_stop(tmp_path / "r_time")
    assert len(time_p) == 1 and same.phase == "pre-dispatch" and same.not_dispatched is None

    # 4. B5: Nested composite child spend-cap stop propagates BUDGET-STOPPED to root status.
    _agent_spec(tmp_path, _refine_step("max_iterations: 3"), filename="nested_child.process.md")
    nested = tmp_path / "nested_parent.process.md"
    nested.write_text(
        "---\nprocess:\n  name: np\n  deps: {child: {path: ./nested_child.process.md, as: path}}\n"
        "  steps:\n    - id: stage\n      mode: composite\n      uses: deps.child\n"
        '      outputs: {decision: {path: "{{run.dir}}/stage/decision.json", kind: file, format: json}}\n---\n'
    )
    _scripted_agent(
        monkeypatch,
        tmp_path / "r_nested",
        [({"stage/decision.json": '{"done":false}'}, 0)],
        log_text=_COST_LOG,
    )
    _run_spec(nested, tmp_path, "--max-spend-usd", "0.50", run_id="r_nested", failure=True)
    rstop = _first_stop(tmp_path / "r_nested")
    assert (rstop.step_id, rstop.unit, rstop.not_dispatched) == ("stage/refine", "iterations", 2)
    rout = _status_out(tmp_path / "r_nested")
    assert "Status: BUDGET-STOPPED" in rout
    assert (
        "Stopped: step 'stage/refine' is budget-stopped (in-run), 2 iterations not dispatched"
        in rout
    )


def test_repeat_non_regular_outputs_refused_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B1/C1: Directories, symlinks, and FIFOs fail cleanly without conflict errors or hanging."""
    spec = _agent_spec(
        tmp_path,
        _refine_step(
            "max_iterations: 2, until: decision, preserve_outputs: {draft: drafts}", _DRAFT_DEC_OUTS
        ),
        retries=1,
    )
    prompts, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r_dir",
        [({"draft.json": "<DIR>", "decision.json": '{"done":true}'}, 0)] * 2,
    )
    out = _run_spec(spec, tmp_path, run_id="r_dir", failure=True)
    st = read_status_at(step_task_state_dir(tmp_path / "r_dir", "refine"))
    assert (
        len(prompts) == 2
        and "AttemptTerminalConflictError" not in out
        and st
        and st.state == "failed"
    )

    outside, sym, fifo = tmp_path / "outside.json", tmp_path / "sym.json", tmp_path / "fifo.json"
    outside.write_text('{"done": true}')
    sym.symlink_to(outside)
    os.mkfifo(fifo)
    for bad_path, token in ((sym, "symlink"), (fifo, "special file")):
        val = validate_item_outputs_detailed(
            tmp_path, {"out": IOSpec(path=str(bad_path), kind="file", format="json")}, variables={}
        )
        assert len(val) == 1 and token in val[0].message
        with pytest.raises(CLIError, match=token):
            repeat.decision_stamp(bad_path, label="repeat output")


def test_preserve_outputs_validation_placeholders_symlinks_and_producers(tmp_path: Path) -> None:
    """A2/B2/C2: Placeholders, post-expansion dirs, deferred vars, symlinks, repeat_producers."""
    assert "UNKNOWN_VAR" in Workflow(
        tmp_path, '{max_iterations: 2, preserve_outputs: {decision: "drafts/{{UNKNOWN_VAR}}"}}'
    ).launch(failure=True)
    good = Workflow(
        tmp_path, '{max_iterations: 2, preserve_outputs: {decision: "drafts/{{RUN_ID}}"}}'
    )
    good.launch()
    assert len(list((good.run / "drafts/r1").glob("*.json"))) == 1

    # Post-expansion duplicate, ".", "..", ".state", ".logs" fail before Pass 1.
    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    (dup_dir / "handlers.py").write_text("def refine(c, s): raise AssertionError('ran')\n")
    dup_spec = dup_dir / "dup.process.md"
    dup_spec.write_text(
        "---\nprocess:\n  name: dup\n  steps:\n    - id: refine\n      mode: code\n"
        '      handler: "handlers.py:refine"\n'
        '      repeat: {max_iterations: 2, preserve_outputs: {a: "{{DIR_A}}", b: "{{DIR_B}}"}}\n'
        '      outputs: {a: {path: "{{run.dir}}/a.json", kind: file}, b: {path: "{{run.dir}}/b.json", kind: file}}\n---\n'
    )
    assert "distinct directories" in _run_spec(
        dup_spec, dup_dir, "--var", "DIR_A=d/same", "--var", "DIR_B=d/same", failure=True
    )
    for bad in (".", "d/../../outside", "d/../.state", ".state", ".logs"):
        assert _run_spec(
            dup_spec, dup_dir, "--var", f"DIR_A={bad}", "--var", "DIR_B=ok", failure=True
        )

    # Deferred for_each and INTERNAL_DEFERRED placeholders rejected at plan time.
    def_dir = tmp_path / "deferred"
    def_dir.mkdir()
    (def_dir / "roster.json").write_text('[{"ticker": "AAPL"}]')
    (def_dir / "handlers.py").write_text("def noop(c, s): pass\n")
    def_spec = def_dir / "def.process.md"
    def_spec.write_text(
        "---\nprocess:\n  name: def\n  deps: {roster: {path: ./roster.json, as: path}}\n  steps:\n"
        '    - id: items\n      mode: code\n      handler: "handlers.py:noop"\n'
        "      for_each: {over: deps.roster, bind: ticker, bind_fields: [ticker]}\n"
        '      outputs: {out: {path: "{{run.dir}}/{{ticker}}.json", kind: file}}\n'
        '    - id: refine\n      mode: code\n      handler: "handlers.py:noop"\n'
        '      repeat: {max_iterations: 2, preserve_outputs: {decision: "d/{{ticker}}/{{step.prompt_path}}"}}\n'
        '      outputs: {decision: {path: "{{run.dir}}/decision.json", kind: file}}\n---\n'
    )
    def_msg = _run_spec(def_spec, def_dir, failure=True)
    assert "ticker" in def_msg and "step.prompt_path" in def_msg

    # Symlinked archive dir refused in _preserve; repeat_producers validates typed attempt IDs.
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    job_sym = Workflow(sym_dir, "{max_iterations: 3, preserve_outputs: {decision: drafts}}")
    (job_sym.run / ".state").mkdir(parents=True)
    (job_sym.run / "drafts").symlink_to(job_sym.run / ".state")
    assert "Invalid repeat archive path" in job_sym.launch("--only", "refine", failure=True)
    assert not list((job_sym.run / ".state").glob("att-*.json"))
    with pytest.raises(ValidationError, match="repeat_producers"):
        ResultRecord(
            run_id="r1",
            step_id="refine",
            state="completed",
            validated=True,
            repeat_producers={"d": ".."},
        )


def test_repeated_agent_step_with_step_variant_reuses_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2: Step-level variant + {{run.variant}} outputs preserve and reuse on resume."""
    outs = _DRAFT_DEC_OUTS.replace("{{run.dir}}/", "{{run.dir}}/{{run.variant}}/")
    spec = _agent_spec(
        tmp_path,
        _refine_step(
            "max_iterations: 3, until: decision, preserve_outputs: {draft: drafts}",
            outs,
            "      variant: v1\n",
        ),
    )
    prompts, _ = _scripted_agent(
        monkeypatch,
        tmp_path / "r1",
        lambda _p, i: (
            {
                "v1/draft.json": json.dumps({"p": i + 1}),
                "v1/decision.json": json.dumps({"done": i >= 1}),
            },
            0,
        ),
    )
    _run_spec(spec, tmp_path)
    assert len(prompts) == 2 and len(list((tmp_path / "r1/drafts").glob("*.json"))) == 1
    bundle = load_plan_bundle(spec, params={"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"})
    assert compute_step_state(tmp_path / "r1", bundle.plan, "refine") == StepState.current
    _run_spec(spec, tmp_path)
    assert len(prompts) == 2


def test_preserve_verifies_source_digest_and_keeps_compressed_suffix(tmp_path: Path) -> None:
    """B7 + compound suffix: .json.gz preserved and source digest verified before publish."""
    gz_dir = tmp_path / "gz"
    gz_dir.mkdir()
    job_gz = Workflow(
        gz_dir, "{max_iterations: 3, until: decision, preserve_outputs: {decision: drafts}}"
    )
    (gz_dir / "compress").touch()
    job_gz.launch("--only", "refine")
    (archived,) = (job_gz.run / "drafts").iterdir()
    assert job_gz.calls == "12" and archived.name.endswith(".json.gz")
    assert json.loads(gzip.decompress(archived.read_bytes())) == {"done": False, "value": 1}

    job = Workflow(
        tmp_path, "{max_iterations: 3, until: decision, preserve_outputs: {decision: drafts}}"
    )
    svars = {"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"}
    target = next(
        s for s in load_plan_bundle(job.path, params=svars).plan.steps if s.step_id == "refine"
    )
    job.run.mkdir(parents=True)
    source, original = job.run / "decision.json", b'{"done": false, "value": 1}'
    source.write_bytes(original)
    stamp = repeat.decision_stamp(source)
    assert stamp is not None
    aid = "att-01abc1234567890abcdef12345"
    rec = ResultRecord(
        run_id="r1",
        step_id="refine",
        attempt_id=aid,
        state="completed",
        validated=True,
        repeat_digests={"decision": stamp[5]},
    )
    source.write_bytes(b'{"done": false, "value": 999}')
    dest = job.run / "drafts" / f"{aid}.json"
    with pytest.raises(CLIError, match="Archived output differs"):
        repeat._preserve(target, svars, job.run, rec)  # noqa: SLF001
    assert not dest.exists()
    source.write_bytes(original)
    repeat._preserve(target, svars, job.run, rec)  # noqa: SLF001
    assert dest.read_bytes() == original


def test_decision_stamp_sha256_and_bounded_redacted_decision_read(tmp_path: Path) -> None:
    """B6 (non-vacuous SHA-256 stamp) and C3 (size cap on .gz/.zst + error redaction)."""
    path = tmp_path / "decision.json"
    path.write_text('{"done": false, "v": 1}')
    st_before, before = path.stat(), repeat.decision_stamp(path)
    assert before is not None
    with path.open("r+") as fh:
        fh.write('{"done": false, "v": 2}')
    os.utime(path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    after = repeat.decision_stamp(path)
    assert after is not None and after[5] != before[5]
    assert repeat.repeat_decision(path, (*after[:5], before[5])) is not None
    with pytest.raises(CLIError, match="Attempt did not update"):
        repeat.repeat_decision(path, after)

    oversized = b'{"done": false, "pad": "' + (b"a" * (repeat._MAX_DECISION_BYTES + 1024)) + b'"}'  # noqa: SLF001
    for ext, enc in ((".json.gz", gzip.compress), (".json.zst", zstd.compress)):
        (tmp_path / f"bomb{ext}").write_bytes(enc(oversized))
        with pytest.raises(CLIError, match="exceeds maximum decoded size"):
            repeat.repeat_decision(tmp_path / "bomb.json", None)
        (tmp_path / f"bomb{ext}").unlink()

    for name, body, secret in (
        ("bad_type.json", '{"done": "TOP_SECRET_99999"}', "TOP_SECRET_99999"),
        ("bad_json.json", "RAW_SECRET_88888", "RAW_SECRET_88888"),
    ):
        (tmp_path / name).write_text(body)
        with pytest.raises(CLIError) as exc:
            repeat.repeat_decision(tmp_path / name, None)
        assert secret not in str(exc.value)


def test_repeat_visibility_and_status_summary_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A8 (--dry-run/status/StepDetails), B3 (hash/tamper checks), and C4 (closed Literal/state_io)."""
    with pytest.raises(ValidationError):
        RepeatStatusSummary.model_validate(
            {"completed": 1, "max_iterations": 2, "stop_reason": "bad"}
        )

    def _row(run_dir: Path) -> dict[str, Any]:
        steps = json.loads(_status_out(run_dir, "--steps", "--format", "json"))["steps"]
        return next(s for s in steps if s["step_id"] == "refine")

    job = Workflow(tmp_path, "{max_iterations: 3, until: decision}")
    assert "repeat: max 3x, until decision" in job.launch("--dry-run")

    interrupt_checkpoint(job, monkeypatch, after=1)
    assert "0/3 iterations" in _status_out(job.run, "--steps")

    (tmp_path / "fail-2").touch()
    job.launch(failure=True)
    assert "1/3 iterations" in _status_out(job.run, "--steps")
    assert _row(job.run)["repeat"] == {"completed": 1, "max_iterations": 3, "stop_reason": None}
    (tmp_path / "fail-2").unlink()

    job.launch()
    assert "2/3 iterations (until)" in _status_out(job.run, "--steps")
    assert _row(job.run)["repeat"] == {"completed": 2, "max_iterations": 3, "stop_reason": "until"}

    bundle = load_plan_bundle(job.path, params={"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"})
    rnode = next(n for n in build_viz_model(bundle).nodes if n.label == "refine")
    assert rnode.step is not None and rnode.step.repeat is not None
    assert not ({"pass_key", "fresh_outputs", "decision_output"} & rnode.step.model_dump().keys())

    # B3: tampered output & lowered max_iterations clear contradictory repeat counts.
    orig = (job.run / "decision.json").read_bytes()
    (job.run / "decision.json").write_text('{"done": false, "value": 99}')
    assert _row(job.run)["state"] == "missing" and _row(job.run)["repeat"] == {
        "completed": 0,
        "max_iterations": 3,
        "stop_reason": None,
    }
    (job.run / "decision.json").write_bytes(orig)

    job.path.write_text(job.path.read_text().replace("max_iterations: 3", "max_iterations: 1"))
    assert _row(job.run)["state"] == "stale" and _row(job.run)["repeat"] == {
        "completed": 0,
        "max_iterations": 1,
        "stop_reason": None,
    }

    # C4: symlinked repeat.yaml and FIFO rejected safely by read_repeat_at and status.
    outside, rfile = tmp_path / "outside_repeat.yaml", job.task / "repeat.yaml"
    outside.write_bytes(rfile.read_bytes())
    rfile.unlink()
    rfile.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        read_repeat_at(job.task, root=job.run)
    assert _row(job.run)["repeat"]["completed"] == 0
    rfile.unlink()
    os.mkfifo(rfile)
    with pytest.raises(ValueError, match="regular file"):
        read_repeat_at(job.task, root=job.run)
