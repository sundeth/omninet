"""
Module management routes.
"""
import hashlib
from uuid import UUID

from fastapi import APIRouter, File, Form, HTTPException, Query, Response, UploadFile, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse

from omninet.game_version import VERSION_HEADER
from omninet.models.module import GameModule, ModuleStatus
from omninet.routes.deps import CurrentUser, DbSession, GameClient
from omninet.schemas.common import MessageResponse, PaginatedResponse
from omninet.schemas.module import (
    CategoryResponse,
    ContributorRequest,
    ContributorResponse,
    ModuleContributorsResponse,
    ModuleListResponse,
    ModuleListVersionedResponse,
    ModulePublishedResponse,
    ModulePublishRequest,
    ModulePublishResponse,
    ModulePublishVersionedResponse,
    ModuleResponse,
    ModuleVersionedResponse,
    ModuleVersionResponse,
)
from omninet.services.module import ModuleService, Resolution, read_module_zip

router = APIRouter(prefix="/modules", tags=["Modules"])

#: Answers that differ by the caller's game version say so to caches.
VARY = {"Vary": VERSION_HEADER}


def _category(module: GameModule) -> CategoryResponse | None:
    return CategoryResponse(
        id=module.category.id,
        name=module.category.name,
        description=module.category.description,
        display_order=module.category.display_order,
    ) if module.category else None


def _version_fields(resolution: Resolution) -> dict:
    """The fields a client that sent its game version gets on each module."""
    shown, latest = resolution.shown, resolution.latest
    return {
        "min_game_version": shown.min_game_version if shown else None,
        "compatible": resolution.compatible,
        "latest_version": latest.version if latest else None,
        "latest_min_game_version": latest.min_game_version if latest else None,
    }


def _versioned_module(module: GameModule, resolution: Resolution) -> ModuleVersionedResponse:
    """ModuleResponse at the version chosen for the caller, plus its fields."""
    shown = resolution.shown
    return ModuleVersionedResponse(
        id=module.id,
        name=shown.name if shown else module.name,
        version=shown.version if shown else module.version,
        description=shown.description if shown else module.description,
        category=_category(module),
        status=module.status,
        owner_nickname=module.owner.nickname if module.owner else "Unknown",
        file_size=shown.file_size if shown else module.file_size,
        download_count=module.download_count,
        created_at=module.created_at,
        updated_at=module.updated_at,
        **_version_fields(resolution),
    )


def _versioned_json(body) -> JSONResponse:
    return JSONResponse(content=jsonable_encoder(body), headers=VARY)


@router.get("/categories", response_model=list[CategoryResponse])
async def list_categories(
    db: DbSession,
):
    """Get all module categories."""
    module_service = ModuleService(db)
    categories = await module_service.get_categories()

    return [
        CategoryResponse(
            id=c.id,
            name=c.name,
            description=c.description,
            display_order=c.display_order,
        )
        for c in categories
    ]


