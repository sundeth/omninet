"""
Admin routes.
"""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from omninet.config import settings
from omninet.models.logs import ActivityType
from omninet.models.module import ModuleStatus, ModuleVersionStatus
from omninet.routes.deps import AdminUser, DbSession
from omninet.schemas.common import MessageResponse
from omninet.services.logging import LoggingService
from omninet.services.module import ModuleService
from omninet.services.season import SeasonService
from omninet.services.user import UserService

router = APIRouter(prefix="/admin", tags=["Admin"])


# ---------------------------------------------------------------------------
# Dev-only seeding endpoint
# ---------------------------------------------------------------------------


class SeedDummyTeamsResponse(BaseModel):
    season_name: str
    created: list[str]
    skipped: list[str]
    failed: list[str]


@router.post("/dev/seed-dummy-teams", response_model=SeedDummyTeamsResponse)
async def seed_dummy_teams(admin_user: AdminUser, db: DbSession):
    """Give ten dummy accounts a random legal team in the running season
    -- DEV ENVIRONMENT ONLY, admin only.  Kept for existing scripts; the
    full set of tools is under /dev/arena (see routes/arena.py).
    """
    if not settings.is_dev:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint is dev-only",
        )
    from omninet.arena import bots, engine

    try:
        report = await bots.create_dummy_teams(db, count=10)
    except (ValueError, engine.EngineError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    return SeedDummyTeamsResponse(
        season_name=report["season"],
        created=report["created"],
        skipped=report["skipped"],
        failed=report["failed"],
    )


@router.post("/users/{user_id}/ban", response_model=MessageResponse)
async def ban_user(
    user_id: UUID,
    admin_user: AdminUser,
    db: DbSession,
):
    """Ban a user (admin only)."""
    user_service = UserService(db)
    logging_service = LoggingService(db)

    user = await user_service.get_by_id(user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    user = await user_service.update_user(user, is_active=False)

    await logging_service.log_activity(
        activity_type=ActivityType.ADMIN_USER_BANNED,
        user_id=admin_user.id,
        target_id=user.id,
        target_type="user",
        description=f"User {user.nickname} banned by {admin_user.nickname}",
    )

    return MessageResponse(message=f"User {user.nickname} has been banned")


@router.post("/users/{user_id}/unban", response_model=MessageResponse)
async def unban_user(
    user_id: UUID,
    admin_user: AdminUser,
    db: DbSession,
):
    """Unban a user (admin only)."""
    user_service = UserService(db)

    user = await user_service.get_by_id(user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    user = await user_service.update_user(user, is_active=True)

    return MessageResponse(message=f"User {user.nickname} has been unbanned")


@router.post("/users/{user_id}/coins", response_model=MessageResponse)
async def adjust_user_coins(
    user_id: UUID,
    amount: int,
    admin_user: AdminUser,
    db: DbSession,
):
    """Adjust a user's coin balance (admin only)."""
    user_service = UserService(db)
    logging_service = LoggingService(db)

    user = await user_service.get_by_id(user_id)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    old_balance = user.coins
    user = await user_service.update_coins(user, amount)

    await logging_service.log_activity(
        activity_type=ActivityType.ADMIN_CONFIG_CHANGED,
        user_id=admin_user.id,
        target_id=user.id,
        target_type="user",
        description=f"Coins adjusted for {user.nickname}: {old_balance} -> {user.coins}",
        log_metadata={"old_balance": old_balance, "new_balance": user.coins, "change": amount},
    )

    return MessageResponse(
        message=f"Coins adjusted: {old_balance} -> {user.coins} (change: {amount:+d})"
    )


@router.post("/modules/{module_id}/ban", response_model=MessageResponse)
async def ban_module(
    module_id: UUID,
    admin_user: AdminUser,
    db: DbSession,
):
    """Ban a module (admin only)."""
    module_service = ModuleService(db)
    logging_service = LoggingService(db)

    module = await module_service.get_by_id(module_id)
    if not module:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module not found",
        )

    module.status = ModuleStatus.BANNED
    await db.flush()

    # Out of the arena from the next season on.
    try:
        from omninet.arena.runtime import ArenaRuntime
        ArenaRuntime().queue_module_removal(module.name)
    except Exception as exc:  # noqa: BLE001 - the ban itself stands
        print(f"[admin] could not queue arena removal of {module.name}: {exc}")

    await logging_service.log_activity(
        activity_type=ActivityType.MODULE_BANNED,
        user_id=admin_user.id,
        target_id=module.id,
        target_type="module",
        description=f"Module {module.name} banned by {admin_user.nickname}",
    )

    return MessageResponse(message=f"Module {module.name} has been banned")


@router.post("/modules/{module_id}/unban", response_model=MessageResponse)
async def unban_module(
    module_id: UUID,
    admin_user: AdminUser,
    db: DbSession,
):
    """Unban a module (admin only)."""
    module_service = ModuleService(db)

    module = await module_service.get_by_id(module_id)
    if not module:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module not found",
        )

    module.status = ModuleStatus.PUBLISHED
    await db.flush()

    return MessageResponse(message=f"Module {module.name} has been unbanned")


async def _set_version_status(db, module_id: UUID, version: str,
                              version_status: ModuleVersionStatus) -> MessageResponse:
    success, message, _module = await ModuleService(db).set_version_status(
        module_id, version, version_status)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=message)
    return MessageResponse(message=message)


