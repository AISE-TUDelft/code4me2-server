#!/usr/bin/env python3
"""
FastAPI Application Entry Point for Code4Me V2 API

This module sets up a FastAPI server with CORS middleware, rate limiting,
logging configuration, and lifecycle management for the Code4Me V2 application.

Usage:
    python main.py

Environment:
    Requires .env file with configuration variables.
    See Code4meV2Config for required environment variables.

Author: Your Name
Version: 1.0.0
"""

import ipaddress
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import AsyncGenerator, Dict, Optional

from dotenv import load_dotenv

# Load the deployment `.env` BEFORE any router is imported: several modules
# (the research bootstrap signer, provider settings) read their environment at
# import time, and an operator-supplied variable must never be shadowed by a
# late `.env` load. Explicit environment variables win over the file.
load_dotenv()

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.responses import Response  # noqa: E402

from App import App  # noqa: E402
from backend.classic_models_gate import ClassicModelsGate  # noqa: E402
from backend.Responses import JsonResponseWithStatus, TooManyRequests  # noqa: E402
from backend.routers import router  # noqa: E402
from backend.routers.research.bootstrap import signing_secret  # noqa: E402
from Code4meV2Config import Code4meV2Config  # noqa: E402

# Global configuration
config = Code4meV2Config()


def configure_logging() -> None:
    """
    Configure logging for the application.

    Sets up logging with INFO level, timestamp format, and console output.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler()],
        force=True,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    FastAPI lifespan context manager for startup and shutdown events.

    Args:
        app: The FastAPI application instance

    Yields:
        None: Control back to the application during its lifetime

    Note:
        Only initializes resources when not in test mode.
    """
    logging.info("Starting the server and initializing resources...")
    _app = App()
    try:
        yield
    finally:
        logging.warning("Shutting down the server and cleaning up resources...")
        _app.cleanup()


# Relay paths metered per enrollment (research budgets). See
# SimpleRateLimiter._get_rate_limit for why they get a higher per-IP floor.
METERED_INFERENCE_PATHS = frozenset(
    {
        "/api/research/inference/v1/chat/completions",
        "/api/agent/inference",
        "/api/acp/inference",
        "/api/acp/chat/completions",
    }
)
METERED_INFERENCE_DEFAULT_RATE_PER_HOUR = 20000

# Research-plane paths every enrolled participant calls continuously (session
# create/heartbeat/activity, telemetry uploads, bootstrap/capability refresh).
# They are authenticated by a signed capability or the account session and are
# bounded by the study's own heartbeat cadence, so they get the same high per-IP
# floor as the metered inference paths: a lab or office behind one NAT must not
# exhaust the default hourly quota with a handful of participants.
RESEARCH_PARTICIPANT_PATH_PREFIXES = (
    "/api/research/sessions",
    "/api/research/telemetry/batches",
    "/api/research/bootstrap",
)


def _parse_trusted_proxies(raw: Optional[str]) -> tuple[bool, frozenset[str]]:
    """Parse ``FORWARDED_ALLOW_IPS`` (uvicorn's variable, same semantics).

    Returns ``(trust_all, addresses)``. A ``*`` trusts every peer; otherwise the
    comma-separated addresses/networks are the only peers whose
    ``X-Forwarded-For`` header is believed. The default is loopback only.
    """
    value = (raw if raw is not None else "127.0.0.1").strip()
    if value == "*":
        return True, frozenset()
    entries = frozenset(entry.strip() for entry in value.split(",") if entry.strip())
    return False, entries