@router.get("", response_model=PaginatedResponse[ModuleListResponse])
async def list_modules(
    response: Response,
    db: DbSession,
    client: GameClient,
    category_id: UUID | None = None,
    search: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """List published modules with optional filters.

    A caller that sends no game version (Omnipet 1.0, Module Editor 1.0)
    gets the 1.0 listing, unchanged: only modules with a 1.0 version, at
    that version.  A caller that sends ``X-Omnipet-Version`` (or
    ``?game_version=``) gets each module at the newest version its game can
    run, with ``min_game_version``, ``compatible``, ``latest_version`` and
    ``latest_min_game_version`` added (ModuleListVersionedResponse).
    """
    response.headers["Vary"] = VERSION_HEADER
    module_service = ModuleService(db)
    offset = (page - 1) * page_size

    modules, total = await module_service.list_modules(
        category_id=category_id,
        status=ModuleStatus.PUBLISHED,
        search=search,
        limit=page_size,
        offset=offset,
        client=client,
    )

    if not client.versioned:
        # The 1.0 view: each module under the name of its own 1.0 version
        names = await module_service.legacy_names(modules)
        items = [
            ModuleListResponse(
                id=m.id,
                name=names.get(m.id, m.name),
                version=m.version,
                description=m.description,
                category_name=m.category.name if m.category else None,
                status=m.status,
                owner_nickname=m.owner.nickname if m.owner else "Unknown",
                download_count=m.download_count,
                updated_at=m.updated_at,
            )
            for m in modules
        ]

        return PaginatedResponse.create(items, total, page, page_size)

    resolutions = await module_service.resolve_many(modules, client)
    versioned_items = []
    for m in modules:
        resolution = resolutions[m.id]
        shown = resolution.shown
        versioned_items.append(ModuleListVersionedResponse(
            id=m.id,
            name=shown.name if shown else m.name,
            version=shown.version if shown else m.version,
            description=shown.description if shown else m.description,
            category_name=m.category.name if m.category else None,
            status=m.status,
            owner_nickname=m.owner.nickname if m.owner else "Unknown",
            download_count=m.download_count,
            updated_at=m.updated_at,
            **_version_fields(resolution),
        ))
    return _versioned_json(PaginatedResponse[ModuleListVersionedResponse].create(
        versioned_items, total, page, page_size))


@router.get("/mine", response_model=list[ModuleResponse])
async def list_my_modules(
    current_user: CurrentUser,
    db: DbSession,
    client: GameClient,
):
    """List modules owned by or contributed to by the current user.

    A caller that sends its game version gets each at the version chosen
    for it, with the version fields added (ModuleVersionedResponse).
    """
    module_service = ModuleService(db)
    modules = await module_service.get_user_modules(current_user.id)

    if client.versioned:
        resolutions = await module_service.resolve_many(modules, client)
        return _versioned_json([_versioned_module(m, resolutions[m.id]) for m in modules])

    return [
        ModuleResponse(
            id=m.id,
            name=m.name,
            version=m.version,
            description=m.description,
            category=CategoryResponse(
                id=m.category.id,
                name=m.category.name,
                description=m.category.description,
                display_order=m.category.display_order,
            ) if m.category else None,
            status=m.status,
            owner_nickname=m.owner.nickname if m.owner else "Unknown",
            file_size=m.file_size,
            download_count=m.download_count,
            created_at=m.created_at,
            updated_at=m.updated_at,
        )
        for m in modules
    ]


@router.get("/{module_id}", response_model=ModuleResponse)
async def get_module(
    module_id: UUID,
    db: DbSession,
    client: GameClient,
):
    """Get module details by ID.

    A caller that sends its game version gets the module at the version
    chosen for it, with the version fields added (ModuleVersionedResponse).
    """
    module_service = ModuleService(db)
    module = await module_service.get_by_id(module_id)

    if not module:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module not found",
        )

    if client.versioned:
        return _versioned_json(_versioned_module(module, await module_service.resolve(module, client)))

    names = await module_service.legacy_names([module])      # as the listing names it
    return ModuleResponse(
        id=module.id,
        name=names[module.id],
        version=module.version,
        description=module.description,
        category=CategoryResponse(
            id=module.category.id,
            name=module.category.name,
            description=module.category.description,
            display_order=module.category.display_order,
        ) if module.category else None,
        status=module.status,
        owner_nickname=module.owner.nickname if module.owner else "Unknown",
        file_size=module.file_size,
        download_count=module.download_count,
        created_at=module.created_at,
        updated_at=module.updated_at,
    )


@router.post("/check-publish", response_model=ModulePublishResponse)
async def check_publish_permission(
    data: ModulePublishRequest,
    current_user: CurrentUser,
    db: DbSession,
    client: GameClient,
):
    """Check if the user can publish a module with the given name.

    A caller that sends its game version (Module Editor 1.1) also gets
    ``min_game_version`` (the minimum it sent, as module.json has it),
    ``server_floor`` (the lowest game the content needs by the server's
    rules, from the ``battle_format`` it sent) and ``legacy_version`` (the
    version Omnipet 1.0 players keep after this publish, or null).
    """
    module_service = ModuleService(db)
    result = await module_service.check_publish_permission(
        user=current_user,
        module_name=data.name,
        version=data.version,
    )

    if not client.versioned:
        return ModulePublishResponse(**result)

    outlook = await module_service.publish_outlook(
        data.name, data.version, data.min_game_version, data.battle_format)
    return _versioned_json(ModulePublishVersionedResponse(**result, **outlook))


