"""Runtime state models — .state/ directory records.

These models track execution state: what was launched (AttemptRecord),
current status (StatusRecord), validated results (ResultRecord),
manual-step acknowledgments (ManualAckRecord), and the fan-in documents a
consumer was last handed (CollectedInputsRecord).
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import ClassVar, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from metaproc.ids import require_typed_id, typed_id_pattern
from metaproc.models.authored import StepStatus


class StepState(StrEnum):
    """Per-step state surfaced to operators by ``metaproc status``.

    Single source of truth for the five-state vocabulary:

    - ``current``: completed, outputs valid, fingerprint matches the
      current process definition.
    - ``stale``: completed, outputs valid, but the current step
      fingerprint differs from the recorded one (operator edited the
      runbook since the last completion).
    - ``invalidated``: a prior completion record was renamed ``.stale`` by
      ``--force``, a fingerprint cascade, or a changed collected input, and no
      ``status.yaml`` has been written beside it since — the step will rerun. Once
      the re-run writes a new ``status.yaml``, the leftover ``.stale`` is the
      record of a past invalidation and the step reads by its new record.
    - ``missing``: never started, or started and failed without a
      recorded completion.
    - ``in_flight``: actively running.
    """

    current = "current"
    stale = "stale"
    invalidated = "invalidated"
    missing = "missing"
    in_flight = "in_flight"


class OutputFailureKind(StrEnum):
    """What went wrong with a declared output, from facts validation already has.

    This is the only judgement the framework makes about a contract failure.
    It carries no severity and no ownership: whether a ``structural`` failure is
    worth retrying, or whose fault it is, is the domain's to say (see
    ``metaproc-design.md``, "QA and Validation").

    Subdivides ``FailureClass.INVALID_OUTPUT``, which aggregates all of these
    into one bucket for operator-facing counts.
    """

    missing = "missing"
    """The declared file or directory is not there."""

    empty = "empty"
    """A directory output exists with no content — the silent-success case."""

    unreadable = "unreadable"
    """Present but undecodable: bad frontmatter, invalid UTF-8."""

    structural = "structural"
    """The JSON Schema pass refused it."""

    semantic = "semantic"
    """A model validator refused it — the shape parsed, the rules did not hold."""


class OutputFailure(BaseModel):
    """One declared output that failed validation, with what refused it.

    Carries softschema's stable vocabulary through Metaproc's existing fields:
    ``invariant`` is the structural error code or semantic validator,
    ``location`` is the complete affected path, and ``message`` is the text
    softschema produced.
    """

    output: str
    """The declared output name from the process spec."""

    path: str
    """Rendered artifact path."""

    contract: str | None = None
    """Contract id, when the output declared one."""

    kind: OutputFailureKind
    invariant: str | None = None
    location: str | None = None
    message: str
    """Human text, exactly as it has always appeared after the filename."""

    def summary(self) -> str:
        """Render the one-line form that ``StatusRecord.error`` has always held."""
        return f"{Path(self.path).name}: {self.message}"


class StatusRecord(BaseModel):
    """Per-item harness-owned status — written to .state/status.yaml."""

    run_id: str
    step_id: str
    item: dict[str, str]
    state: StepStatus
    attempt: int = 1
    attempt_id: str | None = Field(default=None, pattern=typed_id_pattern("att"))
    generation: int = Field(default=1, ge=1)
    fence_epoch: int = Field(default=0, ge=0)
    started_at: str = ""
    completed_at: str | None = None
    last_heartbeat_at: str | None = None
    error: str | None = None
    failure_class: str | None = None
    """Operational class of the failure, when there is one.

    A contract failure is placed by ``output_failures``; an operational one has no
    structured record, so without this the durable record can only offer the message.
    Design test 17 asks that every failed attempt name its layer and class, and this is
    the half of that answer the per-item record owes.
    """

    output_failures: list[OutputFailure] = Field(default_factory=list)

    """Structured form of a contract failure, when ``error`` describes one.

    ``error`` stays as written so existing readers keep working; this is what
    lets a reader ask which invariant refused which output without parsing it.
    """


class AttemptRecord(BaseModel):
    """Records what was launched — written to .state/attempt.yaml."""

    run_id: str
    step_id: str
    item: dict[str, str]
    params: dict[str, str] = Field(default_factory=dict)
    inputs: dict[str, str] = Field(default_factory=dict)
    outputs: dict[str, str] = Field(default_factory=dict)
    runtime: dict[str, object] = Field(default_factory=dict)
    step_hash: str | None = None


class AttemptDisposition(StrEnum):
    """Scheduler meaning of one completed execution attempt."""

    succeeded = "succeeded"
    retryable = "retryable"
    permanent = "permanent"
    cancelled = "cancelled"
    lost = "lost"


class TaskAttemptAnomaliesRecord(BaseModel):
    """Accepted irregularities stored beside one backward-compatible attempt fact."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["metaproc:TaskAttemptAnomalies/0.1"] = Field(
        default="metaproc:TaskAttemptAnomalies/0.1", alias="schema"
    )
    attempt_id: str = Field(pattern=typed_id_pattern("att"))
    anomalies: list[str] = Field(min_length=1)


