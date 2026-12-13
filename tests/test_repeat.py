"""A loop advances on a validated result, independently of launch retries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from metaproc.cli import app
from metaproc.engine import repeat
from metaproc.io import read_yaml_file
from metaproc.io.state_io import read_attempt_history_at
from metaproc.models.authored import ProcessStep
from metaproc.models.runtime import RepeatRecord
from metaproc.paths import step_task_state_dir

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
import json
from pathlib import Path

def refine(context, step):
    base = Path(context["RUNS_DIR"])
    i = int(context["step.iteration"])
    with (base / "calls").open("a") as fh:
        fh.write(str(i))
    if (base / f"fail-{i}").exists():
        raise ValueError("interrupted")
    done = "false" if (base / "invalid").exists() else i == 2
    (base / "r1" / "decision.json").write_text(json.dumps({"done": done, "value": i}))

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
        return result.output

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


@pytest.mark.parametrize("after", [1, 3])
def test_interrupted_checkpoint_reconciles_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    job = Workflow(tmp_path)
    save = repeat.write_repeat_at

    def interrupted(state_dir: Path, record: RepeatRecord) -> Path:
        if record.completed == after:
            raise OSError("checkpoint interrupted")
        return save(state_dir, record)

    with monkeypatch.context() as patch:
        patch.setattr(repeat, "write_repeat_at", interrupted)
        job.launch(failure=True)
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
    save = repeat.write_repeat_at

    def interrupted(state_dir: Path, record: RepeatRecord) -> Path:
        if record.completed:
            raise OSError("interrupted before checkpoint")
        return save(state_dir, record)

    with monkeypatch.context() as patch:
        patch.setattr(repeat, "write_repeat_at", interrupted)
        job.launch(failure=True)
    (job.run / "decision.json").unlink()
    job.launch()
    assert job.calls == "11P"
