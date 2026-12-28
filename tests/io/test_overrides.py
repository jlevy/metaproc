"""Tests for metaproc.io.overrides — run-scoped operator escape hatch I/O."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from metaproc.io import read_yaml_file
from metaproc.io.overrides import (
    OverrideEntry,
    OverridesDocument,
    clear_override,
    is_step_overridden,
    is_step_satisfied_universally,
    overrides_for_step,
    read_overrides,
    upsert_override,
)
from metaproc.paths import OVERRIDES_FILE, STATE_DIR


def _run_dir(tmp_path: Path) -> Path:
    """Create a fake run dir with a plausible name."""
    d = tmp_path / "2026-04-24-test-run"
    d.mkdir()
    return d


class TestReadOverrides:
    def test_returns_none_when_absent(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        assert read_overrides(run_dir) is None


class TestUpsertOverride:
    def test_creates_valid_document(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        upsert_override(
            run_dir,
            step="predict-ticker",
            by="levy",
            note="14/17 usable",
        )
        doc = read_overrides(run_dir)
        assert doc is not None
        assert doc.schema_ == "metaproc:OverridesDocument/0.1"
        assert doc.run_id == "2026-04-24-test-run"
        assert len(doc.entries) == 1

        entry = doc.entries[0]
        assert entry.step == "predict-ticker"
        assert entry.action == "satisfied"
        assert entry.by == "levy"
        assert entry.note == "14/17 usable"
        assert entry.item is None
        assert entry.for_downstream is None

        # Verify raw YAML shape
        raw = read_yaml_file(run_dir / STATE_DIR / OVERRIDES_FILE)
        assert raw["schema"] == "metaproc:OverridesDocument/0.1"

    def test_idempotent_same_tuple_updates_at_and_note(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        upsert_override(
            run_dir,
            step="predict-ticker",
            by="levy",
            note="first note",
        )
        doc1 = read_overrides(run_dir)
        assert doc1 is not None
        first_at = doc1.entries[0].at

        # Small delay so `at` differs
        time.sleep(0.01)

        upsert_override(
            run_dir,
            step="predict-ticker",
            by="levy",
            note="updated note",
        )
        doc2 = read_overrides(run_dir)
        assert doc2 is not None
        assert len(doc2.entries) == 1
        assert doc2.entries[0].note == "updated note"
        assert doc2.entries[0].at != first_at

    def test_different_for_downstream_creates_separate_entries(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        upsert_override(
            run_dir,
            step="predict-ticker",
            for_downstream=["summarize"],
            by="levy",
            note="for summarize only",
        )
        upsert_override(
            run_dir,
            step="predict-ticker",
            for_downstream=["qa-check"],
            by="levy",
            note="for qa-check only",
        )
        doc = read_overrides(run_dir)
        assert doc is not None
        assert len(doc.entries) == 2

    def test_step_wide_and_scoped_coexist(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        upsert_override(run_dir, step="a", by="levy", note="all")
        upsert_override(run_dir, step="a", for_downstream=["b"], by="levy", note="just b")
        doc = read_overrides(run_dir)
        assert doc is not None
        assert len(doc.entries) == 2


class TestClearOverride:
    def test_removes_matching_entry(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        upsert_override(run_dir, step="a", by="levy", note="note")
        assert clear_override(run_dir, step="a") is True
        doc = read_overrides(run_dir)
        assert doc is not None
        assert len(doc.entries) == 0

    def test_returns_false_when_no_match(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        upsert_override(run_dir, step="a", by="levy", note="note")
        assert clear_override(run_dir, step="nonexistent") is False

    def test_returns_false_when_no_file(self, tmp_path: Path) -> None:
        run_dir = _run_dir(tmp_path)
        assert clear_override(run_dir, step="a") is False

    def test_returns_false_and_creates_nothing_when_state_dir_absent(self, tmp_path: Path) -> None:
        """B7: pure deletion path does not create missing .state/ or locktmp sidecar."""
        run_dir = tmp_path / "missing-state-run"
        run_dir.mkdir()
        assert clear_override(run_dir, step="a") is False
        assert not (run_dir / ".state").exists()


class TestIsStepOverridden:
    def _make_doc(self, entries: list[dict[str, Any]]) -> OverridesDocument:

        return OverridesDocument(
            run_id="test",
            entries=[OverrideEntry(**e) for e in entries],
        )

    def test_global_override_satisfies_any_downstream(self) -> None:
        doc = self._make_doc(
            [
                {"step": "a", "action": "satisfied", "by": "levy", "at": "t0"},
            ]
        )
        assert is_step_overridden(doc, "a", "b") is True
        assert is_step_overridden(doc, "a", "c") is True

    def test_scoped_override_satisfies_listed_downstream(self) -> None:
        doc = self._make_doc(
            [
                {
                    "step": "a",
                    "action": "satisfied",
                    "for_downstream": ["b"],
                    "by": "levy",
                    "at": "t0",
                },
            ]
        )
        assert is_step_overridden(doc, "a", "b") is True
        assert is_step_overridden(doc, "a", "c") is False

    def test_no_entries_returns_false(self) -> None:
        doc = self._make_doc([])
        assert is_step_overridden(doc, "a", "b") is False


class TestIsStepSatisfiedUniversally:
    """the fix — universal-satisfied check used by run-process to skip
    overridden steps on whole-DAG resume (without --from).
    """

    def _make_doc(self, entries: list[dict[str, Any]]) -> OverridesDocument:

        return OverridesDocument(
            run_id="test",
            entries=[OverrideEntry(**e) for e in entries],
        )

    def test_universal_satisfied_returns_true(self) -> None:
        doc = self._make_doc(
            [
                {"step": "extract-items", "action": "satisfied", "by": "operator", "at": "t0"},
            ]
        )
        assert is_step_satisfied_universally(doc, "extract-items") is True

    def test_scoped_override_does_not_satisfy_universally(self) -> None:
        """An override that targets specific downstreams should NOT count as
        universally-satisfied (the operator scoped it deliberately)."""
        doc = self._make_doc(
            [
                {
                    "step": "extract-items",
                    "action": "satisfied",
                    "for_downstream": ["normalize-items"],
                    "by": "operator",
                    "at": "t0",
                },
            ]
        )
        assert is_step_satisfied_universally(doc, "extract-items") is False

    def test_other_action_does_not_satisfy(self) -> None:
        """Only ``satisfied`` action counts."""
        doc = self._make_doc(
            [
                {"step": "extract-items", "action": "skipped", "by": "operator", "at": "t0"},
            ]
        )
        assert is_step_satisfied_universally(doc, "extract-items") is False

    def test_other_step_does_not_satisfy(self) -> None:
        doc = self._make_doc(
            [
                {"step": "analyze-item", "action": "satisfied", "by": "operator", "at": "t0"},
            ]
        )
        assert is_step_satisfied_universally(doc, "extract-items") is False

    def test_no_entries_returns_false(self) -> None:
        doc = self._make_doc([])
        assert is_step_satisfied_universally(doc, "extract-items") is False


class TestOverridesForStep:
    def test_filters_by_step(self) -> None:

        doc = OverridesDocument(
            run_id="test",
            entries=[
                OverrideEntry(step="a", action="satisfied", by="levy", at="t0"),
                OverrideEntry(step="b", action="satisfied", by="levy", at="t0"),
                OverrideEntry(step="a", action="satisfied", by="levy", at="t1", note="second"),
            ],
        )
        result = overrides_for_step(doc, "a")
        assert len(result) == 2
        assert all(e.step == "a" for e in result)


class TestOverridesConcurrency:
    def test_concurrent_upserts_preserve_all_entries(self, tmp_path: Path) -> None:
        import threading  # noqa: PLC0415 -- concurrency test

        run_dir = _run_dir(tmp_path)
        barrier = threading.Barrier(8, timeout=5.0)
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                barrier.wait()
                upsert_override(
                    run_dir,
                    step=f"step-{idx}",
                    by="operator",
                    note=f"note-{idx}",
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert not errors, f"concurrent upserts raised: {errors}"
        doc = read_overrides(run_dir)
        assert doc is not None
        assert {e.step for e in doc.entries} == {f"step-{i}" for i in range(8)}