class TaskAttemptRecord(BaseModel):
    """One durable attempt, retained after later attempts start.

    The record is created before launch and may be rewritten exactly once to add its
    terminal disposition. A terminal record is immutable. The direct ``attempt.yaml``
    beside it remains the legacy latest-launch snapshot; this record is the attempt
    history used by replay and the task scheduler.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["metaproc:TaskAttemptRecord/0.1"] = Field(
        default="metaproc:TaskAttemptRecord/0.1", alias="schema"
    )
    attempt_id: str = Field(pattern=typed_id_pattern("att"))
    run_id: str
    step_id: str
    item_key: str | None = None
    item: dict[str, str] = Field(default_factory=dict)
    scope_path: list[str] = Field(default_factory=list)
    generation: int = Field(default=1, ge=1)
    fence_epoch: int = Field(default=0, ge=0)
    attempt_number: int = Field(ge=1)
    started_at: str
    disposition: AttemptDisposition | None = None
    ended_at: str | None = None
    failure_class: str | None = None
    error: str | None = None
    output_failures: list[OutputFailure] = Field(default_factory=list)
    _anomalies: list[str] = PrivateAttr(default_factory=list)
    """Accepted irregularities: the attempt succeeded, but not cleanly.

    Distinct from every other terminal field here, all of which describe an attempt that
    failed. An anomaly is the record of a judgment call the harness made in the
    attempt's favor — an agent whose declared outputs all validate but whose process
    exited nonzero is the case this exists for.

    It has to be durable rather than progress output. Progress is suppressible and
    unaddressable, so the one signal that a step passed only because a rule was relaxed
    would be missing from exactly the artifact an operator reads after the fact, and
    replay would show a clean success. A succeeded attempt may carry these; they are not
    failure fields and do not make one.
    """

    @model_validator(mode="after")
    def _terminal_fields_move_together(self) -> Self:
        if (self.disposition is None) != (self.ended_at is None):
            raise ValueError("disposition and ended_at must either both be set or both be absent")
        has_failure = bool(self.failure_class or self.error or self.output_failures)
        if self.disposition is None and has_failure:
            raise ValueError("live attempt cannot carry terminal failure fields")
        if self.disposition is AttemptDisposition.succeeded and has_failure:
            raise ValueError("succeeded attempt cannot carry terminal failure fields")
        return self

    @property
    def anomalies(self) -> list[str]:
        """Accepted irregularities loaded from the attempt-owned sidecar."""
        return list(self._anomalies)

    def with_anomalies(self, anomalies: list[str]) -> Self:
        """Return an in-memory projection carrying its separately stored anomalies."""
        projected = self.model_copy(deep=True)
        projected._anomalies = list(anomalies)
        return projected


ITEM_INPUT_DIRECTORY = "directory"
"""``ItemInputDigests.inputs`` value for a directory input, whose content is not hashed."""

ITEM_INPUT_ABSENT = "absent"
"""``ItemInputDigests.inputs`` value for an optional input that did not exist."""

ITEM_INPUT_UNREADABLE = "unreadable"
"""``ItemInputDigests.inputs`` value for an input file that could not be read."""


class ItemInputDigests(BaseModel):
    """What one mapped code item read, recorded in ``result.yaml`` when it completes.

    A step fingerprint describes the step, not its items, so an item whose roster row
    or input file changed under the same key would otherwise be reused on resume. A
    resume recomputes these digests and re-runs the item when any differs.
    """

    item_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    """Digest of the item's bound roster fields, with checkout paths made relative."""

    inputs: dict[str, str] = Field(default_factory=dict)
    """Each declared input's content SHA-256, keyed by input name.

    A directory is recorded as ``directory``, an absent optional input as ``absent``,
    and a file that could not be read as ``unreadable``; none of those hash content.
    The fan-out source, the step's own outputs, ``collect:`` inputs, and streams are
    left out.
    """


