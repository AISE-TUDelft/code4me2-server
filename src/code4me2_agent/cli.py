from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

# Standard library only at module level: ``--version`` and ``--self-check`` must
# run even when Windows App Control blocks a third-party native module (the
# self-check names that file). ``main`` imports the ACP runtime after them.
from code4me2_agent._build_version import RUNTIME_VERSION
from code4me2_agent.config import (
    AdapterConfig,
    AgentConfig,
    CommandConfig,
    MemoryWindowConfig,
    OpenAICompatibleProviderConfig,
)

DEFAULT_CONFIG_PATH = os.path.expanduser("~/.code4me/agent-config.json")
DEFAULT_ACP_JSON_PATH = os.path.expanduser("~/.code4me/acp.json")
SUPPORTED_MANAGED_PLATFORMS = {"darwin", "linux", "win32"}

# Scaffold written by `code4me2-agent init`. Deliberately specifies no model,
# provider or API key: those come from the agent profile the backend assigns
# (GET /api/acp/agent-config), so hardcoding them here would let a stale local
# file silently override a study assignment.
#
# `max_iterations` and the blocked commands are also server-overridable — the
# values here only apply before the first successful authentication.
DEFAULT_AGENT_CONFIG: dict[str, object] = {
    "adapter": {
        "name": "openai_compatible_react",
        "max_iterations": 10,
        "provider": {
            # Route model calls through the backend by default. The assigned
            # profile switches this to a direct provider when it names a
            # base_url of its own.
            "kind": "code4me_backend",
            # base_url / model / api_key_env intentionally omitted — supplied
            # by the backend's agent-config after authentication.
        },
        "memory_window": {
            "scope": "session",
            "strategy": "token_window",
            "max_messages": 20,
            "max_tokens": 32000,
        },
    },
    "commands": {
        # Programs the agent may not run; any other installed program can run
        # (each command still needs the user's approval under per-step
        # approval). The server's agent-config replaces this list once one is
        # configured.
        "denylist": [],
    },
    "telemetry": {
        "trace_path": ".code4me/acp-trace.jsonl",
        # Local JSONL trace detail. Note this does NOT control what the server
        # stores: content persistence is decided server-side from the user's
        # store_agent_content preference, regardless of this flag.
        "raw_capture_enabled": True,
    },
}

DEFAULT_ACP_JSON: dict[str, object] = {
    "default_mcp_settings": {
        "use_idea_mcp": True,
        "use_custom_mcp": True,
    },
    "agent_servers": {
        "Code4Me Agent": {
            "command": "code4me2-agent",
            "args": [],
        },
    },
}


def _resolve_agent_command() -> str:
    current_command = Path(sys.argv[0]).name
    if current_command:
        resolved_command = shutil.which(current_command)
        if resolved_command:
            return resolved_command

    for command in ("code4me2-agent",):
        resolved_command = shutil.which(command)
        if resolved_command:
            return resolved_command

    return sys.argv[0] or "code4me2-agent"


def _build_acp_json() -> dict[str, object]:
    acp_json = json.loads(json.dumps(DEFAULT_ACP_JSON))
    acp_json["agent_servers"]["Code4Me Agent"]["command"] = _resolve_agent_command()
    return acp_json


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the Code4Me ACP agent over stdio.")
    parser.add_argument(
        "--config",
        default=DEFAULT_CONFIG_PATH,
        help="Path to agent config JSON file (default: ~/.code4me/agent-config.json).",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Install default config files to ~/.code4me/ and print setup instructions.",
    )
    parser.add_argument(
        "--managed",
        action="store_true",
        help="Run using the authenticated Code4Me IDE bridge and hosted backend.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print the packaged runtime version and exit.",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Check runtime dependencies and platform support without changing files.",
    )
    parser.add_argument(
        "--probe-backend",
        metavar="BASE_URL",
        help=(
            "GET <BASE_URL>/api/health once, without a credential, over the runtime's own TLS "
            "and User-Agent; print one JSON line and exit 0 only on HTTP 200 from the backend."
        ),
    )
    return parser