@router.post("/publish", response_model=ModuleResponse)
async def publish_module(
    current_user: CurrentUser,
    db: DbSession,
    client: GameClient,
    file: UploadFile = File(...),
    sha256: str | None = Form(None),
):
    """
    Publish or update a module.
    Upload a zip file containing the module data with a module.json file.

    The client may include a ``sha256`` form field holding the lowercase
    hex SHA-256 of the uploaded bytes.  When present, it is verified before
    the module is stored so a corrupted transfer is rejected rather than
    published to players.

    module.json's ``min_game_version`` is the oldest game that may run this
    version; a zip asking for less than its content needs (battle.json
    format 2: Omnipet 1.1.0) is refused.  Omnipet 1.0 players keep the
    newest version that needs no newer game.  The answer describes the
    version just published; a caller that sends its game version also gets
    ``min_game_version``, ``server_floor`` and ``legacy_version``.
    """
    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File must be a zip archive",
        )

    # Read file content
    content = await file.read()
    if len(content) > 100 * 1024 * 1024:  # 100MB limit
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File too large (max 100MB)",
        )

    # Integrity check: if the client sent a hash, the bytes we received must
    # match it exactly.  A mismatch means the upload was corrupted in transit.
    if sha256:
        actual_hash = hashlib.sha256(content).hexdigest()
        if actual_hash.lower() != sha256.strip().lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Upload integrity check failed (hash mismatch). "
                    "The module file was corrupted during transfer; "
                    "please try publishing again."
                ),
            )

    module_service = ModuleService(db)
    success, message, module = await module_service.publish_module(
        user=current_user,
        module_name=file.filename.replace(".zip", ""),
        zip_data=content,
    )

    if not success or not module:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    published = module_service.last_publish

    # Reload module with relationships
    module = await module_service.get_by_id(module.id)

    answer = dict(
        id=module.id,
        name=published.name if published else module.name,
        version=published.version if published else module.version,
        description=published.description if published else module.description,
        category=CategoryResponse(
            id=module.category.id,
            name=module.category.name,
            description=module.category.description,
            display_order=module.category.display_order,
        ) if module.category else None,
        status=module.status,
        owner_nickname=module.owner.nickname if module.owner else "Unknown",
        file_size=published.file_size if published else module.file_size,
        download_count=module.download_count,
        created_at=module.created_at,
        updated_at=module.updated_at,
    )
    if not client.versioned:
        return ModuleResponse(**answer)

    meta = read_module_zip(content)
    return _versioned_json(ModulePublishedResponse(
        **answer,
        min_game_version=published.min_game_version if published else None,
        server_floor=meta.floor if meta else None,
        legacy_version=module.version if module.file_name else None,
    ))


@router.post("/{module_id}/unpublish", response_model=MessageResponse)
async def unpublish_module(
    module_id: UUID,
    current_user: CurrentUser,
    db: DbSession,
):
    """Unpublish a module (owner only)."""
    module_service = ModuleService(db)
    success, message = await module_service.unpublish_module(current_user, module_id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    return MessageResponse(message=message)


@router.get("/{module_id}/logo")
async def get_module_logo(
    module_id: UUID,
    db: DbSession,
    client: GameClient,
):
    """Get the logo.png sprite from a module's zip file (the zip of the
    version the caller is offered; Omnipet 1.0: the 1.0 version's)."""
    module_service = ModuleService(db)
    data = await module_service.get_module_sprite(module_id, "logo.png", client)

    if data is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module logo not found",
        )

    return Response(data, media_type="image/png")


@router.get("/{module_id}/icon")
async def get_module_icon(
    module_id: UUID,
    db: DbSession,
    client: GameClient,
):
    """Get the BattleIcon.png sprite from a module's zip file (as the logo)."""
    module_service = ModuleService(db)
    data = await module_service.get_module_sprite(module_id, "BattleIcon.png", client)

    if data is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module battle icon not found",
        )

    return Response(data, media_type="image/png")