RepeatStopReason = Literal["until", "max_iterations", "max_duration_s", "deadline", "latest_start"]


class RepeatRecord(BaseModel):
    """Committed progress of a repeated scalar task in a process run."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["metaproc:Repeat/0.1"] = Field(default="metaproc:Repeat/0.1", alias="schema")
    run_id: str
    step_id: str
    step_hash: str
    started_at: AwareDatetime
    completed: int = Field(default=0, ge=0)
    last_attempt_id: str | None = Field(default=None, pattern=typed_id_pattern("att"))
    deadline: AwareDatetime | None = None
    stop_reason: RepeatStopReason | None = None


class ResultRecord(BaseModel):
    """Validated outcome — written to .state/result.yaml after output check."""

    run_id: str
    step_id: str
    attempt_id: str | None = Field(default=None, pattern=typed_id_pattern("att"))
    state: StepStatus
    validated: bool
    outputs: dict[str, str] = Field(default_factory=dict)
    published_at: str = ""
    step_hash: str | None = None
    repeat_done: bool | None = None
    repeat_latest_start: AwareDatetime | None = None
    repeat_producers: dict[str, str] | None = None
    repeat_digests: dict[str, str] | None = None
    item_inputs: ItemInputDigests | None = None
    """Input digests of a mapped code item, or ``None`` for any other task and for a
    result written before this field existed, which keeps its key-based reuse."""

    @field_validator("repeat_producers")
    @classmethod
    def _validate_repeat_producers(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        for output_name, producer_id in value.items():
            try:
                require_typed_id(producer_id, "att")
            except ValueError as exc:
                raise ValueError(
                    f"repeat_producers[{output_name!r}] must be a valid attempt ID: {exc}"
                ) from exc
        return value


class ManualAckRecord(BaseModel):
    """Operator acknowledgment for a manual step — written to .state/manual-ack.yaml."""

    run_id: str
    step_id: str
    operator: str
    acknowledged_at: str
    note: str | None = None


class CollectedInput(BaseModel):
    """One fan-in document as a consumer was handed it."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    upstream_step: str
    """The mapped step whose per-item outcomes the document reports."""

    path: str
    """Rendered path the document was written to."""

    outcomes_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    """The document's one digest, of its outcome projection: the upstream step, the
    totals, and each item's key, state and success. Error wording and attempt log
    paths are not part of it, so an item that fails again with a different message or
    a new log does not count as a change, while an item that changes state does."""