def configure_logging() -> None:
    level_name = os.environ.get("CODE4ME_AGENT_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _do_setup() -> None:
    config_dir = Path("~/.code4me").expanduser()
    config_dir.mkdir(parents=True, exist_ok=True)

    agent_config_path = config_dir / "agent-config.json"
    if not agent_config_path.exists():
        agent_config_path.write_text(json.dumps(DEFAULT_AGENT_CONFIG, indent=2) + "\n")
        print(f"Created {agent_config_path}")
    else:
        print(f"Already exists: {agent_config_path} (skipped)")

    acp_json_path = DEFAULT_ACP_JSON_PATH
    if not os.path.exists(acp_json_path):
        with open(acp_json_path, "w") as f:
            json.dump(_build_acp_json(), f, indent=2)
            f.write("\n")
        print(f"Created {acp_json_path}")
    else:
        print(f"Already exists: {acp_json_path} (skipped)")

    print()
    print("Setup complete. To use the Code4Me agent in JetBrains AI Assistant:")
    print("  1. Make sure JetBrains AI Assistant points to the acp.json above")
    print("     (Settings → Tools → AI Assistant → Custom Agent Server)")
    print("  2. Restart IntelliJ")
    print("  3. Run: docker compose -f docker-compose.dev-arm.yaml up")
    print("  4. Assign an agent profile in the backend (it selects the model/provider;")
    print("     the agent has no local model default)")
    print("  5. Run: ./gradlew runIde")


def main(argv: list[str] | None = None) -> None:
    configure_logging()
    args = build_parser().parse_args(argv)

    if args.version:
        print(_runtime_version())
        return

    if args.self_check:
        raise SystemExit(_self_check())

    if args.probe_backend is not None:
        from code4me2_agent.edge_probe import main as probe_backend

        raise SystemExit(probe_backend(args.probe_backend))

    if args.setup:
        _do_setup()
        sys.exit(0)

    import asyncio

    if _windows_host():
        _load_native_modules()

    from code4me2_agent.acp_runtime import run_acp_stdio

    config = _managed_config() if args.managed else AgentConfig.from_file(args.config)
    asyncio.run(run_acp_stdio(config))


def _windows_host() -> bool:
    """Whether the agent runs on Windows (a seam for the tests)."""
    return os.name == "nt"


def _load_native_modules() -> None:
    """Windows: load the native leaves the self-check checks, retrying a refused one.

    Smart App Control may refuse an unsigned ``.pyd`` the first time it sees it and
    allow it seconds later. The self-check waits for that; a chat start gets the same
    retries here (``self_check.import_modules``), before the ACP runtime imports these
    modules. A module still refused then fails the runtime import, as before.
    """
    from code4me2_agent.self_check import SLOW_IMPORT_SECONDS, import_modules, native_leaves

    leaves = [(module, ()) for module in native_leaves(windows=True)]
    started = time.monotonic()
    outcome = import_modules(leaves, windows=True)
    elapsed = time.monotonic() - started
    logger = logging.getLogger(__name__)
    if elapsed >= SLOW_IMPORT_SECONDS:
        # Before the ACP ``initialize`` answer: the IDE waits this long for the agent.
        slow = ", ".join(f"{entry['module']} {entry['seconds']} s" for entry in outcome.slow())
        logger.info(
            "Loading the native modules took %.1f s%s.", elapsed, f" ({slow})" if slow else ""
        )
    for entry in outcome.retried:
        logger.warning(
            "Windows Application Control refused %s at first; it loaded %s s later.",
            entry["module"],
            entry["waited_seconds"],
        )
    for entry in outcome.reimported:
        logger.warning(
            "Loading %s failed at first (%s: %s); it loaded when imported again.",
            entry["module"],
            entry["code"],
            entry["error"],
        )
    for failure, _ in outcome.failures:
        logger.warning(
            "Could not load %s (%s): %s", failure["module"], failure["code"], failure["error"]
        )
    if outcome.not_checked:
        logger.warning(
            "Stopped retrying Windows Application Control refusals; not loaded first: %s.",
            ", ".join(outcome.not_checked),
        )


def _runtime_version() -> str:
    return RUNTIME_VERSION


def _managed_config() -> AgentConfig:
    # Bootstrap only: no tool is available (allowed_tools is empty) until the
    # assigned run policy, including its blocked commands, is applied.
    workspace = Path.cwd().resolve()
    return AgentConfig(
        workspace_root=workspace,
        trace_path=workspace / ".code4me" / "acp-trace.jsonl",
        session_id="managed-bootstrap",
        raw_capture_enabled=False,
        store_agent_content=False,
        commands=CommandConfig(),
        adapter=AdapterConfig(
            name="openai_compatible_react",
            max_iterations=1,
            memory_window=MemoryWindowConfig(
                scope="session", strategy="token_window", max_messages=20, max_tokens=32000
            ),
            provider=OpenAICompatibleProviderConfig(kind="managed_backend"),
        ),
        allowed_tools=frozenset(),
        managed_mode=True,
    )


def _self_check() -> int:
    """Print the self-check JSON (see ``code4me2_agent.self_check``) and return the exit code."""
    from code4me2_agent.self_check import run_self_check

    checks, exit_code = run_self_check(
        runtime_version=_runtime_version(), supported_platforms=SUPPORTED_MANAGED_PLATFORMS
    )
    # ASCII-only JSON: a localized Windows error text survives any console code page.
    print(json.dumps(checks, sort_keys=True), flush=True)
    return exit_code


if __name__ == "__main__":
    main()
