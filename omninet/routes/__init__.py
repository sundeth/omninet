"""
API routes package.
"""
from omninet.routes.admin import router as admin_router
from omninet.routes.arena import router as arena_router
from omninet.routes.auth import router as auth_router
from omninet.routes.battles import router as battles_router
from omninet.routes.contributions import router as contributions_router
from omninet.routes.modules import router as modules_router
from omninet.routes.rewards import router as rewards_router
from omninet.routes.seasons import router as seasons_router
from omninet.routes.shop import router as shop_router
from omninet.routes.teams import router as teams_router
from omninet.routes.updates import router as updates_router
from omninet.routes.users import router as users_router

__all__ = [
    "auth_router",
    "users_router",
    "modules_router",
    "teams_router",
    "battles_router",
    "seasons_router",
    "admin_router",
    "arena_router",
    "shop_router",
    "rewards_router",
    "contributions_router",
    "updates_router",
]
