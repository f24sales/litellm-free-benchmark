"""Public checker policy. Host credentials and execution paths are never project options."""
from hashlib import sha256
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

Stage = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]*)$")]
Candidate = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")]
Criterion = Annotated[str, Field(max_length=4000)]


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    profile: Candidate = Field("litellm-free", description="Runner template or installed profile from choices.")
    platform: Literal["pi", "vibe", "hermes"] = "pi"
    access: Candidate = "litellm_api"
    model: str = Field("", max_length=180, pattern=r"^[a-zA-Z0-9_./:@~-]*$", description="Vision model from this access.")
    include_stage_prompt: bool = Field(True, description="Include stage text as reference material.")
    decision: Literal["strict", "stage_priority"] = Field("strict", description="Require no important regression or prioritize the stage objective.")
    instructions: Criterion = Field("", description="Optional additional guidance for every comparison.")
    thinking: Literal["none", "off", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    rounds: Literal[1, 2] = Field(2, description="Two independent comparisons reverse A and B.")
    min_changed_blocks: int = Field(1, ge=1)
    max_rejects_in_row: int = Field(2, ge=1)
    timeout_seconds: int = Field(300, ge=1, le=3600)

    @field_validator("rounds", mode="before")
    @classmethod
    def validate_rounds(cls, value):
        if type(value) is not int:
            raise ValueError("Choose one or two rounds.")
        return value


class Overrides(Options):
    criteria: dict[Stage, Criterion] = {}
    stages: dict[Stage, Options] = Field(default_factory=dict, description="Only explicitly supplied fields override defaults.")


class Policy(Overrides):
    candidates: dict[Candidate, Overrides] = {}

    def resolve(self, candidate, stage):
        key = str(stage)
        local = self.candidates.get(candidate, Overrides())
        values = self.model_dump(include=set(Options.model_fields))
        for layer in (self.stages.get(key), local, local.stages.get(key)):
            if layer:
                values.update(layer.model_dump(exclude_unset=True, include=set(Options.model_fields)))
        values["criteria"] = local.criteria.get(key, self.criteria.get(key, ""))
        return values

    @model_validator(mode="after")
    def require_model(self):
        for candidate in ["", *self.candidates]:
            local = self.candidates.get(candidate, Overrides())
            for stage in {"*", *self.stages, *local.stages}:
                effective = self.resolve(candidate, stage)
                if effective["enabled"] and not effective["model"]:
                    raise ValueError("Enabled checkers require a vision model.")
        return self

    def public(self):
        # Expanding nested defaults would turn inherited values into explicit overrides.
        return {**self.model_dump(include=set(Options.model_fields)), "criteria": {}, "stages": {},
                "candidates": {}, **self.model_dump(exclude_unset=True)}


class Choice(BaseModel):
    profile: str
    platform: str
    access: str
    label: str
    models: list[str]
    thinking: list[str] | None


class Settings(BaseModel):
    choices: list[Choice]
    config: Policy
    revision: str


class Edit(BaseModel):
    config: Policy
    expected: str = Field(description="Revision from GET. Stale edits return HTTP 409.")


def read(name):
    from . import runner
    path = runner.PROJECTS / runner.safe_id(name) / "checker.json"
    if path.is_symlink():
        raise HTTPException(409, "Invalid checker settings path")
    data = path.read_bytes() if path.exists() else b"{}"
    try:
        return path, Policy.model_validate_json(data), sha256(data).hexdigest()
    except ValidationError:
        raise HTTPException(409, "Invalid checker settings") from None


def settings(name, config=None, expected=None):
    from . import runner, oneshot, checker_profiles
    # Keep network discovery outside the scheduling lock. Recheck the revision before writing.
    profiles = checker_profiles.choices(runner.load_project(name))
    with runner._lock:
        runner.load_project(name)
        path, policy, revision = read(name)
        if config is not None:
            if revision != expected:
                raise HTTPException(409, "Checker settings changed. Reload before saving.")
            policy = Policy.model_validate(config)
            checker_profiles.validate(policy, profiles)
            path.parent.mkdir(parents=True, exist_ok=True)
            oneshot.write(path, policy.public())
            _, policy, revision = read(name)
        return dict(config=policy.public(), revision=revision, choices=profiles)


def effective(name, candidate, stage):
    return read(name)[1].resolve(candidate, stage)
