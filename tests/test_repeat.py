"""A loop advances on a validated result, independently of launch retries."""

from __future__ import annotations

import gzip
import json
import os
import shutil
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
        patch.setattr(repeat, "atomic_output_file", interrupt)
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


_REPEAT_AGENT_ADAPTER = "repeat-test-agent"


class _RepeatStubAdapter:
    adapter_type = _REPEAT_AGENT_ADAPTER
    short_name = _REPEAT_AGENT_ADAPTER
    default_model = None
    slot_credential_filename = "credential.txt"
    compatible_fallback_adapters: list[str] = []  # noqa: RUF012

    def build_command(
        self, prompt_file: Path, _merged_config: dict[str, object], _variables: dict[str, str]
    ) -> list[str]:
        return ["true", str(prompt_file)]

    def prepare_env(self, env: dict[str, str], _merged_config: dict[str, object]) -> dict[str, str]:
        return env

    def working_directory(self, _merged_config: dict[str, object]) -> Path | None:
        return None

    def parse_result_event(self, _line: str) -> dict[str, object] | None:
        return None

    def check_auth(self) -> object:
        return object()

    def auth_info(self) -> str:
        return ""

    def validate_config(self, _merged_config: dict[str, object]) -> list[object]:
        return []

    def bootstrap(self, _home: Path) -> None:
        return None


