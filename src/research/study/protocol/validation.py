"""Resolution contracts for pinned agent releases and distributions."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 - pydantic resolves model annotations at runtime
from typing import Optional
from uuid import UUID  # noqa: TC003 - pydantic resolves model annotations at runtime

from pydantic import BaseModel, ConfigDict, Field

from .enums import ReleaseResolutionStatus
from .models import ResolvedAgentConfig, ResolvedDistribution


class ReleaseResolution(BaseModel):
    """Outcome of resolving one pinned agent release."""

    model_config = ConfigDict(extra="forbid")

    status: ReleaseResolutionStatus
    agent_id: str
    release_id: Optional[str] = None
    version: Optional[str] = None
    artifact_digest: Optional[str] = None
    distribution_mode: str = "PACKAGED"
    message: Optional[str] = None


class DistributionResolution(BaseModel):
    """Resolved, non-secret view of one distribution (an ``AgentProfile``)."""

    model_config = ConfigDict(extra="forbid")

    found: bool = False
    distribution_id: Optional[UUID] = None
    distribution_mode: str = "PACKAGED"
    release_id: Optional[str] = None
    agent_id: Optional[str] = None
    version: Optional[str] = None
    artifact_digest: Optional[str] = None
    agent_package: Optional[str] = None
    agent_command: Optional[str] = None
    agent_command_args: list[str] = Field(default_factory=list)
    verified: bool = False
    release_status: ReleaseResolutionStatus = ReleaseResolutionStatus.NOT_FOUND
    message: Optional[str] = None
    agent_config: Optional[ResolvedAgentConfig] = None

    def to_frozen(self, *, resolved_at: Optional[datetime] = None) -> ResolvedDistribution:
        """Return an immutable snapshot of this resolved distribution."""
        return ResolvedDistribution(
            distribution_id=self.distribution_id or UUID(int=0),
            distribution_mode=self.distribution_mode,
            release_id=self.release_id,
            agent_id=self.agent_id,
            version=self.version,
            agent_package=self.agent_package,
            agent_command=self.agent_command,
            agent_command_args=list(self.agent_command_args),
            artifact_digest=self.artifact_digest,
            verified=self.verified,
            resolved_at=resolved_at,
            agent_config=self.agent_config,
        )
