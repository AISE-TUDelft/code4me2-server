import logging
import os
import re
from typing import Mapping, Optional

from fastapi import APIRouter, Depends
from sqlalchemy import text

from App import App
from backend.Responses import JsonResponseWithStatus

# Import sub-routers for different parts of the application
from .acp import router as acp_router
from .agent import router as agent_router
from .agents import router as agent_tasks_router
from .project import router as project_router
from .session import router as session_router
from .user import router as user_router
from .analytics import router as analytics_router
from .config import router as config_router
from .research import router as research_router

# Main API router to aggregate and expose sub-routes
router = APIRouter()

# Include session-related endpoints
router.include_router(session_router, prefix="/session", tags=["Session"])

# Include project-related endpoints
router.include_router(project_router, prefix="/project", tags=["Project"])

# Include user-related endpoints
router.include_router(user_router, prefix="/user", tags=["User"])

# Include config management endpoints (admin only)
router.include_router(config_router, prefix="/config", tags=["Config"])

# Include analytics and monitoring endpoints
router.include_router(analytics_router, prefix="/analytics", tags=["Analytics"])

# Agent subsystem. Both routers share the /agent prefix but authenticate
# differently: `agent_router` covers profile CRUD plus the readiness registry
# (admin/authenticated-user auth) and self-report ingestion + memory (ACP bearer
# auth from the locally launched agent process), while `agent_tasks_router`
# covers task lifecycle and the inference relay (plugin session cookie).
router.include_router(agent_router, prefix="/agent", tags=["Agent"])
router.include_router(agent_tasks_router, prefix="/agent", tags=["Agent"])

# ACP grant handoff, so a locally launched agent process can authenticate.
router.include_router(acp_router, prefix="/acp", tags=["ACP"])

# Research platform (Issue 01+): ACP capability receipts and the compatibility
# gate. Admin-only; mounted under /api/research.
router.include_router(research_router, prefix="/research", tags=["Research"])


@router.api_route("/ping", methods=["HEAD"])
def ping():
    """
    Lightweight health check endpoint.

    Returns:
        dict: A simple response indicating the service is available.
    """
    return {"Status": "Ok"}


#: Set by the deployment (``docker-compose.prod.yml``) to the commit the image was built from.
BUILD_SHA_ENV = "CODE4ME_BUILD_SHA"
_BUILD_SHA = re.compile(r"[0-9a-f]{40}")


def build_identity(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The deployed server commit (40 hex, lower-cased), or None when unset or malformed.

    The image carries no Git metadata (``.dockerignore``), so only the deployment
    can say what it built. Anything that is not a commit is reported as None,
    never echoed.
    """
    value = str((os.environ if environ is None else environ).get(BUILD_SHA_ENV) or "").strip().lower()
    return value if _BUILD_SHA.fullmatch(value) else None


@router.api_route("/health", methods=["GET", "HEAD"])
def health(app: App = Depends(App.get_instance)):
    """Dependency-aware health: the database and Redis must answer.

    `/api/ping` only proves the process is up; a study server whose database
    is down would still pass the container health check while every telemetry
    batch is refused. This route is what the production compose polls.

    ``build`` is the deployed commit (``CODE4ME_BUILD_SHA``) or null. The route
    declares no response model and is outside the curated ``openapi.json``, so
    the field leaves the contract snapshot unchanged.
    """
    checks: dict[str, str] = {}
    db = app.get_db_session()
    try:
        db.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as error:  # noqa: BLE001 - reported, never raised
        logging.warning("health: database check failed: %s", error)
        checks["database"] = "error"
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass
    checks["redis"] = "ok" if app.get_redis_manager().ping() else "error"
    healthy = all(value == "ok" for value in checks.values())
    return JsonResponseWithStatus(
        status_code=200 if healthy else 503,
        content={"status": "ok" if healthy else "degraded", "checks": checks, "build": build_identity()},
    )
