"""Public response contracts for the broker's JSON messages.

Use these as OpenAPI response descriptions only. The runner can add fields
independently of the web service, including optional live activity.
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    model_config = ConfigDict(extra="allow")


class RunningCandidate(Message):
    unit: str | None = None
    candidate: str
    container: str
    started: datetime
    duration_s: int
    log_url: str


class Health(Message):
    status: str
    running: list[RunningCandidate]
    runtime: dict


class RunRecord(Message):
    run_id: str | None = None
    audit_url: str | None = None
    partial: bool | None = None
    candidate: str
    started: datetime
    stage: str
    log_url: str
    status: Literal["running", "finished", "failed", "incomplete"]
    finished: datetime | None = None
    exit_code: int | None = None


class EventLog(Message):
    candidate: str | None
    log: str | None
    lines: list[str]
    runs: list[RunRecord] | None = None


class BlenderClient(Message):
    from_stage: int
    required: bool


class PlotProfile(Message):
    template: bool = Field(False, description="A reusable runner for creating candidates without copying an existing plot.")
    name: str
    images: dict[str, str]
    access: dict[str, dict]
    blender_mcp: dict[str, BlenderClient]


class MapOption(Message):
    id: str
    name: str
    plots: list[str]  # Unassigned plots across all projects using this map.


class PlotOptions(Message):
    maps: list[MapOption] = []
    profiles: list[PlotProfile]
    areas: list[str] | None = None


class Candidate(Message):
    enabled: bool = Field(default=True, description="Disabled candidates retain their settings but release the plot and cannot run.")
    map_id: str | None = None
    name: str
    plot: str
    default_access: str = "litellm_api"
    model: str
    stage: int
    checked_stages: list[int] | None = Field(None, description="Stages requiring manual selection and external acceptance.")
    planned_stages: list[int] = Field(description="Stage 0 and saved candidate stages, independent of available project prompts.")
    data_available: bool
    stage_blender_mcp: dict[str, bool] = {}
    stage_platform: dict[str, str] = {}


class Execution(Message):
    type: Literal["systemd-oneshot"]
    user: Literal[True]
    collect: Literal[True]
    resume_monitoring: Literal[True]


class Project(Message):
    display_name: str | None = None
    maps: list[MapOption] = []
    execution: Execution | None = None
    name: str
    session_mode: Literal["persistent", "ephemeral"]
    has_prompt: bool
    stages: list[int]
    candidates: list[Candidate]


class ProjectPrompt(Message):
    text: str
    revision: str
    variables: dict[str, str]
    env_revision: str


class LoopState(Message):
    stage_range: dict[str, int] | None = None
    status: str
    id: str | None = None
    phase: str | None = None
    active_runs: list[dict] | None = None
    direct_runs: list[dict] | None = None
    recent: list[dict] | None = None
    deselected: list[dict[str, str]] | None = None


class BenchmarkMap(Message):
    status: Literal["idle", "running"]
    setup: dict
    runs: list[dict]
    loop: LoopState


class View(Message):
    id: str
    label: str


class Gallery(Message):
    name: str
    cand: str
    can_refresh: bool
    views: list[View]
    revision: str | None = None
    finished: datetime | None = None
    stage: str | None = None
    model: str | None = None
    kind: Literal["live", "preview", "export"] | None = None


class PreviewStatus(Message):
    status: Literal["current", "newer", "no_snapshot", "rendering"]
    revision: str | None = None
    error: str | None = None
    message: str | None = None


class AuditEvent(Message):
    at: datetime
    kind: str
    action: str
    status: str


class Recheck(Message):
    run_id: str
    candidate: str
    stage: str
    log_url: str


class Verdict(Message):
    run_id: str
    profile: str | None = None
    access: str | None = None
    platform: str | None = None
    thinking: str | None = None
    include_stage_prompt: bool | None = None
    decision: str | None = None
    rounds: int | None = None
    model: str
    stage: int
    status: Literal["accepted", "rejected", "no_change", "error"]
    reason: str
    task: str
    changed: dict[str, int]
    answers: list[dict]
    pending: bool
    stop: bool


class AuditSummary(Message):
    checker: Verdict | None = None


class RunAudit(Message):
    run_id: str
    summary: AuditSummary
    events: list[AuditEvent]
    total: int
    offset: int
    next_offset: int | None
    previous_offset: int | None
