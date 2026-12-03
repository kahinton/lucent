"""Web routes package — assembles sub-routers into a single router.

Backward-compatible: ``from lucent.web.routes import router`` still works,
as does ``from lucent.web.routes import _check_csrf, start_impersonation``.
"""

from fastapi import APIRouter

from . import (
    admin,
    audit,
    auth,
    chat,
    connections,
    daemon,
    dashboard,
    definitions,
    files,
    groups,
    identity_routes,
    identity_settings,
    live,
    memories,
    projects,
    requests_routes,
    sandbox_limits,
    sandboxes,
    schedules,
    secrets,
    settings,
    setup_wizard,
    token_limits,
    usage,
    user_interactions,
)

# Re-export symbols that tests and other modules import directly
from ._shared import _check_csrf, get_user_context  # noqa: F401
from .admin import start_impersonation  # noqa: F401

router = APIRouter()

# Mount all sub-routers (order matters for route matching)
router.include_router(auth.router)
# Guided provider onboarding: /setup/wizard/*. Mounted with auth because it is
# an owner/admin flow that follows account creation.
router.include_router(setup_wizard.router)
# Identity provisioning: /signup, /invite/{token}, /sso/*. Public (no session),
# so it is mounted alongside auth rather than under /settings.
router.include_router(identity_routes.router)
router.include_router(chat.router)
router.include_router(dashboard.router)
router.include_router(definitions.router)
router.include_router(daemon.router)
router.include_router(files.router)
router.include_router(projects.router)
router.include_router(memories.router)
router.include_router(sandboxes.router)
router.include_router(settings.router)
router.include_router(user_interactions.router)
router.include_router(usage.router)
router.include_router(requests_routes.router)
router.include_router(schedules.router)

# Settings sub-area: members (admin.py), audit, groups, secrets,
# connections, models — all live under /settings/* for a unified IA.
router.include_router(audit.router, prefix="/settings")
router.include_router(admin.router, prefix="/settings")
router.include_router(groups.router, prefix="/settings")
router.include_router(secrets.router, prefix="/settings")
router.include_router(identity_settings.router)
router.include_router(connections.router, prefix="/settings")
router.include_router(token_limits.router, prefix="/settings")
router.include_router(sandbox_limits.router, prefix="/settings")
router.include_router(live.router)