@router.post("/modules/{module_id}/versions/{version}/withdraw", response_model=MessageResponse)
async def withdraw_module_version(
    module_id: UUID,
    version: str,
    admin_user: AdminUser,
    db: DbSession,
):
    """Withdraw one version of a module (admin only): every client falls
    back to the newest other version its game can run, Omnipet 1.0 clients
    included (their view loses the module if no 1.0 version is left)."""
    return await _set_version_status(db, module_id, version, ModuleVersionStatus.WITHDRAWN)


@router.post("/modules/{module_id}/versions/{version}/restore", response_model=MessageResponse)
async def restore_module_version(
    module_id: UUID,
    version: str,
    admin_user: AdminUser,
    db: DbSession,
):
    """Publish a withdrawn version again (admin only)."""
    return await _set_version_status(db, module_id, version, ModuleVersionStatus.PUBLISHED)


@router.post("/seasons/update-statuses", response_model=MessageResponse)
async def update_season_statuses(
    admin_user: AdminUser,
    db: DbSession,
):
    """Run the arena season clock once (admin only)."""
    season_service = SeasonService(db)
    report = await season_service.tick(wait_for_lock=True)

    return MessageResponse(message=f"Season clock: {report}")


@router.get("/logs")
async def get_activity_logs(
    admin_user: AdminUser,
    db: DbSession,
    activity_type: str | None = None,
    user_id: UUID | None = None,
    target_id: UUID | None = None,
    limit: int = Query(100, ge=1, le=500),
):
    """Get activity logs (admin only)."""
    logging_service = LoggingService(db)

    if user_id:
        logs = await logging_service.get_user_activity(user_id, limit=limit)
    elif target_id:
        logs = await logging_service.get_target_activity(target_id, limit=limit)
    else:
        activity_types = None
        if activity_type:
            try:
                activity_types = [ActivityType(activity_type)]
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid activity type: {activity_type}",
                )
        logs = await logging_service.get_recent_activity(
            limit=limit, activity_types=activity_types
        )

    return [
        {
            "id": str(log.id),
            "activity_type": log.activity_type.value,
            "user_id": str(log.user_id) if log.user_id else None,
            "target_id": str(log.target_id) if log.target_id else None,
            "target_type": log.target_type,
            "description": log.description,
            "metadata": log.metadata,
            "ip_address": log.ip_address,
            "created_at": log.created_at.isoformat(),
        }
        for log in logs
    ]
