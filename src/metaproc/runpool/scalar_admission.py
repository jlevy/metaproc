"""Outer host admission for agent launches without a run-owned RunPool.

A ``run-process`` agent leaf under the run-owned RunPool takes its host slot inside that
pool, once the pool admits its process, with the same fail-open wait as this gate. A
local agent leaf without a run-owned pool acquires this gate around its launch instead.
Mapped agent leaves can reach this path too; the scalar execution function does not
imply a scalar-only scope.

The intended resource contract is design test 7 of
``src/metaproc/docs/process-framework-theory.md`` ("Is every launch admitted?"):

    Every independently scheduled task attempt is admitted through the applicable
    resource authorities, and its full process tree is charged to that attempt.

Admission is best-effort in one specific sense: if the gate cannot be reached or the
wait times out, the launch proceeds rather than failing the run. A step that would have
run before this module existed must not start failing because the shared slot directory
is unwritable; the point is to bound normal operation, not to add a new outage mode.
Each bypass is recorded as ``host_admission_denied`` with ``decision: bypass`` and the
seconds spent waiting, so ungoverned launches can be counted from the event log.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

from metaproc.runpool.events import EventLogger
from metaproc.runpool.host_admission import (
    DEFAULT_HOST_ADMISSION_NAMESPACE,
    HostAdmissionGate,
    HostAdmissionLease,
)

logger = logging.getLogger(__name__)

# The scalar gate shares one namespace with every fan-out pool on the host, and a gate
# with limit N contends only for slots 0..N-1. Two consequences drive these constants.
# A low limit means scalar launches contend for a prefix of the slots that busy pools
# fill first, so the acquire timeout is the difference between a safety valve and a
# stall: at the gate's default 300s, a saturated host added five minutes of dead wait
# to every scalar step and then launched it ungoverned anyway. And a limit of 1 would
# serialize unrelated scalar steps even on an idle machine, which nothing in the
# incident record motivates — the recorded failures were dozens of simultaneous
# launches, not two. The default limit applies only to a leaf without a run-owned
# RunPool; under one, the limit defaults to the pool's ceiling. The run-owned pool also
# uses this acquire timeout.
SCALAR_DEFAULT_HOST_LIMIT = 4
SCALAR_ACQUIRE_TIMEOUT_S = 60.0


@asynccontextmanager
async def admitted_launch(
    *,
    enabled: bool,
    limit: int,
    label: str,
    pool_id: str,
    root_dir: Path | None = None,
    namespace: str = DEFAULT_HOST_ADMISSION_NAMESPACE,
    metadata: Mapping[str, object] | None = None,
    event_logger: EventLogger | None = None,
) -> AsyncGenerator[HostAdmissionLease | None]:
    """Hold a host admission slot around one scalar-path launch.

    Yields the lease, or ``None`` when admission is disabled or unavailable. Release is
    attempted on exit regardless of launch outcome. A release that fails is retried at
    the next scalar admission in this process, so a long ``run-process`` orchestrator
    does not hold the slot for the rest of the run.
    """
    if not enabled or limit <= 0:
        yield None
        return

    _retry_deferred_scalar_releases()
    gate = HostAdmissionGate(
        root_dir=root_dir,
        namespace=namespace,
        limit=limit,
        acquire_timeout_s=SCALAR_ACQUIRE_TIMEOUT_S,
    )
    lease: HostAdmissionLease | None = None

    def record_wait() -> None:
        if event_logger is not None:
            event_logger.host_admission_denied(
                namespace=gate.namespace,
                limit=limit,
                label=label,
                reason="no_available_slot",
                decision="wait",
            )

    started = time.monotonic()
    try:
        lease = await gate.acquire(
            label=label,
            pool_id=pool_id,
            metadata=dict(metadata or {}),
            on_wait=record_wait,
        )
    except OSError as exc:
        waited_s = time.monotonic() - started
        if event_logger is not None:
            event_logger.host_admission_denied(
                namespace=gate.namespace,
                limit=limit,
                label=label,
                reason="timeout" if isinstance(exc, TimeoutError) else "unavailable",
                decision="bypass",
                error=str(exc),
                waited_s=waited_s,
            )
        logger.warning(
            "host admission unavailable for %s after %.1fs at limit %d (%s); "
            "launching without a slot",
            label,
            waited_s,
            limit,
            exc,
        )

    try:
        yield lease
    finally:
        # release() logs its own failures and returns False. The gate keeps the lease
        # and the next scalar admission retries it.
        if lease is not None and not gate.release(lease):
            gate.defer_release(lease)
        if gate.pending_release_count:
            with _deferred_scalar_gates_lock:
                _deferred_scalar_gates.append(gate)


# Gates of finished scalar admissions that still hold leases they could not release.
_deferred_scalar_gates: list[HostAdmissionGate] = []
_deferred_scalar_gates_lock = threading.Lock()


def _retry_deferred_scalar_releases() -> None:
    """Retry the releases that earlier scalar admissions in this process left behind."""
    with _deferred_scalar_gates_lock:
        gates = list(_deferred_scalar_gates)
        _deferred_scalar_gates.clear()
    remaining = [gate for gate in gates if not gate.retry_pending_releases()]
    if remaining:
        with _deferred_scalar_gates_lock:
            _deferred_scalar_gates.extend(remaining)