@lru_cache(maxsize=32)
def _compiled_trusted_networks(
    trusted: frozenset[str],
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks = []
    for entry in trusted:
        if "/" not in entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _is_trusted_proxy(peer: Optional[str], trust_all: bool, trusted: frozenset[str]) -> bool:
    if trust_all:
        return True
    if not peer:
        return False
    if peer in trusted:
        return True
    networks = _compiled_trusted_networks(trusted)
    if not networks:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(address in network for network in networks)


def resolve_client_address(
    peer: Optional[str],
    forwarded_for: Optional[str],
    *,
    trust_all: bool,
    trusted: frozenset[str],
) -> str:
    """The address a request should be rate-limited by.

    Behind a trusted reverse proxy the socket peer is always the proxy, so the
    real client is taken from ``X-Forwarded-For``: walking from the right, the
    first entry that is not itself a trusted proxy (the entry our own proxy
    appended is the one it saw on the wire; anything left of it is
    client-supplied and forgeable). An untrusted peer's header is ignored.

    With ``*`` every peer is trusted, so the only safe choice is the RIGHTMOST
    hop: the one the nearest proxy appended. The leftmost hop is whatever the
    client sent and would let it pick its own rate-limit key. (uvicorn's own
    proxy-headers middleware takes the leftmost hop under ``*``, which is why
    ``nginx.prod.conf`` forwards a single hop, ``$remote_addr``, never the
    client-supplied chain.)
    """
    peer_value = peer or "unknown"
    if not forwarded_for or not _is_trusted_proxy(peer, trust_all, trusted):
        return peer_value
    hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
    if not hops:
        return peer_value
    if trust_all:
        return hops[-1]
    for hop in reversed(hops):
        if not _is_trusted_proxy(hop, trust_all, trusted):
            return hop
    return hops[0]


class SimpleRateLimiter:
    """Pure ASGI per-IP, per-endpoint rate limiting middleware."""

    def __init__(
        self,
        app,
        *,
        trusted_proxies: Optional[str] = None,
        start_reset_thread: bool = True,
    ) -> None:
        self.app = app
        self.request_counts: Dict[str, int] = {}
        self.locks: Dict[str, threading.Lock] = {}
        self._registry_lock = threading.Lock()
        raw = trusted_proxies if trusted_proxies is not None else os.environ.get("FORWARDED_ALLOW_IPS")
        self._trust_all_proxies, self._trusted_proxies = _parse_trusted_proxies(raw)
        if start_reset_thread:
            self._start_reset_thread()

    def _start_reset_thread(self) -> None:
        reset_thread = threading.Thread(
            target=self._reset_counts_periodically,
            daemon=True,
            name="RateLimiterResetThread",
        )
        reset_thread.start()
        logging.info("Rate limiter reset thread started")

    def _reset_counts_periodically(self) -> None:
        while True:
            time.sleep(3600)
            self.reset_counts()

    def reset_counts(self) -> None:
        """Clear every counter (and the per-key lock map) under the registry lock."""
        with self._registry_lock:
            count_before = len(self.request_counts)
            self.request_counts.clear()
            self.locks.clear()
        logging.info(f"Reset {count_before} rate limit counters")

    def _get_rate_limit(self, endpoint: str) -> int:
        configured = config.max_request_rate_per_hour_config.get(endpoint)
        if configured is not None:
            return configured
        if endpoint in METERED_INFERENCE_PATHS or endpoint.startswith(
            RESEARCH_PARTICIPANT_PATH_PREFIXES
        ):
            return max(
                config.default_max_request_rate_per_hour,
                METERED_INFERENCE_DEFAULT_RATE_PER_HOUR,
            )
        return config.default_max_request_rate_per_hour

    def client_address(self, request: Request) -> str:
        """The rate-limited client address (real client behind a trusted proxy)."""
        return resolve_client_address(
            request.client.host if request.client else None,
            request.headers.get("x-forwarded-for"),
            trust_all=self._trust_all_proxies,
            trusted=self._trusted_proxies,
        )

    def _get_client_key(self, request: Request) -> str:
        ip = self.client_address(request)
        endpoint = request.url.path
        return f"{ip}:{endpoint}"

    def _client_ip_from_scope(self, scope: dict) -> str:
        client = scope.get("client")
        peer = client[0] if client else None
        forwarded_for: Optional[str] = None
        if self._trust_all_proxies or self._trusted_proxies:
            for name, value in scope.get("headers") or ():
                if name == b"x-forwarded-for":
                    forwarded_for = value.decode("latin-1")
                    break
        return resolve_client_address(
            peer,
            forwarded_for,
            trust_all=self._trust_all_proxies,
            trusted=self._trusted_proxies,
        )

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        endpoint = scope.get("path", "")
        ip = self._client_ip_from_scope(scope)
        client_key = f"{ip}:{endpoint}"
        rate_limit = self._get_rate_limit(endpoint)

        with self._registry_lock:
            current_count = self.request_counts.get(client_key, 0)
            if current_count >= rate_limit:
                exceeded = True
            else:
                self.request_counts[client_key] = current_count + 1
                exceeded = False

        if logging.getLogger().isEnabledFor(logging.DEBUG):
            logging.debug(
                f"Request sent to {endpoint} from {ip}. "
                f"Rate limit: {current_count}/{rate_limit}"
            )
        if exceeded:
            logging.warning(
                f"Rate limit exceeded for {client_key} "
                f"({current_count}/{rate_limit})"
            )
            response = JsonResponseWithStatus(status_code=429, content=TooManyRequests())
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)


