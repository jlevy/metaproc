"""Unit tests for `ResourceEventLogger` (B1, spec §4.4.1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from metaproc.logutil.resource_events import ResourceEventLogger, read_events
from metaproc.models.resources import (
    HierarchyRef,
    ItemFailEvent,
    ItemStartEvent,
    SourceRef,
    SpanStartEvent,
)


def _ts() -> datetime:
    return datetime(2026, 4, 24, 12, 0, 0, tzinfo=UTC)


def _src() -> SourceRef:
    return SourceRef(kind="agent_log", path=".logs/x.jsonl")


def _hier(**overrides: str | None) -> HierarchyRef:
    return HierarchyRef(run_id="run-1", **overrides)


def test_writer_creates_parent_directory_on_open(tmp_path: Path) -> None:
    target = tmp_path / "deep" / "nested" / "resource-events.jsonl"
    with ResourceEventLogger(target):
        pass
    assert target.exists()


def test_writer_writes_one_jsonl_line_per_event(tmp_path: Path) -> None:
    target = tmp_path / "resource-events.jsonl"
    with ResourceEventLogger(target) as logger:
        logger.write(
            SpanStartEvent(
                ts=_ts(),
                span_id="sp1",
                hierarchy=_hier(step_node_id="s1"),
                source=_src(),
            )
        )
        logger.write(
            ItemStartEvent(
                ts=_ts(),
                hierarchy=_hier(step_node_id="s1", item_key="AAPL"),
                source=_src(),
            )
        )

    lines = target.read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["event"] == "span_start"
    assert json.loads(lines[1])["event"] == "item_start"


def test_writer_drops_silently_when_unopened(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    target = tmp_path / "never-opened.jsonl"
    logger = ResourceEventLogger(target)
    with caplog.at_level("WARNING"):
        logger.write(SpanStartEvent(ts=_ts(), span_id="sp", hierarchy=_hier(), source=_src()))
    # Per the EventLogger pattern: warn but do not raise.
    assert not target.exists()
    assert any("called before open" in r.message for r in caplog.records)


def test_read_events_round_trips_writer(tmp_path: Path) -> None:
    target = tmp_path / "resource-events.jsonl"
    events = [
        SpanStartEvent(
            ts=_ts(),
            span_id="sp1",
            hierarchy=_hier(step_node_id="s1"),
            source=_src(),
        ),
        ItemFailEvent(
            ts=_ts(),
            hierarchy=_hier(step_node_id="s1", item_key="AAPL"),
            source=_src(),
            error="boom",
            failure_class="rate_limit",
        ),
    ]
    with ResourceEventLogger(target) as logger:
        for ev in events:
            logger.write(ev)

    parsed = read_events(target)
    assert len(parsed) == 2
    assert isinstance(parsed[0], SpanStartEvent)
    assert isinstance(parsed[1], ItemFailEvent)
    assert parsed[1].failure_class == "rate_limit"


def test_read_events_skips_blank_lines(tmp_path: Path) -> None:
    target = tmp_path / "resource-events.jsonl"
    with ResourceEventLogger(target) as logger:
        logger.write(SpanStartEvent(ts=_ts(), span_id="sp", hierarchy=_hier(), source=_src()))
    # Inject blank lines as might happen with editor-touched files.
    with open(target, "a", encoding="utf-8") as f:
        f.write("\n\n   \n")
    parsed = read_events(target)
    assert len(parsed) == 1


def test_read_events_raises_on_bad_json(tmp_path: Path) -> None:
    """Malformed JSON should raise loudly — silent corruption is worse than failure."""

    target = tmp_path / "bad.jsonl"
    target.write_text("{not json}\n")
    with pytest.raises((ValidationError, ValueError)):
        read_events(target)


def test_writer_serializes_concurrent_thread_writes(tmp_path: Path) -> None:
    import threading  # noqa: PLC0415 -- concurrency test

    target = tmp_path / "concurrent-resource-events.jsonl"
    barrier = threading.Barrier(4, timeout=5.0)
    errors: list[Exception] = []

    with ResourceEventLogger(target) as logger:

        def worker(tid: int) -> None:
            try:
                barrier.wait()
                for idx in range(25):
                    logger.write(
                        SpanStartEvent(
                            ts=_ts(),
                            span_id=f"t{tid}-i{idx}",
                            hierarchy=_hier(step_node_id="s1"),
                            source=_src(),
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

    assert not errors
    parsed = read_events(target)
    assert len(parsed) == 100


def test_jsonl_loggers_idempotent_open_and_close_clears_handle_on_error(tmp_path: Path) -> None:
    from typing import Any, cast  # noqa: PLC0415 -- test handle injection

    from metaproc.runpool.events import EventLogger  # noqa: PLC0415 -- shared logger contract test
    from metaproc.runpool.process_events import (  # noqa: PLC0415 -- shared logger contract test
        ProcessEventLogger,
    )

    for idx, cls in enumerate((ResourceEventLogger, EventLogger, ProcessEventLogger)):
        logger = cls(tmp_path / f"log-{idx}.jsonl")
        logger.open()
        first_handle = logger._file
        assert first_handle is not None
        # Repeated open() must keep the existing handle instead of leaking a second fd.
        logger.open()
        assert logger._file is first_handle

        # Even if close() raises OSError, self._file must be cleared to None.
        class _BrokenHandle:
            def close(self) -> None:
                raise OSError("simulated flush-on-close error")

        first_handle.close()
        cast("Any", logger)._file = _BrokenHandle()
        with pytest.raises(OSError, match="simulated flush-on-close error"):
            logger.close()
        assert logger._file is None
