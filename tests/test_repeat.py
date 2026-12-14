"""A loop advances on a validated result, independently of launch retries."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from metaproc.cli import app
from metaproc.engine import repeat
from metaproc.engine.dep_state import compute_step_state, infer_dep_states
from metaproc.engine.run_status import scan_step_progress
from metaproc.errors import CLIError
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
