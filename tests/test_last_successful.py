"""Offline run-process tests for selecting a scalar file across failed attempts."""

from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from metaproc.cli import app
from metaproc.io import read_yaml_file
from metaproc.io.digests import file_sha256
from metaproc.io.state_io import (
    mark_running_at,
    read_attempt_history_at,
    read_result_at,
    read_status_at,
)
from metaproc.paths import ATTEMPTS_SUBDIR, step_task_state_dir

_PROCESS = """\
---
process:
  name: revisions
  steps:
    - id: draft
      mode: code
      handler: handlers.py:draft
      outputs:
        proposal: {path: "{{run.dir}}/draft.txt", kind: file}
    - id: finalize
      mode: code
      handler: handlers.py:finalize
      inputs:
        text: {ref: draft.proposal, select: last_successful}
      outputs:
        report: {path: "{{run.dir}}/report.txt", kind: file}
---
"""

_HANDLERS = """\
from pathlib import Path

def draft(ctx, step):
    value = Path(__file__).with_name("value").read_text()
    Path(step.outputs["proposal"].path).write_text(value)
    if value == "C":
        raise RuntimeError("failed after overwrite")

def finalize(ctx, step):
    source = Path(step.inputs["text"].path)
    with Path(step.outputs["report"].path).open("a") as f:
        f.write(source.read_text())
"""


@pytest.fixture
def process(tmp_path: Path) -> Path:
    (tmp_path / "handlers.py").write_text(_HANDLERS)
    (tmp_path / "revisions.process.md").write_text(_PROCESS)
    return tmp_path / "runs/demo"


def invoke(run: Path, *flags: str) -> Result:
    return CliRunner().invoke(
        app,
        [
            "run-process",
            str(run.parent.parent / "revisions.process.md"),
            "--var",
            f"RUNS_DIR={run.parent}",
            "--var",
            f"RUN_ID={run.name}",
            *flags,
        ],
    )


def draft(run: Path, value: str) -> None:
    (run.parent.parent / "value").write_text(value)
    result = invoke(run, "--only", "draft", "--force")
    if value == "C":
        assert result.exit_code != 0 and "failed after overwrite" in result.output, result.output
    else:
        assert result.exit_code == 0, (result.output, result.exception)


def test_resume_after_overwrite(process: Path) -> None:
    draft(process, "A")
    draft(process, "B")
    draft(process, "C")
    for _ in range(2):
        result = invoke(process, "--only", "finalize")
        assert result.exit_code == 0, (result.output, result.exception)
    assert (process / "report.txt").read_text() == "B"
    assert (process / "draft.txt").read_text() == "C"
    producer = step_task_state_dir(process, "draft")
    status = read_status_at(producer)
    assert status and status.state == "failed"
    attempts = read_attempt_history_at(producer)
    assert len(attempts) == 3
    consumer = read_result_at(step_task_state_dir(process, "finalize"))
    assert consumer and consumer.selected_input
    assert consumer.selected_input.attempt_id == attempts[1].attempt_id
    assert consumer.selected_input.sha256 == file_sha256(process / "report.txt")
    assert list((producer / ATTEMPTS_SUBDIR).glob("*/retained-*")) == [
        process / consumer.selected_input.path
    ]


def test_failed_first_attempt(process: Path) -> None:
    draft(process, "C")
    result = invoke(process, "--only", "finalize", "--force")
    assert result.exit_code != 0
    assert not (process / "report.txt").exists()
    assert read_yaml_file(process / ".state/process-status.yaml")["state"] == "failed"


def test_new_success_replaces_cached_selection(process: Path) -> None:
    draft(process, "A")
    assert invoke(process, "--only", "finalize").exit_code == 0
    draft(process, "B")
    assert invoke(process, "--only", "finalize").exit_code == 0
    assert (process / "report.txt").read_text() == "AB"


@pytest.mark.parametrize("damage", ["missing", "modified", "different producer", "different run"])
def test_reject_unusable_selection_before_reuse(process: Path, damage: str) -> None:
    draft(process, "A")
    assert invoke(process, "--only", "finalize").exit_code == 0
    previous = read_result_at(step_task_state_dir(process, "finalize"))
    assert previous and previous.selected_input
    saved = process / previous.selected_input.path
    if damage == "missing":
        saved.unlink()
    elif damage == "modified":
        saved.write_text("changed")
    elif damage == "different producer":
        spec = process.parent.parent / "revisions.process.md"
        spec.write_text(_PROCESS.replace("draft.txt", "revised.txt"))
    else:
        process = process.rename(process.with_name("another-run"))
    result = invoke(process, "--only", "finalize")
    assert result.exit_code != 0, result.output
    assert (process / "report.txt").read_text() == "A"


def test_interrupted_overwrite(process: Path) -> None:
    draft(process, "A")
    producer = step_task_state_dir(process, "draft")
    result = read_result_at(producer)
    assert result
    mark_running_at(producer, run_id=result.run_id, step_id="draft", item={"step": "draft"})
    (process / "draft.txt").write_text("partial")
    resumed = invoke(process, "--only", "finalize")
    assert resumed.exit_code == 0, (resumed.output, resumed.exception)
    assert (process / "report.txt").read_text() == "A"
    assert read_attempt_history_at(producer)[-1].disposition == "lost"


