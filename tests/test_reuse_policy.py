"""Comprehensive tests for 2-value ``reuse_policy`` and scalar ``mode: code`` ``item_inputs``."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from pydantic import ValidationError as PydanticValidationError
from typer.testing import CliRunner

from metaproc.cli import app, get_output
from metaproc.commands.run_process import _execute_manual_step
from metaproc.engine.dep_state import fingerprint_step
from metaproc.errors import ValidationError as MetaprocValidationError
from metaproc.io.state_io import (
    mark_completed_at,
    mark_failed_at,
    mark_running_at,
    read_manual_ack_at,
    read_result_at,
    read_status_at,
    write_manual_ack_at,
    write_result_at,
)
from metaproc.models.authored import ForEach, ProcessDefaults, ProcessStep
from metaproc.models.plan import ResolvedStep
from metaproc.models.runtime import ManualAckRecord, ResultRecord
from metaproc.models.viz import DefaultsBlock, StepDetails
from metaproc.paths import MANUAL_ACK_FILE, STATE_DIR, TASKS_SUBDIR, step_task_state_dir


def _write_process(path: Path, frontmatter: str, body: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{textwrap.dedent(frontmatter).strip()}\n---\n{body}", encoding="utf-8")
    return path


def _run_cli(args: list[str]) -> tuple[int, str, BaseException | None]:
    runner = CliRunner()
    result = runner.invoke(app, args)
    return result.exit_code, result.output, result.exception


def _assert_validation_refusal(
    args: list[str],
    *,
    expected_substrings: tuple[str, ...],
    forbidden_substrings: tuple[str, ...] = (),
) -> None:
    code, out, exc = _run_cli(args)
    assert code != 0, f"expected refusal, got exit 0: {out}"
    assert isinstance(exc, MetaprocValidationError), f"expected ValidationError, got {exc!r}\n{out}"
    assert exc.exit_code == 2
    message = str(exc)
    for snippet in expected_substrings:
        assert snippet in message, f"missing {snippet!r} in {message!r}"
    for snippet in forbidden_substrings:
        assert snippet not in message, f"unexpected {snippet!r} in {message!r}"


# ── Schema & contract validation ─────────────────────────────────


def test_reuse_policy_schema_accepts_two_values_and_retires_exact_inputs() -> None:
    assert ProcessDefaults().reuse_policy == "validated_outputs"
    assert (
        ProcessStep(
            id="s1", mode="code", command="echo ok", reuse_policy="validated_outputs"
        ).reuse_policy
        == "validated_outputs"
    )
    assert ProcessStep(
        id="s1", mode="code", command="echo ok", reuse_policy="never"
    ).reuse_policy == ("never")
    assert ProcessStep(id="s1", mode="agent", reuse_policy="never").reuse_policy == "never"
    assert ProcessStep(id="s1", mode="manual", reuse_policy="never").reuse_policy == "never"

    with pytest.raises(PydanticValidationError, match="exact_inputs.*retired"):
        ProcessStep.model_validate(
            {"id": "s1", "mode": "code", "command": "echo ok", "reuse_policy": "exact_inputs"}
        )

    with pytest.raises(PydanticValidationError, match="exact_inputs.*retired"):
        ProcessDefaults.model_validate({"reuse_policy": "exact_inputs"})

    with pytest.raises(PydanticValidationError, match=r"defaults\.reuse_policy cannot be 'never'"):
        ProcessDefaults.model_validate({"reuse_policy": "never"})

    for bad in ("always", "trust_state", "none"):
        with pytest.raises(PydanticValidationError):
            ProcessStep.model_validate(
                {"id": "s1", "mode": "code", "command": "echo ok", "reuse_policy": bad}
            )
        with pytest.raises(PydanticValidationError):
            ResolvedStep.model_validate({"step_id": "s1", "mode": "code", "reuse_policy": bad})
        with pytest.raises(PydanticValidationError):
            DefaultsBlock.model_validate({"reuse_policy": bad})
        with pytest.raises(PydanticValidationError):
            StepDetails.model_validate(
                {
                    "step_id": "s1",
                    "mode": "code",
                    "process_schema_token": "metaproc:Process/0.1",
                    "source_path": "p.process.md",
                    "reuse_policy": bad,
                }
            )
    with pytest.raises(PydanticValidationError):
        DefaultsBlock.model_validate({"reuse_policy": "never"})


def test_reuse_policy_never_rejected_on_for_each_and_composite() -> None:
    with pytest.raises(PydanticValidationError, match="requires a scalar step"):
        ProcessStep(
            id="mapped",
            mode="code",
            command="echo ok",
            reuse_policy="never",
            for_each=ForEach(over="roster", bind="item"),
        )

    with pytest.raises(PydanticValidationError, match="applies to leaf steps"):
        ProcessStep(
            id="sub",
            mode="composite",
            uses="deps.child",
            reuse_policy="never",
        )


def test_validated_outputs_fingerprint_stability() -> None:
    step = ResolvedStep(
        step_id="work",
        mode="code",
        command="echo ok",
        reuse_policy="validated_outputs",
    )
    assert fingerprint_step(step) == fingerprint_step(
        ResolvedStep.model_validate(step.model_dump(by_alias=True))
    )


# ── Scalar reuse_policy: never (code, agent, dry-run, override, --from) ───


def test_never_scalar_code_reruns_while_sibling_reuses_and_override_wins(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    count_file = tmp_path / "counts.json"
    spec_path = _write_process(
        tmp_path / "proc.process.md",
        f"""\
        process:
          name: never-scalar-code
          steps:
            - id: stamp
              mode: code
              reuse_policy: never
              command: |
                {sys.executable} -c "
                import json, pathlib
                p = pathlib.Path({str(count_file)!r})
                d = json.loads(p.read_text()) if p.exists() else {{}}
                d['stamp'] = d.get('stamp', 0) + 1
                p.write_text(json.dumps(d))
                out = pathlib.Path('{{{{run.dir}}}}/stamp.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(str(d['stamp']))
                "
              outputs:
                stamp:
                  path: "{{{{run.dir}}}}/stamp.txt"
            - id: stable
              mode: code
              needs: [stamp]
              command: |
                {sys.executable} -c "
                import json, pathlib
                p = pathlib.Path({str(count_file)!r})
                d = json.loads(p.read_text()) if p.exists() else {{}}
                d['stable'] = d.get('stable', 0) + 1
                p.write_text(json.dumps(d))
                out = pathlib.Path('{{{{run.dir}}}}/stable.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text('ok')
                "
              outputs:
                out:
                  path: "{{{{run.dir}}}}/stable.txt"
        """,
    )
    base_args = [
        "run-process",
        str(spec_path),
        "--var",
        f"RUNS_DIR={runs_dir}",
        "--var",
        "RUN_ID=r1",
    ]

    # Dry-run surfaces reuse: never
    code, out, exc = _run_cli([*base_args, "--dry-run"])
    assert code == 0, f"{exc!r}\n{out}"
    assert "stamp (code, reuse: never)" in out

    # Launch 1: both run
    code, out, exc = _run_cli(base_args)
    assert code == 0, f"{exc!r}\n{out}"
    assert json.loads(count_file.read_text()) == {"stamp": 1, "stable": 1}

    # Launch 2: stamp re-runs; stable is reused (stamp does not blindly cascade)
    code, out, exc = _run_cli(base_args)
    assert code == 0, f"{exc!r}\n{out}"
    assert "Step 'stamp': completed earlier; reuse_policy never — running again" in out
    assert json.loads(count_file.read_text()) == {"stamp": 2, "stable": 1}

    # --from stable without --force: _verify_ancestors treats completed 'stamp' as satisfied
    code, out, exc = _run_cli([*base_args, "--from", "stable"])
    assert code == 0, f"{exc!r}\n{out}"
    assert json.loads(count_file.read_text()) == {"stamp": 2, "stable": 1}

    # Explicit operator override beats reuse_policy: never on bare resume
    code, out, exc = _run_cli(
        [
            "override",
            "r1",
            "stamp",
            "--process",
            str(spec_path),
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--satisfied",
            "--note",
            "keep existing stamp",
        ]
    )
    assert code == 0, f"{exc!r}\n{out}"
    code, out, exc = _run_cli(base_args)
    assert code == 0, f"{exc!r}\n{out}"
    assert "satisfied via override" in out
    assert json.loads(count_file.read_text()) == {"stamp": 2, "stable": 1}

    # --force still overrides the operator override
    code, out, exc = _run_cli([*base_args, "--only", "stamp", "--force"])
    assert code == 0, f"{exc!r}\n{out}"
    assert json.loads(count_file.read_text()) == {"stamp": 3, "stable": 1}


def test_never_scalar_agent_reruns_on_resume(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    spec_path = _write_process(
        tmp_path / "agent-never.process.md",
        """\
        process:
          name: agent-never
          steps:
            - id: refresh
              mode: agent
              reuse_policy: never
              prompt_prefix: "Refresh summary."
              outputs:
                summary:
                  path: "{{run.dir}}/summary.txt"
        """,
    )
    calls = 0

    async def fake_execute_agent(**kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        run_dir = kwargs["run_dir"]
        target = kwargs["target"]
        assert isinstance(run_dir, Path)
        assert isinstance(target, ResolvedStep)
        out_file = run_dir / "summary.txt"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(f"call-{calls}", encoding="utf-8")

        state_dir = step_task_state_dir(run_dir, target.step_id)
        state_dir.mkdir(parents=True, exist_ok=True)
        running = mark_running_at(
            state_dir,
            run_id="agent-never/r1",
            step_id=target.step_id,
            item={"step": target.step_id},
        )
        completed = mark_completed_at(state_dir, running_record=running)
        write_result_at(
            state_dir,
            ResultRecord(
                run_id="agent-never/r1",
                step_id=target.step_id,
                attempt_id=completed.attempt_id,
                state="completed",
                validated=True,
                outputs={"summary": str(out_file)},
                published_at=completed.completed_at or "2026-12-29T00:00:00",
                step_hash=fingerprint_step(target),
            ),
        )
        return True

    args = ["run-process", str(spec_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
    with (
        patch("metaproc.commands.run_process._preflight_plan_adapters", return_value=[]),
        patch("metaproc.commands.run_process._execute_agent_step", side_effect=fake_execute_agent),
    ):
        code1, out1, exc1 = _run_cli(args)
        assert code1 == 0, f"{exc1!r}\n{out1}"
        assert calls == 1

        code2, out2, exc2 = _run_cli(args)
        assert code2 == 0, f"{exc2!r}\n{out2}"
        assert "completed earlier; reuse_policy never — running again" in out2
        assert calls == 2


# ── Manual step + reuse_policy: never (C1: rotates stale ack) ────


def test_never_manual_step_rotates_prior_ack_and_waits_for_fresh_approval(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    out = get_output()
    step_def = ProcessStep(id="approve", mode="manual", reuse_policy="never")
    target = ResolvedStep(step_id="approve", mode="manual", reuse_policy="never")
    state_dir = step_task_state_dir(run_dir, "approve")
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float) -> None:
        await real_sleep(0)

    # Launch 1: alice acknowledges
    async def run_first() -> bool:
        async def writer() -> None:
            await real_sleep(0)
            state_dir.mkdir(parents=True, exist_ok=True)
            write_manual_ack_at(
                state_dir,
                ManualAckRecord(
                    run_id="manual-never/r1",
                    step_id="approve",
                    operator="alice",
                    acknowledged_at="2026-12-29T01:00:00",
                ),
            )

        task = asyncio.create_task(writer())
        with patch("metaproc.commands.run_process.asyncio.sleep", side_effect=fast_sleep):
            ok = await _execute_manual_step(
                step_def=step_def,
                target=target,
                variables={"RUN_ID": "r1"},
                process_path=tmp_path / "m.process.md",
                run_dir=run_dir,
                run_id="manual-never/r1",
                out=out,
            )
        await task
        return ok

    assert asyncio.run(run_first()) is True
    first_status = read_status_at(state_dir)
    assert first_status is not None
    assert first_status.state == "completed"

    # Launch 2: must rotate alice's ack aside and wait for bob's fresh ack
    saw_waiting = False

    async def run_second() -> bool:
        async def writer() -> None:
            nonlocal saw_waiting
            for _ in range(20):
                if (state_dir / "manual-ack.yaml.stale").exists() and not (
                    state_dir / MANUAL_ACK_FILE
                ).exists():
                    saw_waiting = True
                    break
                await real_sleep(0)
            write_manual_ack_at(
                state_dir,
                ManualAckRecord(
                    run_id="manual-never/r1",
                    step_id="approve",
                    operator="bob",
                    acknowledged_at="2026-12-29T02:00:00",
                ),
            )

        task = asyncio.create_task(writer())
        with patch("metaproc.commands.run_process.asyncio.sleep", side_effect=fast_sleep):
            ok = await _execute_manual_step(
                step_def=step_def,
                target=target,
                variables={"RUN_ID": "r1"},
                process_path=tmp_path / "m.process.md",
                run_dir=run_dir,
                run_id="manual-never/r1",
                out=out,
            )
        await task
        return ok

    assert asyncio.run(run_second()) is True
    assert saw_waiting is True
    stale_ack = yaml.safe_load((state_dir / "manual-ack.yaml.stale").read_text())
    assert stale_ack["operator"] == "alice"
    current_ack = read_manual_ack_at(state_dir)
    assert current_ack is not None
    assert current_ack.operator == "bob"


def test_never_manual_step_preserves_ack_when_previous_attempt_did_not_complete(
    tmp_path: Path,
) -> None:
    """If the orchestrator crashed while waiting, a pending ack written while failed is kept."""
    run_dir = tmp_path / "run"
    state_dir = step_task_state_dir(run_dir, "approve")
    state_dir.mkdir(parents=True)
    running = mark_running_at(
        state_dir, run_id="manual-never/r1", step_id="approve", item={"step": "approve"}
    )
    mark_failed_at(state_dir, error="interrupted", running_record=running)
    write_manual_ack_at(
        state_dir,
        ManualAckRecord(
            run_id="manual-never/r1",
            step_id="approve",
            operator="carol",
            acknowledged_at="2026-12-29T03:00:00",
        ),
    )

    step_def = ProcessStep(id="approve", mode="manual", reuse_policy="never")
    target = ResolvedStep(step_id="approve", mode="manual", reuse_policy="never")
    ok = asyncio.run(
        _execute_manual_step(
            step_def=step_def,
            target=target,
            variables={"RUN_ID": "r1"},
            process_path=tmp_path / "m.process.md",
            run_dir=run_dir,
            run_id="manual-never/r1",
            out=get_output(),
        )
    )
    assert ok is True
    assert not (state_dir / "manual-ack.yaml.stale").exists()
    ack = read_manual_ack_at(state_dir)
    assert ack is not None
    assert ack.operator == "carol"


# ── Scalar composite with never child leaf ───────────────────────


def test_scalar_composite_reruns_never_child_and_reuses_sibling_child(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    count_file = tmp_path / "child-counts.json"
    _write_process(
        tmp_path / "child.process.md",
        f"""\
        process:
          name: child
          steps:
            - id: fixed
              mode: code
              command: |
                {sys.executable} -c "
                import json, pathlib
                p = pathlib.Path({str(count_file)!r})
                d = json.loads(p.read_text()) if p.exists() else {{}}
                d['fixed'] = d.get('fixed', 0) + 1
                p.write_text(json.dumps(d))
                out = pathlib.Path('{{{{run.dir}}}}/fixed.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text('fixed')
                "
              outputs:
                fixed:
                  path: "{{{{run.dir}}}}/fixed.txt"
            - id: fresh
              mode: code
              reuse_policy: never
              needs: [fixed]
              command: |
                {sys.executable} -c "
                import json, pathlib
                p = pathlib.Path({str(count_file)!r})
                d = json.loads(p.read_text()) if p.exists() else {{}}
                d['fresh'] = d.get('fresh', 0) + 1
                p.write_text(json.dumps(d))
                out = pathlib.Path('{{{{run.dir}}}}/fresh.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(str(d['fresh']))
                "
              outputs:
                fresh:
                  path: "{{{{run.dir}}}}/fresh.txt"
        """,
    )
    root_path = _write_process(
        tmp_path / "root.process.md",
        """\
        process:
          name: root
          deps:
            child_spec:
              path: ./child.process.md
              as: path
          steps:
            - id: sub
              mode: composite
              uses: deps.child_spec
        """,
    )
    args = ["run-process", str(root_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"
    assert json.loads(count_file.read_text()) == {"fixed": 1, "fresh": 1}

    code2, out2, exc2 = _run_cli(args)
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert json.loads(count_file.read_text()) == {"fixed": 1, "fresh": 2}


# ── Repeat + reuse_policy: never ─────────────────────────────────


def test_repeat_with_never_restarts_completed_loop_and_resumes_incomplete_loop(
    tmp_path: Path,
) -> None:
    runs_dir = tmp_path / "runs"
    log_file = tmp_path / "repeat-log.txt"
    fail_flag = tmp_path / "fail-iter2"
    fail_flag.write_text("fail", encoding="utf-8")

    spec_path = _write_process(
        tmp_path / "repeat-never.process.md",
        f"""\
        process:
          name: repeat-never
          steps:
            - id: loop
              mode: code
              reuse_policy: never
              repeat:
                max_iterations: 2
              command: |
                {sys.executable} -c "
                import pathlib, sys
                log = pathlib.Path({str(log_file)!r})
                lines = log.read_text().splitlines() if log.exists() else []
                call_num = len(lines) + 1
                lines.append(f'call-{{call_num}}')
                log.write_text('\\n'.join(lines) + '\\n')
                flag = pathlib.Path({str(fail_flag)!r})
                if call_num == 2 and flag.exists():
                    flag.unlink()
                    sys.exit(1)
                out = pathlib.Path('{{{{run.dir}}}}/loop.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(f'done-{{call_num}}')
                "
              outputs:
                out:
                  path: "{{{{run.dir}}}}/loop.txt"
        """,
    )
    args = ["run-process", str(spec_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]

    # Launch 1: iteration 1 succeeds (call-1), iteration 2 fails (call-2) -> loop incomplete
    code1, _, _ = _run_cli(args)
    assert code1 != 0
    assert log_file.read_text().splitlines() == ["call-1", "call-2"]

    # Launch 2: incomplete loop resumes at iteration 2 (only 1 more call, not 2!)
    code2, out2, exc2 = _run_cli(args)
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert log_file.read_text().splitlines() == ["call-1", "call-2", "call-3"]

    # Launch 3: completed loop restarts cleanly from iteration 1 (runs 2 full iterations!)
    code3, out3, exc3 = _run_cli(args)
    assert code3 == 0, f"{exc3!r}\n{out3}"
    assert "completed earlier; reuse_policy never — running again" in out3
    assert log_file.read_text().splitlines() == ["call-1", "call-2", "call-3", "call-4", "call-5"]


# ── Upstream never + scalar mode:code automatic item_inputs ──────


def test_never_producer_composes_with_scalar_code_item_inputs(tmp_path: Path) -> None:
    """Downstream scalar code steps reuse when bytes match and re-run + cascade when bytes change."""
    runs_dir = tmp_path / "runs"
    source_payload = tmp_path / "live-api.txt"
    source_payload.write_text("v1", encoding="utf-8")
    counts = tmp_path / "counts.json"

    spec_path = _write_process(
        tmp_path / "compose.process.md",
        f"""\
        process:
          name: compose-never-code-inputs
          steps:
            - id: fetch
              mode: code
              reuse_policy: never
              command: |
                {sys.executable} -c "
                import json, pathlib
                c = pathlib.Path({str(counts)!r})
                d = json.loads(c.read_text()) if c.exists() else {{}}
                d['fetch'] = d.get('fetch', 0) + 1
                c.write_text(json.dumps(d))
                out = pathlib.Path('{{{{run.dir}}}}/snapshot.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(pathlib.Path({str(source_payload)!r}).read_text())
                "
              outputs:
                snapshot:
                  path: "{{{{run.dir}}}}/snapshot.txt"
            - id: transform
              mode: code
              needs: [fetch]
              inputs:
                snapshot:
                  ref: fetch.snapshot
              command: |
                {sys.executable} -c "
                import json, pathlib
                c = pathlib.Path({str(counts)!r})
                d = json.loads(c.read_text()) if c.exists() else {{}}
                d['transform'] = d.get('transform', 0) + 1
                c.write_text(json.dumps(d))
                val = pathlib.Path('{{{{run.dir}}}}/snapshot.txt').read_text()
                out = pathlib.Path('{{{{run.dir}}}}/table.txt')
                out.write_text(val.upper())
                "
              outputs:
                table:
                  path: "{{{{run.dir}}}}/table.txt"
            - id: sink
              mode: code
              needs: [transform]
              command: |
                {sys.executable} -c "
                import json, pathlib
                c = pathlib.Path({str(counts)!r})
                d = json.loads(c.read_text()) if c.exists() else {{}}
                d['sink'] = d.get('sink', 0) + 1
                c.write_text(json.dumps(d))
                out = pathlib.Path('{{{{run.dir}}}}/final.txt')
                out.write_text(pathlib.Path('{{{{run.dir}}}}/table.txt').read_text())
                "
              outputs:
                final:
                  path: "{{{{run.dir}}}}/final.txt"
        """,
    )
    args = ["run-process", str(spec_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]

    # Launch 1: all three run; transform records item_inputs
    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"
    assert json.loads(counts.read_text()) == {"fetch": 1, "transform": 1, "sink": 1}
    transform_result = read_result_at(step_task_state_dir(runs_dir / "r1", "transform"))
    assert transform_result is not None
    assert transform_result.item_inputs is not None
    assert "snapshot" in transform_result.item_inputs.inputs

    # Launch 2: live API returns identical bytes ('v1') -> fetch runs; transform & sink skip!
    code2, out2, exc2 = _run_cli(args)
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert json.loads(counts.read_text()) == {"fetch": 2, "transform": 1, "sink": 1}

    # Launch 3: live API changes to 'v2' -> fetch runs, transform detects input change & cascades to sink!
    source_payload.write_text("v2", encoding="utf-8")
    code3, out3, exc3 = _run_cli(args)
    assert code3 == 0, f"{exc3!r}\n{out3}"
    assert "input 'snapshot' changed since it completed; re-running" in out3
    assert json.loads(counts.read_text()) == {"fetch": 3, "transform": 2, "sink": 2}
    assert (runs_dir / "r1" / "final.txt").read_text() == "V2"


def test_scalar_code_legacy_completion_without_item_inputs_stays_reused(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    inp = tmp_path / "data.txt"
    inp.write_text("v1", encoding="utf-8")
    count_file = tmp_path / "count.txt"
    spec_path = _write_process(
        tmp_path / "legacy.process.md",
        f"""\
        process:
          name: legacy-scalar-code
          steps:
            - id: work
              mode: code
              inputs:
                data:
                  path: {str(inp)!r}
              command: |
                {sys.executable} -c "
                import pathlib
                c = pathlib.Path({str(count_file)!r})
                n = int(c.read_text()) + 1 if c.exists() else 1
                c.write_text(str(n))
                out = pathlib.Path('{{{{run.dir}}}}/out.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text('ok')
                "
              outputs:
                out:
                  path: "{{{{run.dir}}}}/out.txt"
        """,
    )
    args = ["run-process", str(spec_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"
    assert count_file.read_text() == "1"

    # Simulate a pre-v0.8.1 result.yaml lacking item_inputs
    state_dir = step_task_state_dir(runs_dir / "r1", "work")
    prior = read_result_at(state_dir)
    assert prior is not None
    write_result_at(state_dir, prior.model_copy(update={"item_inputs": None}))

    # Even if input file edits, legacy completion keeps its reuse until re-run
    inp.write_text("v2", encoding="utf-8")
    code2, out2, exc2 = _run_cli(args)
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert count_file.read_text() == "1"


def test_scalar_code_inplace_output_input_does_not_self_invalidate(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    count_file = tmp_path / "count.txt"
    shared = tmp_path / "shared.txt"
    shared.write_text("seed", encoding="utf-8")
    spec_path = _write_process(
        tmp_path / "inplace.process.md",
        f"""\
        process:
          name: inplace-code
          steps:
            - id: mutate
              mode: code
              inputs:
                shared:
                  path: {str(shared)!r}
              outputs:
                shared:
                  path: {str(shared)!r}
              command: |
                {sys.executable} -c "
                import pathlib
                c = pathlib.Path({str(count_file)!r})
                n = int(c.read_text()) + 1 if c.exists() else 1
                c.write_text(str(n))
                p = pathlib.Path({str(shared)!r})
                p.write_text(p.read_text() + '-mutated')
                "
        """,
    )
    args = ["run-process", str(spec_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"
    assert count_file.read_text() == "1"

    # Second launch must NOT self-invalidate even though mutate modified shared.txt in place
    code2, out2, exc2 = _run_cli(args)
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert count_file.read_text() == "1"


# ── Mapped-composite child never, cycles, unreadable child, produced_by ───


def test_mapped_composite_nested_never_child_refused_with_root_from_remedy(tmp_path: Path) -> None:
    """C3: refusal remedy names root step '--from outer --force', not nested 'wrap'."""
    runs_dir = tmp_path / "runs"
    roster = tmp_path / "roster.md"
    roster.write_text(
        "---\nprogress:\n  schema: metaproc:ProgressSpec/0.1\n  process: mid\n"
        "  items:\n    - key: a\n---\n",
        encoding="utf-8",
    )

    _write_process(
        tmp_path / "leaf.process.md",
        """\
        process:
          name: leaf
          steps:
            - id: tick
              mode: code
              reuse_policy: never
              command: "echo ok"
        """,
    )
    _write_process(
        tmp_path / "mid.process.md",
        f"""\
        process:
          name: mid
          deps:
            roster:
              path: {str(roster)!r}
              as: path
            leaf_spec:
              path: ./leaf.process.md
              as: path
          steps:
            - id: wrap
              mode: composite
              uses: deps.leaf_spec
              for_each:
                over: deps.roster
                bind: key
                bind_fields: [key]
                key: "{{{{key}}}}"
        """,
    )
    root_path = _write_process(
        tmp_path / "root.process.md",
        """\
        process:
          name: root
          deps:
            mid_spec:
              path: ./mid.process.md
              as: path
          steps:
            - id: outer
              mode: composite
              uses: deps.mid_spec
        """,
    )
    args = ["run-process", str(root_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]

    for extra in ([], ["--dry-run"]):
        _assert_validation_refusal(
            [*args, *extra],
            expected_substrings=("mapped composite step 'wrap'", "--from outer --force"),
            forbidden_substrings=("--from wrap --force",),
        )
        assert not runs_dir.exists()

    # Verify real CLI exits 2 with no traceback
    proc = subprocess.run(
        [sys.executable, "-m", "metaproc", *args, "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "Traceback" not in proc.stderr
    assert "--from outer --force" in proc.stderr
    assert not runs_dir.exists()


def test_composite_cycle_refused_cleanly_in_run_dry_run_and_plan_html(tmp_path: Path) -> None:
    """C2: self-referencing composite fails with exit 2 and no RecursionError traceback."""
    runs_dir = tmp_path / "runs"
    cycle_path = _write_process(
        tmp_path / "cycle.process.md",
        """\
        process:
          name: cycle
          deps:
            self_spec:
              path: ./cycle.process.md
              as: path
          steps:
            - id: recurse
              mode: composite
              uses: deps.self_spec
        """,
    )
    args = ["run-process", str(cycle_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]

    for extra in ([], ["--dry-run"]):
        _assert_validation_refusal(
            [*args, *extra],
            expected_substrings=("composite process cycle detected",),
            forbidden_substrings=("RecursionError",),
        )
        assert not runs_dir.exists()

    _assert_validation_refusal(
        [
            "plan",
            str(cycle_path),
            "--format",
            "html",
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=r1",
        ],
        expected_substrings=("composite process cycle detected",),
        forbidden_substrings=("RecursionError",),
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file read permissions")
def test_unreadable_child_spec_refused_with_exit_2_and_no_run_dir(tmp_path: Path) -> None:
    """C2: chmod 000 child spec exits 2 without traceback or creating run_dir."""
    runs_dir = tmp_path / "runs"
    child = _write_process(
        tmp_path / "secret-child.process.md",
        """\
        process:
          name: secret
          steps:
            - id: s1
              mode: code
              command: "echo ok"
        """,
    )
    root = _write_process(
        tmp_path / "root.process.md",
        """\
        process:
          name: root
          deps:
            child_spec:
              path: ./secret-child.process.md
              as: path
          steps:
            - id: sub
              mode: composite
              uses: deps.child_spec
        """,
    )
    child.chmod(0)
    try:
        args = ["run-process", str(root), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
        for extra in ([], ["--dry-run"]):
            _assert_validation_refusal([*args, *extra], expected_substrings=("secret-child",))
            assert not runs_dir.exists()
    finally:
        child.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_produced_by_mapped_composite_child_refuses_at_runtime_and_allows_regeneration(
    tmp_path: Path,
) -> None:
    """D1: a stale generated child spec with 'never' never bricks --from <producer> --force."""
    runs_dir = tmp_path / "runs"
    roster = tmp_path / "roster.md"
    roster.write_text(
        "---\nprogress:\n  schema: metaproc:ProgressSpec/0.1\n  process: mid\n"
        "  items:\n    - key: a\n---\n",
        encoding="utf-8",
    )
    policy_file = tmp_path / "desired-policy.txt"
    policy_file.write_text("never", encoding="utf-8")

    root = _write_process(
        tmp_path / "root.process.md",
        f"""\
        process:
          name: gen-root
          deps:
            roster:
              path: {str(roster)!r}
              as: path
            generated_child:
              path: "{{{{run.dir}}}}/leaf.process.md"
              as: path
              produced_by: gen
          steps:
            - id: gen
              mode: code
              command: |
                {sys.executable} -c "
                import pathlib
                pol = pathlib.Path({str(policy_file)!r}).read_text().strip()
                out = pathlib.Path('{{{{run.dir}}}}/leaf.process.md')
                out.parent.mkdir(parents=True, exist_ok=True)
                content = (
                    '---\\n'
                    'process:\\n'
                    '  name: generated-leaf\\n'
                    '  steps:\\n'
                    '    - id: tick\\n'
                    '      mode: code\\n'
                    f'      reuse_policy: {{pol}}\\n'
                    '      command: echo ok\\n'
                    '---\\n'
                )
                out.write_text(content)
                "
              outputs:
                child_spec:
                  path: "{{{{run.dir}}}}/leaf.process.md"
            - id: wrap
              mode: composite
              needs: [gen]
              uses: deps.generated_child
              for_each:
                over: deps.roster
                bind: key
                bind_fields: [key]
                key: "{{{{key}}}}"
        """,
    )
    args = ["run-process", str(root), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]

    # Launch 1: gen writes child with reuse_policy: never; wrap refuses at runtime scope entry
    code1, out1, exc1 = _run_cli(args)
    assert code1 != 0
    combined = f"{exc1 or ''}\n{out1}"
    assert "mapped composite step 'wrap'" in combined
    assert "--from wrap --force" in combined

    # Fix generator to emit validated_outputs and re-run with --from gen --force: must succeed!
    policy_file.write_text("validated_outputs", encoding="utf-8")
    code2, out2, exc2 = _run_cli([*args, "--from", "gen", "--force"])
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert (runs_dir / "r1" / STATE_DIR / TASKS_SUBDIR / "wrap" / "a" / "status.yaml").exists()


def test_cloud_refuses_mapped_composite_never_and_cycles_before_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--cloud validates static composite children (cycles & mapped never) before GCP preflight."""
    for env_key in (
        "GCP_PROJECT",
        "GCP_REGION",
        "GCP_BATCH_BUCKET",
        "GCP_FILESTORE_IP",
        "GCP_FILESTORE_SHARE",
        "GCP_AGENT_IMAGE",
    ):
        monkeypatch.delenv(env_key, raising=False)

    runs_dir = tmp_path / "runs"
    roster = tmp_path / "roster.md"
    roster.write_text(
        "---\nprogress:\n  schema: metaproc:ProgressSpec/0.1\n  process: mid\n"
        "  items:\n    - key: a\n---\n",
        encoding="utf-8",
    )

    # Case 1: mapped composite child with reuse_policy: never nested under a scalar composite
    # (top-level mapped composites are rejected earlier by gcp-worker backend topology)
    _write_process(
        tmp_path / "leaf.process.md",
        """\
        process:
          name: leaf
          steps:
            - id: tick
              mode: code
              reuse_policy: never
              command: "echo ok"
        """,
    )
    _write_process(
        tmp_path / "mid.process.md",
        f"""\
        process:
          name: mid
          deps:
            roster:
              path: {str(roster)!r}
              as: path
            leaf_spec:
              path: ./leaf.process.md
              as: path
          steps:
            - id: wrap
              mode: composite
              uses: deps.leaf_spec
              for_each:
                over: deps.roster
                bind: key
                bind_fields: [key]
                key: "{{{{key}}}}"
        """,
    )
    root_never = _write_process(
        tmp_path / "root-never.process.md",
        """\
        process:
          name: root-never
          deps:
            mid_spec:
              path: ./mid.process.md
              as: path
          steps:
            - id: outer
              mode: composite
              uses: deps.mid_spec
        """,
    )
    _assert_validation_refusal(
        [
            "run-process",
            str(root_never),
            "--backend",
            "gcp-worker",
            "--cloud",
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=r1",
        ],
        expected_substrings=("mapped composite step 'wrap'", "--from outer --force"),
        forbidden_substrings=("Cloud preflight failed",),
    )

    # Case 2: self-referencing composite cycle
    cycle_path = _write_process(
        tmp_path / "cycle.process.md",
        """\
        process:
          name: cycle
          deps:
            self_spec:
              path: ./cycle.process.md
              as: path
          steps:
            - id: recurse
              mode: composite
              uses: deps.self_spec
        """,
    )
    _assert_validation_refusal(
        [
            "run-process",
            str(cycle_path),
            "--backend",
            "gcp-worker",
            "--cloud",
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=r1",
        ],
        expected_substrings=("composite process cycle detected",),
        forbidden_substrings=("Cloud preflight failed", "RecursionError"),
    )


def test_manual_never_rotates_ack_when_invalidated_by_upstream_or_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 #2: upstream cascade or --force rotates stale manual-ack.yaml on a 'never' gate."""
    runs_dir = tmp_path / "runs"
    payload = tmp_path / "payload.txt"
    payload.write_text("v1\n", encoding="utf-8")

    spec_path = _write_process(
        tmp_path / "manual-cascade.process.md",
        f"""\
        process:
          name: manual-cascade
          steps:
            - id: fetch
              mode: code
              reuse_policy: never
              command: |
                {sys.executable} -c "
                import pathlib
                dst = pathlib.Path('{{{{run.dir}}}}/raw.txt')
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(pathlib.Path({str(payload)!r}).read_text())
                "
              outputs:
                raw:
                  path: "{{{{run.dir}}}}/raw.txt"
            - id: transform
              mode: code
              inputs:
                raw:
                  ref: fetch.raw
              command: |
                {sys.executable} -c "
                import pathlib
                dst = pathlib.Path('{{{{run.dir}}}}/table.txt')
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_text(pathlib.Path('{{{{run.dir}}}}/raw.txt').read_text().upper())
                "
              outputs:
                table:
                  path: "{{{{run.dir}}}}/table.txt"
            - id: approve
              mode: manual
              reuse_policy: never
              needs: [transform]
        """,
    )
    args = ["run-process", str(spec_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
    state_dir = runs_dir / "r1" / STATE_DIR / TASKS_SUBDIR / "approve"

    # Launch 1: operator acknowledges approve -> completes cleanly
    state_dir.mkdir(parents=True, exist_ok=True)
    write_manual_ack_at(
        state_dir,
        ManualAckRecord(
            run_id="manual-cascade/r1",
            step_id="approve",
            operator="alice",
            acknowledged_at="2026-12-29T00:00:00",
        ),
    )
    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"
    assert (state_dir / MANUAL_ACK_FILE).exists()

    # Launch 2: upstream payload changes -> transform invalidates approve -> must rotate ack & wait!
    payload.write_text("v2\n", encoding="utf-8")
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("metaproc.commands.run_process.MANUAL_ACK_TIMEOUT_S", 0.01)
    monkeypatch.setattr("metaproc.commands.run_process.asyncio.sleep", fast_sleep)
    code2, out2, exc2 = _run_cli(args)
    assert code2 != 0, f"expected manual gate to wait for fresh ack, got exit 0:\n{out2}"
    assert "manual acknowledgment not received" in f"{exc2 or ''}\n{out2}"
    assert not (state_dir / MANUAL_ACK_FILE).exists()
    assert (state_dir / "manual-ack.yaml.stale").exists()

    # Operator writes a fresh ack -> resume completes approve
    write_manual_ack_at(
        state_dir,
        ManualAckRecord(
            run_id="manual-cascade/r1",
            step_id="approve",
            operator="bob",
            acknowledged_at="2026-12-29T00:00:00",
        ),
    )
    code3, out3, exc3 = _run_cli(args)
    assert code3 == 0, f"{exc3!r}\n{out3}"
    assert (state_dir / MANUAL_ACK_FILE).exists()

    # Launch 4: --only approve --force must also rotate bob's stale ack and wait
    code4, out4, exc4 = _run_cli([*args, "--only", "approve", "--force"])
    assert code4 != 0, f"expected --only approve --force to rotate ack:\n{out4}"
    assert "manual acknowledgment not received" in f"{exc4 or ''}\n{out4}"
    assert not (state_dir / MANUAL_ACK_FILE).exists()
    assert (state_dir / "manual-ack.yaml.stale").exists()


def test_from_after_completed_repeated_composite_ancestor_succeeds(tmp_path: Path) -> None:
    """P0 #1: --from after a completed repeated composite uses _PlanningProfiles cleanly."""
    runs_dir = tmp_path / "runs"
    _write_process(
        tmp_path / "child.process.md",
        """\
        process:
          name: child
          steps:
            - id: inner
              mode: code
              command: "echo ok"
        """,
    )
    root = _write_process(
        tmp_path / "root.process.md",
        """\
        process:
          name: root
          deps:
            child_spec:
              path: ./child.process.md
              as: path
          steps:
            - id: loop_sub
              mode: composite
              uses: deps.child_spec
              repeat:
                max_iterations: 1
            - id: finish
              mode: code
              needs: [loop_sub]
              command: "echo done"
        """,
    )
    args = ["run-process", str(root), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"

    # Verify --from finish (without --force) invokes _repeat_child_current with _PlanningProfiles
    code2, out2, exc2 = _run_cli([*args, "--from", "finish"])
    assert code2 == 0, f"{exc2!r}\n{out2}"


def test_repeated_composite_child_never_refused_statically_and_in_cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #6: child reuse_policy: never inside a repeated composite is refused everywhere."""
    for env_key in (
        "GCP_PROJECT",
        "GCP_REGION",
        "GCP_BATCH_BUCKET",
        "GCP_FILESTORE_IP",
        "GCP_FILESTORE_SHARE",
        "GCP_AGENT_IMAGE",
    ):
        monkeypatch.delenv(env_key, raising=False)

    runs_dir = tmp_path / "runs"
    _write_process(
        tmp_path / "leaf.process.md",
        """\
        process:
          name: leaf
          steps:
            - id: tick
              mode: code
              reuse_policy: never
              command: "echo ok"
        """,
    )
    root = _write_process(
        tmp_path / "root.process.md",
        """\
        process:
          name: root
          deps:
            leaf_spec:
              path: ./leaf.process.md
              as: path
          steps:
            - id: loop_sub
              mode: composite
              uses: deps.leaf_spec
              repeat:
                max_iterations: 2
        """,
    )
    base = ["run-process", str(root), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]
    for extra in ([], ["--dry-run"], ["--backend", "gcp-worker", "--cloud"]):
        _assert_validation_refusal(
            [*base, *extra],
            expected_substrings=("repeated composite step 'loop_sub'", "--from loop_sub --force"),
        )
    _assert_validation_refusal(
        [
            "plan",
            str(root),
            "--format",
            "html",
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=r1",
        ],
        expected_substrings=("repeated composite step 'loop_sub'", "--from loop_sub --force"),
    )


def test_templated_with_child_path_and_broken_yaml_child_validated_statically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 #7 & #9: static validation expands parent vars + with: templates and wraps YAMLError."""
    for env_key in (
        "GCP_PROJECT",
        "GCP_REGION",
        "GCP_BATCH_BUCKET",
        "GCP_FILESTORE_IP",
        "GCP_FILESTORE_SHARE",
        "GCP_AGENT_IMAGE",
    ):
        monkeypatch.delenv(env_key, raising=False)

    runs_dir = tmp_path / "runs"
    sub_dir = tmp_path / "nested"
    sub_dir.mkdir()
    _write_process(
        sub_dir / "leaf.process.md",
        """\
        process:
          name: leaf
          steps:
            - id: tick
              mode: code
              reuse_policy: never
              command: "echo ok"
        """,
    )
    _write_process(
        tmp_path / "mid.process.md",
        """\
        process:
          name: mid
          inputs:
            leaf_dir:
              param: leaf_dir
              as: path
          deps:
            leaf_spec:
              path: "{{leaf_dir}}/leaf.process.md"
              as: path
          steps:
            - id: inner_loop
              mode: composite
              uses: deps.leaf_spec
              repeat:
                max_iterations: 1
        """,
    )
    root = _write_process(
        tmp_path / "root.process.md",
        """\
        process:
          name: root
          inputs:
            SUB_DIR:
              param: SUB_DIR
              as: path
          deps:
            mid_spec:
              path: ./mid.process.md
              as: path
          steps:
            - id: outer
              mode: composite
              uses: deps.mid_spec
              with:
                leaf_dir: "{{SUB_DIR}}"
        """,
    )
    base = [
        "run-process",
        str(root),
        "--var",
        f"RUNS_DIR={runs_dir}",
        "--var",
        "RUN_ID=r1",
        "--var",
        f"SUB_DIR={sub_dir}",
    ]
    for extra in ([], ["--dry-run"], ["--backend", "gcp-worker", "--cloud"]):
        _assert_validation_refusal(
            [*base, *extra],
            expected_substrings=("repeated composite step 'inner_loop'", "--from outer --force"),
            forbidden_substrings=("--from inner_loop --force",),
        )

    # Corrupt YAML frontmatter in child spec must also exit 2 (ValidationError, no YAMLError crash)
    broken = tmp_path / "broken.process.md"
    broken.write_text("---\nprocess: [unterminated\n---\n", encoding="utf-8")
    root_broken = _write_process(
        tmp_path / "root-broken.process.md",
        """\
        process:
          name: root-broken
          deps:
            broken_spec:
              path: ./broken.process.md
              as: path
          steps:
            - id: sub
              mode: composite
              uses: deps.broken_spec
        """,
    )
    broken_base = [
        "run-process",
        str(root_broken),
        "--var",
        f"RUNS_DIR={runs_dir}",
        "--var",
        "RUN_ID=r1",
    ]
    for extra in ([], ["--dry-run"], ["--backend", "gcp-worker", "--cloud"]):
        _assert_validation_refusal([*broken_base, *extra], expected_substrings=())
    _assert_validation_refusal(
        [
            "plan",
            str(root_broken),
            "--format",
            "html",
            "--var",
            f"RUNS_DIR={runs_dir}",
            "--var",
            "RUN_ID=r1",
        ],
        expected_substrings=(),
    )


def test_repeated_scalar_code_step_reuses_unchanged_input_and_reruns_on_change(
    tmp_path: Path,
) -> None:
    """P1 #8: repeated scalar code step reuses unchanged inputs and re-runs on input change."""
    runs_dir = tmp_path / "runs"
    count_file = tmp_path / "count.txt"
    seed_file = tmp_path / "seed.txt"
    seed_file.write_text("v1\n", encoding="utf-8")

    spec_path = _write_process(
        tmp_path / "repeat-input.process.md",
        f"""\
        process:
          name: repeat-input
          steps:
            - id: refine
              mode: code
              repeat:
                max_iterations: 2
              inputs:
                seed:
                  path: {str(seed_file)!r}
              command: |
                {sys.executable} -c "
                import pathlib
                p = pathlib.Path({str(count_file)!r})
                n = int(p.read_text()) if p.exists() else 0
                p.write_text(str(n + 1))
                out = pathlib.Path('{{{{run.dir}}}}/out.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(pathlib.Path({str(seed_file)!r}).read_text() + str(n + 1))
                "
              outputs:
                out:
                  path: "{{{{run.dir}}}}/out.txt"
        """,
    )
    args = ["run-process", str(spec_path), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]

    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"
    assert count_file.read_text() == "2"

    # Bare resume must reuse the completed loop when seed.txt is unchanged
    code2, out2, exc2 = _run_cli(args)
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert count_file.read_text() == "2"

    # Editing seed.txt invalidates the completed repeated scalar code step and re-runs the loop
    seed_file.write_text("v2\n", encoding="utf-8")
    code3, out3, exc3 = _run_cli(args)
    assert code3 == 0, f"{exc3!r}\n{out3}"
    assert count_file.read_text() == "4"


def test_mapped_code_child_inside_collect_composite_reuses_on_resume(tmp_path: Path) -> None:
    """P0 #3: mapped code step inside a collect: composite excludes forwarded manifest symmetrically."""
    runs_dir = tmp_path / "runs"
    count_file = tmp_path / "child-count.txt"
    roster = tmp_path / "roster.md"
    roster.write_text(
        "---\nprogress:\n  schema: metaproc:ProgressSpec/0.1\n  process: collect-mapped\n"
        "  items:\n    - item: a\n---\n",
        encoding="utf-8",
    )

    _write_process(
        tmp_path / "child.process.md",
        f"""\
        process:
          name: child
          inputs:
            outcomes_path:
              param: outcomes_path
              as: path
          deps:
            roster:
              path: {str(roster)!r}
              as: path
          steps:
            - id: process_items
              mode: code
              for_each:
                over: deps.roster
                bind: item
                bind_fields: [item]
                key: "{{{{item}}}}"
              inputs:
                outcomes:
                  path: "{{{{outcomes_path}}}}"
              command: |
                {sys.executable} -c "
                import pathlib
                p = pathlib.Path({str(count_file)!r})
                n = int(p.read_text()) if p.exists() else 0
                p.write_text(str(n + 1))
                out = pathlib.Path('{{{{run.dir}}}}/done-{{{{item}}}}.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text('ok')
                "
              outputs:
                done:
                  path: "{{{{run.dir}}}}/done-{{{{item}}}}.txt"
        """,
    )
    root = _write_process(
        tmp_path / "root.process.md",
        f"""\
        process:
          name: root
          deps:
            roster:
              path: {str(roster)!r}
              as: path
            child_spec:
              path: ./child.process.md
              as: path
          steps:
            - id: scan
              mode: code
              for_each:
                over: deps.roster
                bind: item
                bind_fields: [item]
                key: "{{{{item}}}}"
              command: |
                {sys.executable} -c "
                import pathlib
                out = pathlib.Path('{{{{run.dir}}}}/scan-{{{{item}}}}.txt')
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text('ok')
                "
              outputs:
                out:
                  path: "{{{{run.dir}}}}/scan-{{{{item}}}}.txt"
            - id: consume
              mode: composite
              needs: [scan]
              uses: deps.child_spec
              inputs:
                outcomes:
                  collect: scan
                  path: "{{{{run.dir}}}}/outcomes.yaml"
              with:
                outcomes_path: "{{{{run.dir}}}}/outcomes.yaml"
        """,
    )
    args = ["run-process", str(root), "--var", f"RUNS_DIR={runs_dir}", "--var", "RUN_ID=r1"]

    code1, out1, exc1 = _run_cli(args)
    assert code1 == 0, f"{exc1!r}\n{out1}"
    assert count_file.read_text() == "1"

    # Bare resume must reuse process_items[a] instead of re-running forever due to asymmetric exclusion
    code2, out2, exc2 = _run_cli(args)
    assert code2 == 0, f"{exc2!r}\n{out2}"
    assert count_file.read_text() == "1"
