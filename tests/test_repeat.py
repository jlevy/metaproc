"""A loop advances on a validated result, independently of launch retries."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from metaproc.cli import app
from metaproc.engine import repeat
from metaproc.engine.dep_state import compute_step_state, infer_dep_states
from metaproc.engine.run_status import scan_step_progress
from metaproc.io import read_yaml_file
from metaproc.io.state_io import read_attempt_history_at, write_repeat_at
from metaproc.models.authored import ProcessStep
from metaproc.models.plan import ResolvedDep
from metaproc.models.runtime import RepeatRecord, StepState
from metaproc.paths import step_task_state_dir
from metaproc.runtime_projection import scan_task_output_projection
from metaproc.viz_loader import load_plan_bundle_from_run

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
        return result.output or str(result.exception)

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
        {"mode": "composite", "uses": "deps.child"},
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


_HANDOFF = """\
def handoff(context, step):
    base = Path(context["RUNS_DIR"])
    iteration = int(context["step.iteration"])
    receipt = base / f"handoff-{iteration}"
    if receipt.exists():
        assert receipt.read_text() == context["step.attempt_id"]
    receipt.write_text(context["step.attempt_id"])
    assert context["step.deadline"] == "2026-01-01T00:05:00+00:00"
    if (base / "interrupt").exists():
        raise RuntimeError("handoff interrupted")
    return iteration == 2
"""


def handoff_job(root: Path, monkeypatch: pytest.MonkeyPatch) -> Workflow:
    monkeypatch.setattr(repeat, "_now", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    job = Workflow(
        root,
        '{deadline: {path: "{{run.dir}}/window.json", extract: end}, '
        'preserve_outputs: {decision: drafts}, after_each: "handlers.py:handoff"}',
    )
    job.run.mkdir()
    (job.run / "window.json").write_text('{"end":"2026-01-01T00:05:00Z"}')
    (root / "handlers.py").write_text(_HANDLERS + _HANDOFF)
    return job


def test_handoff_retries_without_repeating_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = handoff_job(tmp_path, monkeypatch)
    marker = tmp_path / "interrupt"
    marker.touch()
    job.launch(failure=True)
    assert job.calls == "1"
    job.launch("--only", "publish", failure=True)
    marker.unlink()
    job.launch()
    job.launch()
    assert job.calls == "12P"
    first = (tmp_path / "handoff-1").read_text()
    assert read_yaml_file(job.run / "drafts" / f"{first}.json")["value"] == 1
    assert read_yaml_file(job.run / "final.json")["value"] == 2
    assert read_yaml_file(job.task / "repeat.yaml")["stop_reason"] == "after_each"


def test_deadline_survives_interrupted_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = handoff_job(tmp_path, monkeypatch)
    interrupt_checkpoint(job, monkeypatch, 1)
    assert job.calls == "1"
    (job.run / "window.json").write_text('{"end":"2030-01-01T00:00:00Z"}')
    monkeypatch.setattr(repeat, "_now", lambda: datetime(2026, 1, 1, 0, 5, tzinfo=UTC))
    job.launch()
    assert job.calls == "1P"
    assert read_yaml_file(job.task / "repeat.yaml")["stop_reason"] == "deadline"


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
def test_invalid_handoff_policy(policy: dict[str, object]) -> None:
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
    job = handoff_job(tmp_path, monkeypatch)
    interrupt_checkpoint(job, monkeypatch, 1)
    (job.run / "drafts").mkdir()
    archive = job.run / "drafts" / ((tmp_path / "handoff-1").read_text() + ".json")
    archive.write_text("conflict")
    job.launch(failure=True)
    assert archive.read_text() == "conflict"
    assert job.calls == "1"


def test_invalid_handler_result_cannot_release_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = handoff_job(tmp_path, monkeypatch)
    (tmp_path / "handlers.py").write_text(
        _HANDLERS + _HANDOFF.replace("return iteration == 2", "return 'false'")
    )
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


def test_handoff_cannot_reverse_the_validated_stop_signal(tmp_path: Path) -> None:
    job = Workflow(
        tmp_path, '{max_iterations: 3, until: decision, after_each: "handlers.py:handoff"}'
    )
    (tmp_path / "handlers.py").write_text(
        _HANDLERS
        + """
def handoff(context, step):
    marker = Path(context["RUNS_DIR"]) / "changed"
    if context["step.iteration"] == "2" and not marker.exists():
        marker.touch()
        (Path(context["RUNS_DIR"]) / "r1" / "decision.json").write_text('{"done": false}')
    return False
"""
    )
    job.launch(failure=True)
    assert job.calls == "12"
    assert not (job.run / "final.json").exists()
    job.launch("--only", "publish", failure=True)
    job.launch()
    assert job.calls == "122P"


def test_false_repeat_condition_runs_one_pass_without_a_deadline(tmp_path: Path) -> None:
    job = Workflow(
        tmp_path,
        '{condition: "RUN_ID == other", deadline: "2000-01-01T00:00:00Z", '
        'preserve_outputs: {decision: drafts}, after_each: "handlers.py:record"}',
    )
    (tmp_path / "handlers.py").write_text(
        _HANDLERS
        + """
def record(context, step):
    assert "step.deadline" not in context
    (Path(context["RUNS_DIR"]) / "recorded").write_text(context["step.attempt_id"])
    return False
"""
    )
    job.launch()
    job.launch()
    assert job.calls == "1P"
    result = read_yaml_file(job.task / "result.yaml")
    assert result["attempt_id"] == (tmp_path / "recorded").read_text()
    assert result["repeat_digests"]["decision"]


def test_repeat_condition_selects_iterations(tmp_path: Path) -> None:
    job = Workflow(tmp_path, '{condition: "RUN_ID == r1", max_iterations: 2}')
    job.launch()
    assert job.calls == "12P"


def test_unknown_condition_variable_cannot_bypass_deadline(tmp_path: Path) -> None:
    job = Workflow(tmp_path, '{condition: "TYPO == r1", deadline: "2000-01-01T00:00:00Z"}')
    assert "unknown repeat.condition variable 'TYPO'" in job.launch(failure=True)
    assert not (tmp_path / "calls").exists()