def test_automatic_retention_allows_late_opt_in(process: Path) -> None:
    spec = process.parent.parent / "revisions.process.md"
    spec.write_text(_PROCESS.replace(", select: last_successful", ""))
    draft(process, "A")
    previous = read_result_at(step_task_state_dir(process, "draft"))
    assert previous and previous.output_sha256 == {"proposal": file_sha256(process / "draft.txt")}
    draft(process, "C")
    assert invoke(process, "--only", "finalize").exit_code != 0
    assert not (process / "report.txt").exists()
    spec.write_text(_PROCESS)
    result = invoke(process, "--only", "finalize")
    assert result.exit_code == 0, (result.output, result.exception)
    assert (process / "report.txt").read_text() == "A"


def test_retain_each_file_without_a_consumer(process: Path) -> None:
    root = process.parent.parent
    spec = root / "revisions.process.md"
    spec.write_text(
        _PROCESS.split("    - id: finalize")[0]
        + """\
        other: {path: "{{run.dir}}/other/draft.txt", kind: file}
        folder: {path: "{{run.dir}}/other", kind: directory}
---
"""
    )
    (root / "handlers.py").write_text(
        _HANDLERS.replace(
            '    if value == "C":',
            '    other = Path(step.outputs["other"].path)\n'
            "    other.parent.mkdir(exist_ok=True)\n"
            "    other.write_text(value.lower())\n"
            '    if value == "C":',
        )
    )
    draft(process, "A")
    draft(process, "B")
    producer = step_task_state_dir(process, "draft")
    record = read_result_at(producer)
    assert record and record.output_sha256 == {
        "proposal": file_sha256(process / "draft.txt"),
        "other": file_sha256(process / "other/draft.txt"),
    }
    saved = (producer / ATTEMPTS_SUBDIR).glob("*/retained-*")
    assert sorted(path.read_text() for path in saved) == ["B", "b"]


@pytest.mark.parametrize("operation", ["copyfile_atomic", "file_sha256"])
def test_failed_retention_preserves_last_success(
    process: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    draft(process, "A")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("retention failed")

    with monkeypatch.context() as patch:
        patch.setattr(f"metaproc.engine.retained_outputs.{operation}", fail)
        (process.parent.parent / "value").write_text("B")
        failed = invoke(process, "--only", "draft", "--force")
        assert failed.exit_code != 0 and "retention failed" in failed.output
    producer = step_task_state_dir(process, "draft")
    assert len(list((producer / ATTEMPTS_SUBDIR).glob("*/retained-*"))) == 1
    assert invoke(process, "--only", "finalize").exit_code == 0
    assert (process / "report.txt").read_text() == "A"


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        ("kind: file", "kind: directory"),
        ("handler: handlers.py:finalize", "command: echo done"),
        ("ref: draft.proposal", "path: draft.txt"),
        ("text: {ref:", "other: {ref: draft.proposal}\n        text: {ref:"),
    ],
)
def test_reject_unsupported_selection(process: Path, original: str, replacement: str) -> None:
    spec = process.parent.parent / "revisions.process.md"
    spec.write_text(_PROCESS.replace(original, replacement))
    result = invoke(process, "--dry-run")
    assert result.exit_code != 0 and "last_successful" in str(result.exception), result.output


def test_live_dependency_cannot_alias_selected_file(process: Path) -> None:
    spec = process.parent.parent / "revisions.process.md"
    spec.write_text(
        _PROCESS.replace(
            "  steps:",
            '  deps:\n    live: {as: path, path: "{{run.dir}}/draft.txt", produced_by: draft.proposal}\n  steps:',
        ).replace("        text:", "        other: {ref: deps.live}\n        text:")
    )
    result = invoke(process, "--dry-run")
    assert result.exit_code != 0 and "cannot mix" in str(result.exception), result.exception


def run_step(process: Path, step: str) -> Result:
    return CliRunner().invoke(
        app,
        [
            "run-step",
            str(process.parent.parent / "revisions.process.md"),
            "--var",
            f"RUNS_DIR={process.parent}",
            "--var",
            f"RUN_ID={process.name}",
            "--step",
            step,
        ],
    )


def test_standalone_producer_also_retains_files(process: Path) -> None:
    (process.parent.parent / "value").write_text("A")
    result = run_step(process, "draft")
    assert result.exit_code == 0, (result.output, result.exception)
    draft(process, "C")
    assert invoke(process, "--only", "finalize").exit_code == 0
    assert (process / "report.txt").read_text() == "A"


def test_standalone_step_cannot_bypass_selection(process: Path) -> None:
    draft(process, "C")
    result = run_step(process, "finalize")
    assert not (process / "report.txt").exists()
    assert result.exit_code != 0 and "--only" in str(result.exception)
