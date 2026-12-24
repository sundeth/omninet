"""
Battle routes.
"""
from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from omninet.game_version import ClientVersion
from omninet.routes.deps import CurrentUser, DbSession, GameClient
from omninet.schemas.battle import (
    BattleHistoryListResponse,
    BattleHistoryResponse,
    BattleResponse,
    FindBattleResponse,
)
from omninet.services.battle import BattleService, battle_log_for_legacy_viewer
from omninet.services.module import ModuleService
from omninet.services.team import TeamService

router = APIRouter(prefix="/battles", tags=["Battles"])


async def _replayable_log(db, battle_log, viewer_side: str, client: ClientVersion):
    """The battle log as the caller's game can replay it: an Omnipet 1.0
    client (no game version sent) sees opponents from modules it cannot have
    under one of its own modules (fallback art); anyone else the log as
    stored.  The arena itself has no version limits."""
    if client.versioned or not isinstance(battle_log, dict):
        return battle_log
    listed = await ModuleService(db).legacy_listing_names()
    return battle_log_for_legacy_viewer(battle_log, viewer_side, listed)


@router.get("/{battle_id}", response_model=BattleResponse)
async def get_battle(
    battle_id: UUID,
    current_user: CurrentUser,
    db: DbSession,
    client: GameClient,
):
    """Get battle details by ID (including full battle log)."""
    battle_service = BattleService(db)
    battle = await battle_service.get_by_id(battle_id)

    if not battle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Battle not found",
        )

    # Check if user owns one of the teams
    if (
        battle.team1.owner_id != current_user.id
        and battle.team2.owner_id != current_user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't own either team in this battle",
        )

    return BattleResponse(
        id=battle.id,
        team1_id=battle.team1_id,
        team2_id=battle.team2_id,
        result=battle.result,
        winner_id=battle.winner_id,
        team1_score_change=battle.team1_score_change,
        team2_score_change=battle.team2_score_change,
        duration_seconds=battle.duration_seconds,
        fought_at=battle.fought_at,
        battle_log=await _replayable_log(
            db, battle.battle_log,
            "attacker" if battle.team1.owner_id == current_user.id else "defender", client),
    )


@router.get("/team/{team_id}/history", response_model=BattleHistoryListResponse)
async def get_team_battle_history(
    team_id: UUID,
    current_user: CurrentUser,
    db: DbSession,
):
    """Get battle history for a team."""
    battle_service = BattleService(db)
    team_service = TeamService(db)

    # Verify ownership
    team = await team_service.get_by_id(team_id)
    if not team:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Team not found",
        )

    if team.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You don't own this team",
        )

    success, message, history = await battle_service.get_battle_history(
        current_user, team_id
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    return BattleHistoryListResponse(
        team_id=team_id,
        team_name=team.name,
        battles=[
            BattleHistoryResponse(
                id=h["id"],
                opponent_team_id=h["opponent_team_id"],
                opponent_nickname=h["opponent_nickname"],
                role=h["role"],
                won=h["won"],
                is_draw=h["is_draw"],
                score_change=h["score_change"],
                fought_at=h["fought_at"],
                opponent_pets=h.get("opponent_pets") or [],
            )
            for h in history
        ],
        total_battles=len(history),
    )


@router.post("/find/{team_id}", response_model=FindBattleResponse)
async def find_battle(
    team_id: UUID,
    current_user: CurrentUser,
    db: DbSession,
    client: GameClient,
):
    """Find and execute a battle for a team."""
    battle_service = BattleService(db)
    success, message, battle, remaining = await battle_service.find_battle(
        user=current_user,
        team_id=team_id,
    )

    if not success:
        return FindBattleResponse(
            battle_found=False,
            message=message,
            battle=None,
            daily_battles_remaining=remaining,
        )

    return FindBattleResponse(
        battle_found=True,
        message=message,
        battle=BattleResponse(
            id=battle.id,
            team1_id=battle.team1_id,
            team2_id=battle.team2_id,
            result=battle.result,
            winner_id=battle.winner_id,
            team1_score_change=battle.team1_score_change,
            team2_score_change=battle.team2_score_change,
            duration_seconds=battle.duration_seconds,
            fought_at=battle.fought_at,
            # The caller attacked: its team is the attacker.
            battle_log=await _replayable_log(db, battle.battle_log, "attacker", client),
        ) if battle else None,
        daily_battles_remaining=remaining,
    )