def create_app() -> FastAPI:
    """
    Create and configure the FastAPI application instance.

    Returns:
        Configured FastAPI application with middleware and routes
    """
    # Configure logging first
    configure_logging()

    # Create FastAPI app with metadata
    app = FastAPI(
        title="Code4Me V2 API",
        description="The complete API for Code4Me V2",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
    )

    # Refuse the classic model endpoints when they are switched off (e.g. the no-GPU dev
    # stack). Added first so it runs innermost, behind CORS and rate limiting.
    if not config.classic_models_enabled:
        app.add_middleware(ClassicModelsGate)
        logging.info("Classic completion/chat models disabled (CLASSIC_MODELS_ENABLED=false)")

    # Configure CORS middleware
    # IMPORTANT: When allow_credentials=True, Access-Control-Allow-Origin cannot be '*'.
    # Read allowed origins from env CORS_ALLOWED_ORIGINS (comma-separated). Fallback to common origins.
    raw_origins = os.getenv("CORS_ALLOWED_ORIGINS", "").strip()
    if raw_origins:
        allowed_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
    else:
        allowed_origins = [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "https://code4me.me",
            "https://www.code4me.me",
            "https://app.code4me.me",
            "https://api.code4me.me",
        ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        allow_credentials=True,
        # Lets the research UI name downloads (study export) when it is served
        # from another origin than the API, as in local development.
        expose_headers=["Content-Disposition"],
    )

    # Add rate limiting middleware
    app.add_middleware(SimpleRateLimiter)
    logging.info("Rate limiting middleware enabled")

    # Include API routes
    app.include_router(router, prefix="/api")

    logging.info("FastAPI application created and configured")
    return app


# Create the app instance
app = create_app()


def main() -> None:
    """
    Main entry point for running the FastAPI server.

    Uses uvicorn to serve the application with configuration from Code4meV2Config.
    """
    logging.info(
        f"Starting Code4Me V2 API server on "
        f"{config.server_host}:{config.server_port}"
    )

    # Fail fast: without the bootstrap signing secret every research bootstrap
    # answers 503 and every participant spools forever. Only a test process
    # (TEST_MODE) may run without it.
    test_mode = os.environ.get("TEST_MODE", "false").strip().lower() in {"1", "true", "yes"}
    if not test_mode and not signing_secret():
        raise SystemExit(
            "BOOTSTRAP_SIGNING_SECRET is not set: the research plane cannot issue or "
            "verify session capabilities. Set it in the environment or .env "
            "(see .env.example) and start again."
        )

    # Multiple uvicorn workers are safe because assignment, session/revocation
    # and receipt authority live in PostgreSQL/Redis, never process memory.
    # ``CODE4ME_WEB_WORKERS`` (or ``WEB_CONCURRENCY``) selects the count.
    workers = int(
        os.environ.get("CODE4ME_WEB_WORKERS")
        or os.environ.get("WEB_CONCURRENCY")
        or "1"
    )
    # Local development only: ``CODE4ME_DEV_RELOAD=1`` restarts the process when
    # Python sources change, so a long-running dev stack never serves stale
    # in-memory code (the failure mode that made a fixed admin route look
    # broken). Reload requires a single worker and watches only this source
    # directory, not the mounted repository's data/dist/node_modules trees.
    dev_reload = os.environ.get("CODE4ME_DEV_RELOAD", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if dev_reload:
        workers = 1
    uvicorn.run(
        "main:app",
        host=config.server_host,
        port=config.server_port,
        log_level="info",
        access_log=True,
        workers=workers if workers > 1 else None,
        reload=dev_reload,
        reload_dirs=[os.path.dirname(os.path.abspath(__file__))] if dev_reload else None,
        # loop="uvloop",
        # http="httptools",
    )


if __name__ == "__main__":
    main()