@router.get("/{module_id}/download")
async def download_module(
    module_id: UUID,
    db: DbSession,
    client: GameClient,
    version: str | None = Query(None, description=(
        "A published version to download instead; only one the caller's "
        "game can run (else 404).")),
):
    """Download a module's zip file.

    Omnipet 1.0 (no game version sent) gets the 1.0 version, as always, and
    404 for a module that has none.  A caller that sends its game version
    gets the newest version it can run (404 when there is none).
    """
    module_service = ModuleService(db)
    result = await module_service.get_module_file(module_id, client, version)

    if not result:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module file not found",
        )

    path, filename = result

    # Now, not when the player has the whole file: until then the counter's
    # row stays locked (the next download of this module waits for it) and
    # one of the pool's 15 connections is taken.
    await db.commit()

    # From the disk, in 64 KB pieces and with its Content-Length (the game's
    # progress bar).  Never StreamingResponse(BytesIO(...)): that sends a zip
    # line by line, a minute of CPU for a 95 MB module.
    return FileResponse(
        path,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={filename}", **VARY},
    )


@router.get("/{module_id}/versions", response_model=list[ModuleVersionResponse])
async def list_module_versions(
    module_id: UUID,
    db: DbSession,
):
    """Every published or withdrawn version of a module, newest first, with
    the game each needs (``min_game_version`` null: no minimum)."""
    module_service = ModuleService(db)
    module = await module_service.get_by_id(module_id)

    if not module:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module not found",
        )

    rows = await module_service.get_versions(module.id)
    await module_service.fill_missing_hashes(rows)
    return [
        ModuleVersionResponse(
            version=r.version,
            min_game_version=r.min_game_version,
            status=getattr(r.status, "value", r.status),
            file_size=r.file_size or 0,
            sha256=r.sha256,
            created_at=r.created_at,
        )
        for r in rows
    ]


@router.get("/{module_id}/contributors", response_model=ModuleContributorsResponse)
async def get_module_contributors(
    module_id: UUID,
    current_user: CurrentUser,
    db: DbSession,
):
    """Get contributors for a module (owner only)."""
    module_service = ModuleService(db)
    module = await module_service.get_by_id(module_id)

    if not module:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Module not found",
        )

    if module.owner_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the owner can view contributors",
        )

    contributors = await module_service.get_contributors(module_id)

    return ModuleContributorsResponse(
        module_id=module.id,
        module_name=module.name,
        owner_nickname=module.owner.nickname,
        contributors=[
            ContributorResponse(
                user_id=c.user_id,
                nickname=c.user.nickname if c.user else "Unknown",
                can_publish=c.can_publish,
                added_at=c.added_at,
            )
            for c in contributors
        ],
    )


@router.post("/{module_id}/contributors", response_model=MessageResponse)
async def add_contributor(
    module_id: UUID,
    nickname: str,
    current_user: CurrentUser,
    db: DbSession,
):
    """Add a contributor to a module (owner only)."""
    module_service = ModuleService(db)
    success, message = await module_service.add_contributor(
        owner=current_user,
        module_id=module_id,
        contributor_nickname=nickname,
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    return MessageResponse(message=message)


@router.delete("/{module_id}/contributors/{nickname}", response_model=MessageResponse)
async def remove_contributor(
    module_id: UUID,
    nickname: str,
    current_user: CurrentUser,
    db: DbSession,
):
    """Remove a contributor from a module (owner only)."""
    module_service = ModuleService(db)
    success, message = await module_service.remove_contributor(
        owner=current_user,
        module_id=module_id,
        contributor_nickname=nickname,
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    return MessageResponse(message=message)


@router.put("/{module_id}/contributors", response_model=MessageResponse)
async def update_contributors(
    module_id: UUID,
    data: ContributorRequest,
    current_user: CurrentUser,
    db: DbSession,
):
    """Update the list of contributors for a module (owner only)."""
    module_service = ModuleService(db)
    success, message, invalid = await module_service.update_contributors(
        owner=current_user,
        module_id=module_id,
        contributor_nicknames=data.nicknames,
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=message,
        )

    return MessageResponse(message=message)