def test_agent_repeat_retries_malformed_until_and_unchanged_preserved_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bad repeat.until JSON and untouched preserve_outputs must trigger agent content retries."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    spec = tmp_path / "agent_repeat.process.md"
    spec.write_text(
        f"""\
---
process:
  name: agent-repeat
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
    retry:
      max_retries: 2
      initial_backoff_s: 0
  steps:
    - id: refine
      mode: agent
      repeat:
        max_iterations: 4
        until: decision
        preserve_outputs: {{draft: drafts}}
      prompt_prefix: "Pass {{{{step.iteration}}}}."
      outputs:
        draft: {{path: "{{{{run.dir}}}}/draft.json", kind: file, format: json}}
        decision: {{path: "{{{{run.dir}}}}/decision.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )

    run_dir = tmp_path / "r1"
    prompts_seen: list[str] = []
    call_index = 0

    async def _fake_launch(cmd: list[str], *_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        nonlocal call_index
        call_index += 1
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"type":"result","status":"success"}\n', encoding="utf-8")
        prompts_seen.append(Path(cmd[1]).read_text(encoding="utf-8"))
        draft = run_dir / "draft.json"
        decision = run_dir / "decision.json"
        draft.parent.mkdir(parents=True, exist_ok=True)

        if call_index == 1:
            # Pass 1 attempt 1: valid JSON but missing required boolean `done`.
            draft.write_text(json.dumps({"v": 1}), encoding="utf-8")
            decision.write_text(json.dumps({"summary": "forgot done"}), encoding="utf-8")
        elif call_index == 2:
            # Pass 1 attempt 2 (retry): fixes `done`, advances to pass 2.
            draft.write_text(json.dumps({"v": 1, "fixed": True}), encoding="utf-8")
            decision.write_text(json.dumps({"done": False}), encoding="utf-8")
        elif call_index == 3:
            # Pass 2 attempt 1: updates decision but forgets to rewrite preserved draft.
            decision.write_text(json.dumps({"done": True}), encoding="utf-8")
        else:
            # Pass 2 attempt 2 (retry): rewrites both draft and decision -> stops early.
            draft.write_text(json.dumps({"v": 2}), encoding="utf-8")
            decision.write_text(json.dumps({"done": True}), encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _fake_launch)

    result = CliRunner().invoke(
        app,
        ["run-process", str(spec), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r1"],
    )
    assert result.exit_code == 0, (result.output, result.exception)
    assert call_index == 4
    # Retry prompts must carry feedback from the repeat validation failures.
    assert "Pass 1." in prompts_seen[0]
    assert "repeat.until" in prompts_seen[1] or "done" in prompts_seen[1]
    assert "Pass 2." in prompts_seen[2]
    assert "Attempt did not update preserved output" in prompts_seen[3]

    task_dir = step_task_state_dir(run_dir, "refine")
    assert read_yaml_file(task_dir / "repeat.yaml")["stop_reason"] == "until"
    assert read_yaml_file(task_dir / "repeat.yaml")["completed"] == 2
    (archived,) = (run_dir / "drafts").glob("*.json")
    assert json.loads(archived.read_text(encoding="utf-8")) == {"v": 1, "fixed": True}
    assert json.loads((run_dir / "draft.json").read_text(encoding="utf-8")) == {"v": 2}


def test_agent_inside_repeated_composite_and_review_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeated composite with a mode:agent writer reuses its draft after a review failure."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    child = tmp_path / "child.process.md"
    child.write_text(
        f"""\
---
process:
  name: agent-pass
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
  steps:
    - id: draft
      mode: agent
      prompt_prefix: "Write draft for pass {{{{step.iteration}}}}."
      outputs:
        draft: {{path: "{{{{run.dir}}}}/../draft.json", kind: file, format: json}}
    - id: review
      mode: code
      needs: [draft]
      handler: "handlers.py:review"
      outputs:
        stop: {{path: "{{{{run.dir}}}}/stop.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )
    parent = tmp_path / "parent.process.md"
    parent.write_text(
        """\
---
process:
  name: agent-composite-repeat
  deps:
    child: {path: ./child.process.md, as: path}
  steps:
    - id: refine
      mode: composite
      uses: deps.child
      repeat:
        max_iterations: 3
        until: stop
        preserve_outputs: {draft: drafts}
      outputs:
        draft: {path: "{{run.dir}}/draft.json", kind: file, format: json}
        stop: {path: "{{run.dir}}/refine/stop.json", kind: file, format: json}
---
""",
        encoding="utf-8",
    )
    (tmp_path / "handlers.py").write_text(
        """\
import json
from pathlib import Path

def review(context, step):
    base = Path(context["RUNS_DIR"])
    if (base / "fail-review").exists():
        raise RuntimeError("review failed")
    draft = json.loads((base / "r1" / "draft.json").read_text(encoding="utf-8"))
    (Path(context["run.dir"]) / "stop.json").write_text(
        json.dumps({"done": draft["pass"] >= 2}), encoding="utf-8"
    )
""",
        encoding="utf-8",
    )

    run_dir = tmp_path / "r1"
    agent_passes: list[str] = []
    log_names: list[str] = []

    async def _fake_launch(cmd: list[str], *_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        prompt = Path(cmd[1]).read_text(encoding="utf-8")
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"type":"result","status":"success"}\n', encoding="utf-8")
        log_names.append(log_path.name)
        pass_num = 1 if "pass 1." in prompt else 2
        agent_passes.append(str(pass_num))
        (run_dir / "draft.json").write_text(json.dumps({"pass": pass_num}), encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _fake_launch)

    fail_review = tmp_path / "fail-review"
    fail_review.touch()
    r1 = CliRunner().invoke(
        app,
        ["run-process", str(parent), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r1"],
    )
    assert r1.exit_code != 0
    assert agent_passes == ["1"]

    fail_review.unlink()
    r2 = CliRunner().invoke(
        app,
        ["run-process", str(parent), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r1"],
    )
    assert r2.exit_code == 0, (r2.output, r2.exception)
    # Pass 1's agent draft was reused; agent only ran once for pass 1 and once for pass 2.
    assert agent_passes == ["1", "2"]
    assert any("-pass1" in name for name in log_names)
    assert any("-pass2" in name for name in log_names)
    assert read_yaml_file(step_task_state_dir(run_dir, "refine") / "repeat.yaml")["completed"] == 2


def test_repeat_respects_max_spend_usd_and_resumes_with_higher_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SpendLedger must stop admitting further repeat passes once --max-spend-usd is reached."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    spec = tmp_path / "spend_repeat.process.md"
    spec.write_text(
        f"""\
---
process:
  name: spend-repeat
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
  steps:
    - id: refine
      mode: agent
      repeat:
        max_iterations: 3
      prompt_prefix: "Pass {{{{step.iteration}}}}."
      outputs:
        decision: {{path: "{{{{run.dir}}}}/decision.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )

    run_dir = tmp_path / "r1"
    passes_run = 0

    async def _fake_launch(*_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        nonlocal passes_run
        passes_run += 1
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # Emit an agent result record with $0.60 list cost on every pass.
        log_path.write_text(
            '{"type":"system","subtype":"init","model":"claude-sonnet-4-5"}\n'
            '{"type":"result","subtype":"success","is_error":false,"total_cost_usd":0.60}\n',
            encoding="utf-8",
        )
        (run_dir / "decision.json").write_text(
            json.dumps({"done": False, "pass": passes_run}), encoding="utf-8"
        )
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _fake_launch)

    # Cap at $0.50: pass 1 runs ($0.60 measured), pass 2 is refused by spend cap.
    r1 = CliRunner().invoke(
        app,
        [
            "run-process",
            str(spec),
            "--var",
            f"RUNS_DIR={tmp_path}",
            "--var",
            "RUN_ID=r1",
            "--max-spend-usd",
            "0.50",
        ],
    )
    assert r1.exit_code != 0
    assert passes_run == 1
    ledger = read_spend_ledger(run_dir)
    assert ledger is not None and ledger.measured_usd >= 0.60
    assert read_yaml_file(step_task_state_dir(run_dir, "refine") / "repeat.yaml")["completed"] == 1
    status = scan_run_status(run_dir, include_system=False, plan=None)
    assert status.dispatch_stops and status.dispatch_stops[0].reason == "spend-cap"
    status_text = CliRunner().invoke(app, ["status", str(run_dir)])
    assert status_text.exit_code == 0, status_text.output
    assert "Status: BUDGET-STOPPED" in status_text.output
    assert (
        "Stopped: step 'refine' is budget-stopped (in-run), 2 iterations not dispatched"
        in status_text.output
    )

    # Raising the cap lets resume complete passes 2 and 3.
    r2 = CliRunner().invoke(
        app,
        [
            "run-process",
            str(spec),
            "--var",
            f"RUNS_DIR={tmp_path}",
            "--var",
            "RUN_ID=r1",
            "--max-spend-usd",
            "5.00",
        ],
    )
    assert r2.exit_code == 0, (r2.output, r2.exception)
    assert passes_run == 3
    assert read_yaml_file(step_task_state_dir(run_dir, "refine") / "repeat.yaml")["completed"] == 3


def test_compressed_preserved_output_keeps_compound_extension(tmp_path: Path) -> None:
    """Archiving a compressed output (e.g. .json.gz) preserves both extensions."""
    job = Workflow(
        tmp_path, "{max_iterations: 3, until: decision, preserve_outputs: {decision: drafts}}"
    )
    (tmp_path / "compress").touch()
    job.launch("--only", "refine")
    assert job.calls == "12"
    (archived,) = (job.run / "drafts").iterdir()
    assert archived.name.endswith(".json.gz")
    payload = json.loads(gzip.decompress(archived.read_bytes()).decode("utf-8"))
    assert payload == {"done": False, "value": 1}


def test_decision_stamp_detects_same_tick_equal_length_in_place_rewrite(tmp_path: Path) -> None:
    """An equal-size in-place rewrite with identical stat fields must be detected by SHA-256."""
    path = tmp_path / "decision.json"
    path.write_text('{"done": false, "v": 1}', encoding="utf-8")
    stat_before = path.stat()
    before = repeat.decision_stamp(path)
    assert before is not None

    # Rewrite in-place with equal byte length and restore mtime/atime.
    with path.open("r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write('{"done": false, "v": 2}')
    os.utime(path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))

    after = repeat.decision_stamp(path)
    assert after is not None and after != before
    assert after[5] != before[5]

    # Even when all 5 POSIX stat fields (dev, ino, size, mtime_ns, ctime_ns) are
    # identical, the SHA-256 field alone distinguishes the equal-length rewrite.
    same_stat_before: repeat.DecisionStamp = (*after[:5], before[5])
    assert same_stat_before[:5] == after[:5]
    assert after != same_stat_before
    assert repeat.repeat_decision(path, same_stat_before) is not None

    # Untouched file (identical stat and digest) must still be rejected.
    with pytest.raises(CLIError, match="Attempt did not update"):
        repeat.repeat_decision(path, after)


def test_preserve_outputs_validates_and_resolves_placeholders(tmp_path: Path) -> None:
    """Unresolved templates in preserve_outputs fail at plan time; valid ones resolve."""
    bad = Workflow(
        tmp_path,
        '{max_iterations: 2, preserve_outputs: {decision: "drafts/{{UNKNOWN_VAR}}"}}',
    )
    output = bad.launch(failure=True)
    assert "UNKNOWN_VAR" in output

    good = Workflow(
        tmp_path,
        '{max_iterations: 2, preserve_outputs: {decision: "drafts/{{RUN_ID}}"}}',
    )
    good.launch()
    assert (good.run / "drafts" / "r1").is_dir()
    assert len(list((good.run / "drafts" / "r1").glob("*.json"))) == 1


def test_repeat_visibility_in_dry_run_status_and_viz(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--dry-run, metaproc status, and StepDetails expose repeat without leaking internal fields."""
    job = Workflow(tmp_path, "{max_iterations: 3, until: decision}")
    dry = job.launch("--dry-run")
    assert "repeat: max 3x, until decision" in dry

    # Interrupt mid-loop before checkpoint commit and inspect status (0/3).
    interrupt_checkpoint(job, monkeypatch, after=1)
    mid = CliRunner().invoke(app, ["status", str(job.run), "--steps"])
    assert mid.exit_code == 0, mid.output
    assert "0/3 iterations" in mid.output

    # Fail pass 2 after pass 1 checkpoints completed=1 and verify mid-loop 1/3 status.
    fail_2 = tmp_path / "fail-2"
    fail_2.touch()
    job.launch(failure=True)
    mid_ckpt = CliRunner().invoke(app, ["status", str(job.run), "--steps"])
    assert mid_ckpt.exit_code == 0, mid_ckpt.output
    assert "1/3 iterations" in mid_ckpt.output
    mid_json = CliRunner().invoke(app, ["status", str(job.run), "--steps", "--format", "json"])
    assert mid_json.exit_code == 0, mid_json.output
    mid_row = next(s for s in json.loads(mid_json.output)["steps"] if s["step_id"] == "refine")
    assert mid_row["repeat"] == {
        "completed": 1,
        "max_iterations": 3,
        "stop_reason": None,
    }
    fail_2.unlink()

    # Complete the loop and verify status text + JSON.
    job.launch()
    done_text = CliRunner().invoke(app, ["status", str(job.run), "--steps"])
    assert done_text.exit_code == 0, done_text.output
    assert "2/3 iterations (until)" in done_text.output

    done_json = CliRunner().invoke(app, ["status", str(job.run), "--steps", "--format", "json"])
    assert done_json.exit_code == 0, done_json.output
    refine_row = next(s for s in json.loads(done_json.output)["steps"] if s["step_id"] == "refine")
    assert refine_row["repeat"] == {
        "completed": 2,
        "max_iterations": 3,
        "stop_reason": "until",
    }

    # Public StepDetails carries `repeat` and does not leak internal composite-pass plumbing.
    bundle = load_plan_bundle(job.path, params={"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"})
    viz = build_viz_model(bundle)
    refine_node = next(n for n in viz.nodes if n.label == "refine")
    assert refine_node.step is not None and refine_node.step.repeat is not None
    dumped = refine_node.step.model_dump()
    assert "pass_key" not in dumped
    assert "fresh_outputs" not in dumped
    assert "decision_output" not in dumped


def test_pre_dispatch_spend_cap_refusal_does_not_start_repeat_duration_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-dispatch spend-cap refusal must not persist repeat.yaml or start max_duration_s."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    spec = tmp_path / "clock_spend.process.md"
    spec.write_text(
        f"""\
---
process:
  name: clock-spend
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
  steps:
    - id: prep
      mode: agent
      prompt_prefix: "Prep."
      outputs:
        seed: {{path: "{{{{run.dir}}}}/seed.json", kind: file, format: json}}
    - id: refine
      mode: agent
      needs: [prep]
      repeat:
        max_iterations: 2
        max_duration_s: 30
        until: decision
      prompt_prefix: "Refine {{{{step.iteration}}}}."
      outputs:
        decision: {{path: "{{{{run.dir}}}}/decision.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )

    run_dir = tmp_path / "r1"
    start = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    now_box = [start]
    monkeypatch.setattr(repeat, "_now", lambda: now_box[0])
    calls: list[str] = []

    async def _fake_launch(cmd: list[str], *_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        prompt = Path(cmd[1]).read_text(encoding="utf-8")
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            '{"type":"system","subtype":"init","model":"claude-sonnet-4-5"}\n'
            '{"type":"result","subtype":"success","is_error":false,"total_cost_usd":0.60}\n',
            encoding="utf-8",
        )
        run_dir.mkdir(parents=True, exist_ok=True)
        if "Prep." in prompt:
            calls.append("prep")
            (run_dir / "seed.json").write_text('{"ok": true}', encoding="utf-8")
        else:
            calls.append("refine")
            (run_dir / "decision.json").write_text('{"done": true}', encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _fake_launch)

    r1 = CliRunner().invoke(
        app,
        [
            "run-process",
            str(spec),
            "--var",
            f"RUNS_DIR={tmp_path}",
            "--var",
            "RUN_ID=r1",
            "--max-spend-usd",
            "0.50",
        ],
    )
    assert r1.exit_code != 0
    assert calls == ["prep"]
    assert not (step_task_state_dir(run_dir, "refine") / "repeat.yaml").exists()
    status1 = scan_run_status(run_dir, include_system=False, plan=None)
    assert status1.dispatch_stops and status1.dispatch_stops[0].phase == "pre-dispatch"

    # Resume well after max_duration_s (60s > 30s) with a higher cap: must start cleanly.
    now_box[0] = start + timedelta(seconds=60)
    r2 = CliRunner().invoke(
        app,
        [
            "run-process",
            str(spec),
            "--var",
            f"RUNS_DIR={tmp_path}",
            "--var",
            "RUN_ID=r1",
            "--max-spend-usd",
            "5.00",
        ],
    )
    assert r2.exit_code == 0, (r2.output, r2.exception)
    assert calls == ["prep", "refine"]
    assert read_yaml_file(step_task_state_dir(run_dir, "refine") / "repeat.yaml")["completed"] == 1


def test_preserve_outputs_enforces_post_expansion_deferred_symlink_and_producer_invariants(
    tmp_path: Path,
) -> None:
    """Post-expansion collisions, '.', '..', '.state'/'.logs', deferred vars, symlinks,
    and invalid repeat_producers must all be refused cleanly."""
    # 1. Duplicate resolved directories fail before Pass 1.
    dup_dir = tmp_path / "dup"
    dup_dir.mkdir()
    dup_spec = dup_dir / "dup.process.md"
    dup_spec.write_text(
        """\
---
process:
  name: dup-preserve
  steps:
    - id: refine
      mode: code
      handler: "handlers.py:refine"
      repeat:
        max_iterations: 2
        preserve_outputs: {a: "drafts/{{DIR_A}}", b: "drafts/{{DIR_B}}"}
      outputs:
        a: {path: "{{run.dir}}/a.json", kind: file, format: json}
        b: {path: "{{run.dir}}/b.json", kind: file, format: json}
---
""",
        encoding="utf-8",
    )
    (dup_dir / "handlers.py").write_text("def refine(ctx, step): raise AssertionError('ran')\n")
    res_dup = CliRunner().invoke(
        app,
        [
            "run-process",
            str(dup_spec),
            "--var",
            f"RUNS_DIR={dup_dir}",
            "--var",
            "RUN_ID=r1",
            "--var",
            "DIR_A=same",
            "--var",
            "DIR_B=same",
        ],
    )
    assert res_dup.exit_code != 0
    assert "distinct directories" in f"{res_dup.output}\n{res_dup.exception}"

    # 2. ".", "../outside", "../.state", ".state", ".logs" fail at plan time before Pass 1.
    for idx, bad_sub in enumerate([".", "../../outside", "../.state", ".state", ".logs"]):
        case_dir = tmp_path / f"bad_{idx}"
        case_dir.mkdir()
        job = Workflow(
            case_dir,
            '{max_iterations: 2, preserve_outputs: {decision: "drafts/{{SUB}}"}}'
            if bad_sub.startswith("..")
            else '{max_iterations: 2, preserve_outputs: {decision: "{{SUB}}"}}',
        )
        out = job.launch("--var", f"SUB={bad_sub}", failure=True)
        assert not (case_dir / "calls").exists(), f"Pass 1 ran for SUB={bad_sub!r}: {out}"

    # 3. Deferred for_each and INTERNAL_DEFERRED placeholders are rejected at plan time.
    def_dir = tmp_path / "deferred"
    def_dir.mkdir()
    (def_dir / "roster.json").write_text('[{"ticker": "AAPL"}]', encoding="utf-8")
    def_spec = def_dir / "def.process.md"
    def_spec.write_text(
        """\
---
process:
  name: deferred-preserve
  deps:
    roster: {path: ./roster.json, as: path}
  steps:
    - id: items
      mode: code
      handler: "handlers.py:item"
      for_each: {over: deps.roster, bind: ticker, bind_fields: [ticker]}
      outputs:
        out: {path: "{{run.dir}}/{{ticker}}.json", kind: file, format: json}
    - id: refine
      mode: code
      handler: "handlers.py:refine"
      repeat:
        max_iterations: 2
        preserve_outputs: {decision: "drafts/{{ticker}}/{{step.prompt_path}}"}
      outputs:
        decision: {path: "{{run.dir}}/decision.json", kind: file, format: json}
---
""",
        encoding="utf-8",
    )
    (def_dir / "handlers.py").write_text("def item(c, s): pass\ndef refine(c, s): pass\n")
    res_def = CliRunner().invoke(
        app,
        ["run-process", str(def_spec), "--var", f"RUNS_DIR={def_dir}", "--var", "RUN_ID=r1"],
    )
    assert res_def.exit_code != 0
    def_msg = f"{res_def.output}\n{res_def.exception}"
    assert "ticker" in def_msg and "step.prompt_path" in def_msg

    # 4. Agent-planted directory symlink run_dir/drafts -> run_dir/.state is refused in _preserve.
    sym_dir = tmp_path / "sym"
    sym_dir.mkdir()
    job_sym = Workflow(sym_dir, "{max_iterations: 3, preserve_outputs: {decision: drafts}}")
    (job_sym.run / ".state").mkdir(parents=True)
    (job_sym.run / "drafts").symlink_to(job_sym.run / ".state")
    out_sym = job_sym.launch("--only", "refine", failure=True)
    assert "symlink" in out_sym.lower() or "Invalid repeat archive path" in out_sym
    assert not list((job_sym.run / ".state").glob("att-*.json"))

    # 5. ResultRecord.repeat_producers validates typed attempt IDs.
    with pytest.raises(ValidationError, match="repeat_producers"):
        ResultRecord(
            run_id="r1",
            step_id="refine",
            state="completed",
            validated=True,
            repeat_producers={"draft": ".."},
        )


def test_repeated_agent_step_with_step_variant_preserves_and_reuses_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repeated mode:agent step using step-level variant and {{run.variant}} outputs
    must preserve archives and satisfy repeat_finished / compute_step_state on resume."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    spec = tmp_path / "variant_repeat.process.md"
    spec.write_text(
        f"""\
---
process:
  name: variant-repeat
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
  steps:
    - id: refine
      mode: agent
      variant: v1
      repeat:
        max_iterations: 3
        until: decision
        preserve_outputs: {{draft: drafts}}
      prompt_prefix: "Pass {{{{step.iteration}}}}."
      outputs:
        draft: {{path: "{{{{run.dir}}}}/{{{{run.variant}}}}/draft.json", kind: file, format: json}}
        decision: {{path: "{{{{run.dir}}}}/{{{{run.variant}}}}/decision.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )

    run_dir = tmp_path / "r1"
    calls = 0

    async def _fake_launch(*_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        nonlocal calls
        calls += 1
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"type":"result","status":"success"}\n', encoding="utf-8")
        vdir = run_dir / "v1"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "draft.json").write_text(json.dumps({"pass": calls}), encoding="utf-8")
        (vdir / "decision.json").write_text(json.dumps({"done": calls >= 2}), encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _fake_launch)

    r1 = CliRunner().invoke(
        app,
        ["run-process", str(spec), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r1"],
    )
    assert r1.exit_code == 0, (r1.output, r1.exception)
    assert calls == 2
    assert len(list((run_dir / "drafts").glob("*.json"))) == 1

    bundle = load_plan_bundle(spec, params={"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"})
    assert compute_step_state(run_dir, bundle.plan, "refine") == StepState.current

    # Resuming must reuse the completed loop without running the agent again.
    r2 = CliRunner().invoke(
        app,
        ["run-process", str(spec), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r1"],
    )
    assert r2.exit_code == 0, (r2.output, r2.exception)
    assert calls == 2


def test_repeat_non_regular_outputs_directory_symlink_and_fifo_refused_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directories, symlinks, and FIFOs at repeat outputs must never raise
    AttemptTerminalConflictError, hang, leave status.yaml running, or exfiltrate host files."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    # 1. Directory planted on Attempt 1 retries cleanly and terminates failed without stuck running.
    spec = tmp_path / "dir_retry.process.md"
    spec.write_text(
        f"""\
---
process:
  name: dir-retry
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
    retry:
      max_retries: 1
      initial_backoff_s: 0
  steps:
    - id: refine
      mode: agent
      repeat:
        max_iterations: 2
        until: decision
        preserve_outputs: {{draft: drafts}}
      prompt_prefix: "Pass {{{{step.iteration}}}}."
      outputs:
        draft: {{path: "{{{{run.dir}}}}/draft.json", kind: file, format: json}}
        decision: {{path: "{{{{run.dir}}}}/decision.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )

    run_dir = tmp_path / "r_dir"
    attempts = 0

    async def _dir_launch(*_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        nonlocal attempts
        attempts += 1
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"type":"result","status":"success"}\n', encoding="utf-8")
        (run_dir / "draft.json").mkdir(parents=True, exist_ok=True)
        (run_dir / "decision.json").write_text('{"done": true}', encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _dir_launch)
    res_dir = CliRunner().invoke(
        app,
        ["run-process", str(spec), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r_dir"],
    )
    assert res_dir.exit_code != 0
    assert attempts == 2
    assert "AttemptTerminalConflictError" not in res_dir.output
    status_rec = read_status_at(step_task_state_dir(run_dir, "refine"))
    assert status_rec is not None and status_rec.state == "failed"

    # 2. Symlink to external file is refused by validation, decision_stamp, and _preserve.
    outside = tmp_path / "outside_secret.txt"
    outside.write_text('{"done": true, "secret": "do-not-copy"}', encoding="utf-8")
    sym_out = tmp_path / "sym_draft.json"
    sym_out.symlink_to(outside)
    val_failures = validate_item_outputs_detailed(
        tmp_path,
        {"draft": IOSpec(path=str(sym_out), kind="file", format="json")},
        variables={},
    )
    assert len(val_failures) == 1 and "symlink" in val_failures[0].message
    with pytest.raises(CLIError, match="symlink"):
        repeat.decision_stamp(sym_out, label="preserved output 'draft'")

    # 3. FIFO is refused immediately without blocking in validation and decision_stamp.
    fifo = tmp_path / "hang.json"
    os.mkfifo(fifo)
    fifo_failures = validate_item_outputs_detailed(
        tmp_path,
        {"decision": IOSpec(path=str(fifo), kind="file", format="json")},
        variables={},
    )
    assert len(fifo_failures) == 1 and "special file" in fifo_failures[0].message
    with pytest.raises(CLIError, match="special file"):
        repeat.decision_stamp(fifo, label="repeat.until output")


def test_preserve_verifies_source_digest_before_publishing_dest(tmp_path: Path) -> None:
    """If source bytes differ from the recorded digest, _preserve must fail without poisoning dest."""
    job = Workflow(
        tmp_path, "{max_iterations: 3, until: decision, preserve_outputs: {decision: drafts}}"
    )
    bundle = load_plan_bundle(job.path, params={"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"})
    target = next(s for s in bundle.plan.steps if s.step_id == "refine")
    job.run.mkdir(parents=True)
    source = job.run / "decision.json"
    original = b'{"done": false, "value": 1}'
    source.write_bytes(original)
    stamp = repeat.decision_stamp(source)
    assert stamp is not None
    expected_digest = stamp[5]
    attempt_id = "att-01abc1234567890abcdef12345"
    result = ResultRecord(
        run_id="r1",
        step_id="refine",
        attempt_id=attempt_id,
        state="completed",
        validated=True,
        repeat_digests={"decision": expected_digest},
    )

    # Externally mutate source before preservation: _preserve fails AND leaves no dest file.
    source.write_bytes(b'{"done": false, "value": 999}')
    dest = job.run / "drafts" / f"{attempt_id}.json"
    with pytest.raises(CLIError, match="Archived output differs"):
        repeat._preserve(target, {"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"}, job.run, result)  # noqa: SLF001
    assert not dest.exists()

    # Restoring source lets preservation succeed cleanly without manual cleanup.
    source.write_bytes(original)
    repeat._preserve(target, {"RUNS_DIR": str(tmp_path), "RUN_ID": "r1"}, job.run, result)  # noqa: SLF001
    assert dest.read_bytes() == original


def test_read_decision_caps_decompressed_size_and_redacts_validation_input(tmp_path: Path) -> None:
    """_read_decision bounds compressed stream reads and omits raw input_value from errors."""
    oversized_payload = (
        b'{"done": false, "pad": "' + (b"a" * (repeat._MAX_DECISION_BYTES + 1024)) + b'"}'
    )  # noqa: SLF001
    gz_path = tmp_path / "bomb.json.gz"
    gz_path.write_bytes(gzip.compress(oversized_payload))
    with pytest.raises(CLIError, match="exceeds maximum decoded size"):
        repeat.repeat_decision(tmp_path / "bomb.json", None)

    zst_path = tmp_path / "zbomb.json.zst"
    zst_path.write_bytes(zstd.compress(oversized_payload))
    with pytest.raises(CLIError, match="exceeds maximum decoded size"):
        repeat.repeat_decision(tmp_path / "zbomb.json", None)

    bad_type = tmp_path / "secret_type.json"
    bad_type.write_text('{"done": "TOP_SECRET_CREDENTIAL_99999"}', encoding="utf-8")
    with pytest.raises(CLIError) as exc_type:
        repeat.repeat_decision(bad_type, None)
    assert "TOP_SECRET_CREDENTIAL_99999" not in str(exc_type.value)

    bad_json = tmp_path / "secret_raw.json"
    bad_json.write_text("RAW_SECRET_PAYLOAD_88888", encoding="utf-8")
    with pytest.raises(CLIError) as exc_raw:
        repeat.repeat_decision(bad_json, None)
    assert "RAW_SECRET_PAYLOAD_88888" not in str(exc_raw.value)


def test_agent_repeat_retry_anchoring_dedup_failure_kinds_and_crash_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify A3 (symmetric anchoring + non-suppression + crash reset), B4 (dedup), and A5 (kinds)."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    # 1. Symmetric A3 trap: Attempt 1 writes valid draft + valid decision, misses notes.md;
    #    Attempt 2 writes ONLY notes.md -> succeeds in 2 attempts.
    spec = tmp_path / "sym_retry.process.md"
    spec.write_text(
        f"""\
---
process:
  name: sym-retry
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
    retry:
      max_retries: 2
      initial_backoff_s: 0
  steps:
    - id: refine
      mode: agent
      repeat:
        max_iterations: 2
        until: decision
        preserve_outputs: {{draft: drafts}}
      prompt_prefix: "Pass {{{{step.iteration}}}}."
      outputs:
        draft: {{path: "{{{{run.dir}}}}/draft.json", kind: file, format: json}}
        decision: {{path: "{{{{run.dir}}}}/decision.json", kind: file, format: json}}
        notes: {{path: "{{{{run.dir}}}}/notes.md", kind: file}}
---
""",
        encoding="utf-8",
    )

    run_dir = tmp_path / "r_sym"
    calls = 0

    async def _sym_launch(*_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        nonlocal calls
        calls += 1
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"type":"result","status":"success"}\n', encoding="utf-8")
        run_dir.mkdir(parents=True, exist_ok=True)
        if calls == 1:
            (run_dir / "draft.json").write_text('{"v": 1}', encoding="utf-8")
            (run_dir / "decision.json").write_text('{"done": true}', encoding="utf-8")
        else:
            # Obeys retry prompt and fixes only the reported missing notes.md.
            (run_dir / "notes.md").write_text("fixed\n", encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _sym_launch)
    res_sym = CliRunner().invoke(
        app,
        ["run-process", str(spec), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r_sym"],
    )
    assert res_sym.exit_code == 0, (res_sym.output, res_sym.exception)
    assert calls == 2

    # 2. Non-suppression + crash-retry baseline reset:
    #    Attempt 1 exits non-zero after writing draft + decision (crash retry must reset baselines);
    #    Attempt 2 writes nothing and exits 0 -> fails freshness on draft + decision + missing notes.
    run_crash = tmp_path / "r_crash"
    crash_calls = 0
    crash_prompts: list[str] = []

    async def _crash_launch(cmd: list[str], *_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        nonlocal crash_calls
        crash_calls += 1
        crash_prompts.append(Path(cmd[1]).read_text(encoding="utf-8"))
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text('{"type":"error"}\n', encoding="utf-8")
        run_crash.mkdir(parents=True, exist_ok=True)
        if crash_calls == 1:
            (run_crash / "draft.json").write_text('{"partial": true}', encoding="utf-8")
            (run_crash / "decision.json").write_text('{"done": true}', encoding="utf-8")
            return _ScalarLaunchResult(exit_code=1, kill_reason=None, admitted_at=None)
        if crash_calls == 2:
            # Does not rewrite draft/decision and misses notes: all three must surface together!
            return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)
        (run_crash / "draft.json").write_text('{"clean": true}', encoding="utf-8")
        (run_crash / "decision.json").write_text('{"done": true}', encoding="utf-8")
        (run_crash / "notes.md").write_text("ok\n", encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _crash_launch)
    res_crash = CliRunner().invoke(
        app,
        ["run-process", str(spec), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r_crash"],
    )
    assert res_crash.exit_code == 0, (res_crash.output, res_crash.exception)
    assert crash_calls == 3
    # Attempt 3 retry prompt must include BOTH notes.md AND repeat freshness failures from Attempt 2.
    assert "notes.md" in crash_prompts[2]
    assert "repeat.fresh_output" in crash_prompts[2]
    assert "repeat.until" in crash_prompts[2]

    # 3. B4 deduplication + A5 semantic/structural/unreadable OutputFailureKind accuracy.
    bundle = load_plan_bundle(spec, params={"RUNS_DIR": str(tmp_path), "RUN_ID": "r_sym"})
    target = next(s for s in bundle.plan.steps if s.step_id == "refine")
    step_vars = repeat.repeat_step_variables(target, {"RUNS_DIR": str(tmp_path), "RUN_ID": "r_sym"})
    dec_path = run_dir / "decision.json"
    draft_path = run_dir / "draft.json"
    dec_stamp = repeat.decision_stamp(dec_path)
    draft_stamp = repeat.decision_stamp(draft_path)
    # Put decision in BOTH before_outputs and before_decision (simulates composite writer / preserved until).
    failures = repeat.validate_repeat_outputs(
        target,
        step_vars,
        before_decision=dec_stamp,
        before_outputs={"draft": (draft_path, draft_stamp), "decision": (dec_path, dec_stamp)},
    )
    assert [f.output for f in failures] == ["draft", "decision"]
    assert failures[0].invariant == "repeat.fresh_output"
    assert failures[0].kind == OutputFailureKind.semantic
    assert failures[1].invariant == "repeat.until"
    assert failures[1].kind == OutputFailureKind.semantic
    # Untouched preserved output (semantic) is NOT disabled by on_invalid: {unreadable: fail}.
    assert (
        classify_output_failures(
            [failures[0]],
            {"draft": IOSpec(path="draft.json", on_invalid={"unreadable": "fail"})},
        )
        == RetryVerdict.RETRY
    )

    # Missing boolean 'done' is classified as structural (retried by default; respects structural: fail).
    dec_path.write_text('{"summary": "no done"}', encoding="utf-8")
    struct_failures = repeat.validate_repeat_outputs(
        target,
        step_vars,
        before_decision=dec_stamp,
        before_outputs={},
    )
    assert len(struct_failures) == 1
    assert struct_failures[0].kind == OutputFailureKind.structural
    assert struct_failures[0].invariant == "repeat.until"
    assert classify_output_failures(struct_failures, target.outputs) == RetryVerdict.RETRY
    assert (
        classify_output_failures(
            struct_failures,
            {"decision": IOSpec(path="decision.json", on_invalid={"structural": "fail"})},
        )
        == RetryVerdict.FAIL
    )

    # Corrupt JSON is classified as unreadable (respects unreadable: fail).
    dec_path.write_text("{not-json", encoding="utf-8")
    unread_failures = repeat.validate_repeat_outputs(
        target,
        step_vars,
        before_decision=dec_stamp,
        before_outputs={},
    )
    assert len(unread_failures) == 1
    assert unread_failures[0].kind == OutputFailureKind.unreadable
    assert (
        classify_output_failures(
            unread_failures,
            {"decision": IOSpec(path="decision.json", on_invalid={"unreadable": "fail"})},
        )
        == RetryVerdict.FAIL
    )


def test_repeat_spend_cap_status_wording_same_cap_resume_and_nested_composite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify A4 (unit-aware status wording, no fabricated not_dispatched=1, singular iteration)
    and B5 (same-cap resume phase=pre-dispatch, nested composite DispatchStopped propagation)."""
    monkeypatch.setitem(ADAPTER_REGISTRY, _REPEAT_AGENT_ADAPTER, _RepeatStubAdapter())

    # 1. Time-bounded scalar repeat (max_iterations=None) + same-cap resume phase.
    time_spec = tmp_path / "time_spend.process.md"
    time_spec.write_text(
        f"""\
---
process:
  name: time-spend
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
  steps:
    - id: refine
      mode: agent
      repeat:
        max_duration_s: 3600
      prompt_prefix: "Pass {{{{step.iteration}}}}."
      outputs:
        decision: {{path: "{{{{run.dir}}}}/decision.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )
    run_time = tmp_path / "r_time"
    time_calls = 0

    async def _time_launch(*_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        nonlocal time_calls
        time_calls += 1
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            '{"type":"system","subtype":"init","model":"claude-sonnet-4-5"}\n'
            '{"type":"result","subtype":"success","is_error":false,"total_cost_usd":0.60}\n',
            encoding="utf-8",
        )
        run_time.mkdir(parents=True, exist_ok=True)
        (run_time / "decision.json").write_text(
            json.dumps({"done": False, "pass": time_calls}), encoding="utf-8"
        )
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr("metaproc.commands.run_process._run_scalar_agent_subprocess", _time_launch)
    r1 = CliRunner().invoke(
        app,
        [
            "run-process",
            str(time_spec),
            "--var",
            f"RUNS_DIR={tmp_path}",
            "--var",
            "RUN_ID=r_time",
            "--max-spend-usd",
            "0.50",
        ],
    )
    assert r1.exit_code != 0
    assert time_calls == 1
    st1 = CliRunner().invoke(app, ["status", str(run_time)])
    assert st1.exit_code == 0, st1.output
    assert "Status: BUDGET-STOPPED" in st1.output
    assert "Stopped: step 'refine' is budget-stopped (in-run)" in st1.output
    assert "items not dispatched" not in st1.output
    assert "1 iteration" in st1.output and "1 iterations" not in st1.output

    # Same-cap resume admits 0 passes -> must report phase="pre-dispatch".
    r1_same = CliRunner().invoke(
        app,
        ["run-process", str(time_spec), "--var", f"RUNS_DIR={tmp_path}", "--var", "RUN_ID=r_time"],
    )
    assert r1_same.exit_code != 0
    assert time_calls == 1
    status_same = scan_run_status(run_time, include_system=False, plan=None)
    assert status_same.dispatch_stops
    assert status_same.dispatch_stops[0].phase == "pre-dispatch"
    assert status_same.dispatch_stops[0].not_dispatched is None

    # 2. Nested composite child hitting spend cap propagates BUDGET-STOPPED to root status.
    child_spec = tmp_path / "nested_child.process.md"
    child_spec.write_text(
        f"""\
---
process:
  name: nested-child
  defaults:
    default_adapter: {_REPEAT_AGENT_ADAPTER}
    adapters:
      {_REPEAT_AGENT_ADAPTER}:
        type: {_REPEAT_AGENT_ADAPTER}
  steps:
    - id: refine
      mode: agent
      repeat:
        max_iterations: 3
      prompt_prefix: "Child pass {{{{step.iteration}}}}."
      outputs:
        decision: {{path: "{{{{run.dir}}}}/decision.json", kind: file, format: json}}
---
""",
        encoding="utf-8",
    )
    parent_spec = tmp_path / "nested_parent.process.md"
    parent_spec.write_text(
        """\
---
process:
  name: nested-parent
  deps:
    child: {path: ./nested_child.process.md, as: path}
  steps:
    - id: stage
      mode: composite
      uses: deps.child
      outputs:
        decision: {path: "{{run.dir}}/stage/decision.json", kind: file, format: json}
---
""",
        encoding="utf-8",
    )
    run_nested = tmp_path / "r_nested"

    async def _nested_launch(*_args: Any, **kwargs: Any) -> _ScalarLaunchResult:
        log_path = Path(kwargs["log_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            '{"type":"system","subtype":"init","model":"claude-sonnet-4-5"}\n'
            '{"type":"result","subtype":"success","is_error":false,"total_cost_usd":0.60}\n',
            encoding="utf-8",
        )
        out_dir = run_nested / "stage"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "decision.json").write_text('{"done": false}', encoding="utf-8")
        return _ScalarLaunchResult(exit_code=0, kill_reason=None, admitted_at=None)

    monkeypatch.setattr(
        "metaproc.commands.run_process._run_scalar_agent_subprocess", _nested_launch
    )
    rn = CliRunner().invoke(
        app,
        [
            "run-process",
            str(parent_spec),
            "--var",
            f"RUNS_DIR={tmp_path}",
            "--var",
            "RUN_ID=r_nested",
            "--max-spend-usd",
            "0.50",
        ],
    )
    assert rn.exit_code != 0
    root_status = scan_run_status(run_nested, include_system=False, plan=None)
    assert root_status.dispatch_stops
    assert root_status.dispatch_stops[0].step_id == "stage/refine"
    assert root_status.dispatch_stops[0].unit == "iterations"
    assert root_status.dispatch_stops[0].not_dispatched == 2
    root_text = CliRunner().invoke(app, ["status", str(run_nested)])
    assert root_text.exit_code == 0, root_text.output
    assert "Status: BUDGET-STOPPED" in root_text.output
    assert (
        "Stopped: step 'stage/refine' is budget-stopped (in-run), 2 iterations not dispatched"
        in root_text.output
    )


def test_repeat_status_summary_validates_hash_outputs_containment_and_type(tmp_path: Path) -> None:
    """Verify B3 (policy edits & tampered outputs do not show impossible/contradictory counts)
    and C4 (contained regular-file bounded repeat.yaml read + closed stop_reason Literal)."""
    # Closed Literal type on RepeatStatusSummary.stop_reason.
    with pytest.raises(ValidationError):
        RepeatStatusSummary.model_validate(
            {"completed": 1, "max_iterations": 2, "stop_reason": "arbitrary"}
        )

    job = Workflow(tmp_path, "{max_iterations: 5, until: decision}")
    job.launch()

    # 1. Tampering with decision.json after stop must not contradict state=missing with (until).
    original_decision = (job.run / "decision.json").read_bytes()
    (job.run / "decision.json").write_text('{"done": false, "value": 99}', encoding="utf-8")
    tampered = CliRunner().invoke(app, ["status", str(job.run), "--steps", "--format", "json"])
    assert tampered.exit_code == 0, tampered.output
    row_tampered = next(s for s in json.loads(tampered.output)["steps"] if s["step_id"] == "refine")
    assert row_tampered["state"] == "missing"
    assert row_tampered["repeat"] == {
        "completed": 0,
        "max_iterations": 5,
        "stop_reason": None,
    }
    (job.run / "decision.json").write_bytes(original_decision)

    # 2. Lowering max_iterations below completed must not report 2/1 iterations (until).
    job.path.write_text(job.path.read_text().replace("max_iterations: 5", "max_iterations: 1"))
    edited = CliRunner().invoke(app, ["status", str(job.run), "--steps", "--format", "json"])
    assert edited.exit_code == 0, edited.output
    row_edited = next(s for s in json.loads(edited.output)["steps"] if s["step_id"] == "refine")
    assert row_edited["state"] == "stale"
    assert row_edited["repeat"] == {
        "completed": 0,
        "max_iterations": 1,
        "stop_reason": None,
    }

    # 3. Symlinked repeat.yaml outside run_dir and FIFO at repeat.yaml are rejected safely.
    outside_repeat = tmp_path / "outside_repeat.yaml"
    repeat_file = job.task / "repeat.yaml"
    outside_repeat.write_bytes(repeat_file.read_bytes())
    repeat_file.unlink()
    repeat_file.symlink_to(outside_repeat)
    with pytest.raises(ValueError, match="symlink"):
        read_repeat_at(job.task, root=job.run)

    # Status degrades safely (0/1 iterations) instead of reading out-of-run symlink.
    sym_status = CliRunner().invoke(app, ["status", str(job.run), "--steps", "--format", "json"])
    assert sym_status.exit_code == 0, sym_status.output
    row_sym = next(s for s in json.loads(sym_status.output)["steps"] if s["step_id"] == "refine")
    assert row_sym["repeat"]["completed"] == 0 and row_sym["repeat"]["stop_reason"] is None

    # FIFO at repeat.yaml does not hang.
    repeat_file.unlink()
    os.mkfifo(repeat_file)
    with pytest.raises(ValueError, match="regular file"):
        read_repeat_at(job.task, root=job.run)