class CollectedInputsRecord(BaseModel):
    """The ``collect:`` inputs last delivered to a step — ``collected-inputs.yaml``.

    Written in the step's task state directory each time the orchestrator
    materializes the step's fan-in documents, before the step runs. A later run
    against the same ``RUN_ID`` rebuilds each document from durable per-item
    state and compares its one digest, of the outcome projection (upstream step,
    totals, and each item's key, state and success; error wording and log paths
    are not part of it): a difference means the step last ran over outcomes that
    no longer hold, so the step (with a composite's own child steps) re-runs and
    its downstream steps are invalidated. A step with no record (one that last
    ran before the record existed) is not invalidated by this rule. A record that
    is present but cannot be read, including one that does not validate, counts as
    changed.

    Kept apart from ``fingerprint_step``, which is definition-only: the run plan
    publishes fingerprints at launch, and the collected documents are execution
    state that changes as mapped items finish.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["metaproc:CollectedInputs/0.1"] = Field(
        default="metaproc:CollectedInputs/0.1", alias="schema"
    )
    run_id: str
    step_id: str
    recorded_at: str
    inputs: dict[str, CollectedInput]
    """Keyed by the consumer's declared input name."""


INPUT_BINDINGS_CONTRACT = "metaproc:InputBindings/0.1"
INPUT_BINDINGS_ENVELOPE = "input_bindings"


class InputBinding(BaseModel):
    """One input a scope binds to one value for its whole life."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    on_change: Literal["new_run"]
    """The policy that established the binding; the only one that binds."""

    value: str | None = None
    """The value the scope resolved when it bound the input; ``None`` when it was unset."""


class InputBindingsRecord(BaseModel):
    """The inputs one scope binds — ``input-bindings.yaml`` in the scope's ``.state/``.

    Written when the scope is first entered: by ``run-process`` when it creates a run,
    and by the orchestrator when it first prepares a composite child scope. Each entry
    is keyed by the input's logical name, whatever ``param`` alias the operator spells
    it with, and holds the value the scope resolved and the policy that bound it. Every
    later entry into the scope compares its resolved values against this record before
    it writes anything, and refuses when a bound value differs; an input the process no
    longer binds is released, and one it newly binds is adopted, each recorded as a
    ``launch_config_change``. A scope whose process binds no input has no record.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Literal["metaproc:InputBindings/0.1"] = Field(
        default=INPUT_BINDINGS_CONTRACT, alias="schema"
    )
    run_id: str = Field(min_length=1)
    """The scope's record identity: ``<process>/<RUN_ID>`` at the root, the child
    record id below it, as ``run-plan.yaml`` carries it."""

    scope_path: list[str] = Field(default_factory=list)
    bindings: dict[str, InputBinding] = Field(default_factory=dict)
    """Keyed by the input's logical name."""


# ── Generic map-reduce item models ────────────────────────────────


class MapItem(BaseModel):
    """One item in a fan-out source file.

    Has no hardcoded fields — all fields accepted via extra="allow".
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="allow")


class MapItemsFrontmatter(BaseModel):
    """Generic frontmatter for a fan-out source file."""

    items: list[MapItem] = Field(default_factory=list)

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="allow")


# ── Envelope wrappers ─────────────────────────────────────────

# ProcessEnvelope lives in metaproc.io.frontmatter to avoid circular imports.


# ── Terminal status registry ─────────────────────────────────────

_TERMINAL_STATUSES: set[str] = {"completed", "cached"}


def register_terminal_statuses(statuses: frozenset[str]) -> None:
    """Register additional terminal statuses for local/manual callers."""
    _TERMINAL_STATUSES.update(statuses)


def get_terminal_statuses() -> frozenset[str]:
    """Return the merged set of terminal statuses from all domains."""
    statuses = set(_TERMINAL_STATUSES)
    try:
        from metaproc.plugins.discovery import (  # noqa: PLC0415 -- guarded import (optional dep / circular)
            get_plugin_registry,
        )
    except ImportError:
        return frozenset(statuses)
    statuses.update(get_plugin_registry().terminal_statuses)
    return frozenset(statuses)
