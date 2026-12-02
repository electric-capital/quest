"""Chat routes package.

Defines the shared ``router`` and ``admin_router`` and imports submodules that
register their endpoints on them.  The key contract is that
``from chat.routes import router`` continues to work unchanged (backward
compatible with quest.py) and includes ``admin_router``.
"""

from fastapi import APIRouter, Depends

from auth.session import forbid_impersonation
from chat.auth import require_admin

# Create the shared router -- submodules import this to register endpoints.
router = APIRouter(
    prefix="/app/api",
    tags=["chat"],
)

# Dedicated router for admin endpoints. Mounted under ``router`` at
# ``/app/api/admin`` so every admin route enforces impersonation refusal
# (before touching the database) and admin authorization at the router level.
# ``POST /admin/stop-impersonation`` is deliberately registered on ``router``
# instead so an impersonating admin can always exit impersonation regardless
# of the target user's role or admission status.
admin_router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(forbid_impersonation), Depends(require_admin)],
)

# Import submodules so their @router / @admin_router decorators execute and
# register routes. These must come AFTER the router definitions to avoid
# circular imports.
from chat.routes import conversations  # noqa: E402, F401
from chat.routes import user  # noqa: E402, F401
from chat.routes import admin  # noqa: E402, F401
from chat.routes import inference_api_keys  # noqa: E402, F401
from chat.routes import transcribe  # noqa: E402, F401
from chat.routes import dreaming  # noqa: E402, F401

# Include admin_router after submodules have registered their routes on it.
router.include_router(admin_router)
