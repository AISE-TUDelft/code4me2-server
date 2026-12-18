"""Pydantic v2 contracts for resolved agent distributions."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - pydantic resolves model annotations at runtime
from typing import Optional
from uuid import UUID  # noqa: TC003 - pydantic resolves model annotations at runtime

from pydantic import BaseModel, ConfigDict, Field

_BASE_CONFIG = ConfigDict(extra="forbid")


class ResolvedAgentConfig(BaseModel):
    """Non-secret agent profile projection resolved for study arms."""

    model_config = _BASE_CONFIG

    profile_id: UUID
    name: str
    model: str
    framework_version: str
    tools_json: str
    approval_policy: str
    max_steps: int
    temperature: Optional[float] = None
    max_context_tokens: Optional[int] = None
    connection_id: Optional[UUID] = None
    connection_label: Optional[str] = None
    funding_owner_user_id: Optional[UUID] = None


class ResolvedDistribution(BaseModel):
    """Resolved, non-secret pin of an agent profile distribution."""

    model_config = _BASE_CONFIG

    distribution_id: UUID
    distribution_mode: str = "PACKAGED"
    release_id: Optional[str] = None
    agent_id: Optional[str] = None
    version: Optional[str] = None
    agent_package: Optional[str] = None
    agent_command: Optional[str] = None
    agent_command_args: list[str] = Field(default_factory=list)
    artifact_digest: Optional[str] = None
    verified: bool = False
    resolved_at: Optional[datetime] = None
    agent_config: Optional[ResolvedAgentConfig] = None
