"""The Code4Me ACP agent runtime.

The public names below load on first use (PEP 562). Importing the package, or
``code4me2_agent.cli`` for ``--version`` and ``--self-check``, must not load a
third-party native module: when Windows App Control blocks one of those files,
the self-check has to run and name the file instead of dying in this import.
The ``from ... import`` statements stay static so PyInstaller still finds them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code4me2_agent.adapters import AdapterResult, AgentAdapter, create_agent_adapter
    from code4me2_agent.command_tools import WorkspaceCommandTools
    from code4me2_agent.config import AgentConfig
    from code4me2_agent.echo import EchoAgentCore, EchoPromptResult
    from code4me2_agent.file_tools import WorkspaceFileTools

__all__ = [
    "AdapterResult",
    "AgentAdapter",
    "AgentConfig",
    "EchoAgentCore",
    "EchoPromptResult",
    "WorkspaceFileTools",
    "WorkspaceCommandTools",
    "create_agent_adapter",
]


def __getattr__(name: str) -> Any:
    if name in ("AdapterResult", "AgentAdapter", "create_agent_adapter"):
        from code4me2_agent import adapters as module
    elif name == "WorkspaceCommandTools":
        from code4me2_agent import command_tools as module
    elif name == "AgentConfig":
        from code4me2_agent import config as module
    elif name in ("EchoAgentCore", "EchoPromptResult"):
        from code4me2_agent import echo as module
    elif name == "WorkspaceFileTools":
        from code4me2_agent import file_tools as module
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
