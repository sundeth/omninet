"""
Module service for managing game modules.

Versions (2026-12-22, Omnipet 1.1): every upload is a ``module_versions``
row carrying the ``min_game_version`` its module.json declares.  The
``game_modules`` row stays the 1.0 view: its version, file_name and
file_size are the newest version an Omnipet 1.0 client can run (file_name
NULL when there is none, which hides the module from 1.0 clients).  A client
that sends its game version is offered the newest published version it can
run (``resolve``).  See omninet/game_version.py.
"""
import hashlib
import json
import posixpath
import zipfile
from dataclasses import dataclass
from io import BytesIO
from uuid import UUID

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from omninet import game_version
from omninet.config import settings
from omninet.game_version import LEGACY_CLIENT, ClientVersion
from omninet.models.logs import ActivityType
from omninet.models.module import (
    GameModule,
    ModuleCategory,
    ModuleContributor,
    ModuleStatus,
    ModuleVersion,
    ModuleVersionStatus,
)
from omninet.models.user import User
from omninet.services.logging import LoggingService
from omninet.services.user import UserService

# ---------------------------------------------------------------------------
# Choosing a version for a client (plain functions: no database)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VersionChoice:
    """One version of a module as a client is offered it."""

    version: str
    name: str
    description: str | None
    file_name: str | None
    file_size: int
    min_game_version: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class Resolution:
    """What one client is offered of one module.

    ``chosen`` is the version the client can run (None: none it can run);
    ``latest`` the newest published version, whatever game it needs.
    """

    chosen: VersionChoice | None
    latest: VersionChoice | None

    @property
    def compatible(self) -> bool:
        return self.chosen is not None

    @property
    def shown(self) -> VersionChoice | None:
        """What a listing shows: the chosen version, else the newest one."""
        return self.chosen or self.latest


def _status_value(row) -> str:
    status = getattr(row, "status", ModuleVersionStatus.PUBLISHED)
    return getattr(status, "value", status) or ModuleVersionStatus.PUBLISHED.value


def _created_key(row) -> float:
    created = getattr(row, "created_at", None)
    # A row not yet flushed has no created_at: it is the newest.
    return created.timestamp() if created is not None else float("inf")


def published_newest_first(rows) -> list:
    """The published rows, newest upload first (never by version string)."""
    published = [r for r in rows if _status_value(r) == ModuleVersionStatus.PUBLISHED.value]
    return sorted(published, key=_created_key, reverse=True)


def legacy_row(module, rows):
    """The ``module_versions`` row the 1.0 view points at, if any."""
    for row in rows:
        if row.version == module.version and row.file_name == module.file_name:
            return row
    for row in rows:
        if row.version == module.version:
            return row
    return None


def legacy_name(module, rows) -> str:
    """The name the 1.0 listing shows: the one stored with its own version,
    so a module renamed in place keeps its old name for 1.0 clients."""
    row = legacy_row(module, rows) if module.file_name else None
    return row.name if row is not None and row.name else module.name


def legacy_choice(module, rows) -> VersionChoice | None:
    """The 1.0 view of *module* (its game_modules columns), or None."""
    if not module.file_name:
        return None
    row = legacy_row(module, rows)
    return VersionChoice(
        version=module.version,
        name=legacy_name(module, rows),
        description=module.description,
        file_name=module.file_name,
        file_size=module.file_size or 0,
        min_game_version=None,
        sha256=row.sha256 if row is not None and row.file_name == module.file_name else None,
    )


def row_choice(module, row) -> VersionChoice:
    return VersionChoice(
        version=row.version,
        name=row.name or module.name,
        description=row.description if row.description is not None else module.description,
        file_name=row.file_name,
        file_size=row.file_size or 0,
        min_game_version=game_version.normalize_minimum(row.min_game_version),
        sha256=row.sha256,
    )


def resolve_versions(module, client: ClientVersion, rows) -> Resolution:
    """The version *client* gets of *module*, given the module's version rows.

    - a 1.0 client (no version, an unreadable one, or 1.0.1 or older) gets
      the game_modules columns, exactly as before versions existed;
    - any other client gets the newest published row whose minimum it
      satisfies; a module with no rows at all falls back to its 1.0 view;
    - none: ``chosen`` is None (the listing says ``compatible: false``).
    """
    published = published_newest_first(rows)
    legacy = legacy_choice(module, rows)
    latest = row_choice(module, published[0]) if published else legacy
    if client.legacy_view:
        chosen = legacy
    else:
        chosen = next((row_choice(module, r) for r in published
                       if client.can_run(r.min_game_version)), None)
        if chosen is None and not published:
            chosen = legacy
    return Resolution(chosen=chosen, latest=latest)


def offered_filter(client: ClientVersion):
    """SQL condition: modules a listing offers *client* at all.

    A 1.0 client sees only modules with a 1.0 version (file_name set); a
    client that sent its version sees every module with a published version
    (marked ``compatible: false`` when it can run none).
    """
    if not client.versioned:
        return GameModule.file_name.is_not(None)
    return or_(
        GameModule.file_name.is_not(None),
        exists(
            select(ModuleVersion.id)
            .where(ModuleVersion.module_id == GameModule.id)
            .where(ModuleVersion.status == ModuleVersionStatus.PUBLISHED)
        ),
    )


@dataclass
class ZipMetadata:
    """What publishing reads from a module zip."""

    module_json: dict
    min_game_version: str | None
    battle_format: int | None
    floor: str | None
    floor_reason: str | None


def read_module_zip(zip_data: bytes) -> ZipMetadata | None:
    """module.json, its ``min_game_version`` and the server's floor, from a
    module zip; None when the zip has no module.json.

    Raises zipfile.BadZipFile and json.JSONDecodeError as publishing always
    did.  module.json is found as before (the first member ending in
    module.json); battle.json is the one beside it.
    """
    with zipfile.ZipFile(BytesIO(zip_data), "r") as zf:
        module_json = None
        module_json_member = None
        for name in zf.namelist():
            if name.endswith("module.json"):
                with zf.open(name) as f:
                    module_json = json.load(f)
                module_json_member = name
                break
        if not module_json:
            return None
        folder = posixpath.dirname(module_json_member.replace("\\", "/"))
        battle_member = posixpath.join(folder, "battle.json") if folder else "battle.json"
        battle_json = None
        names = {n.replace("\\", "/"): n for n in zf.namelist()}
        if battle_member in names:
            battle_json = game_version.read_json_member(zf.read(names[battle_member]))
    fmt = game_version.battle_format(battle_json)
    floor, reason = game_version.content_floor(fmt)
    minimum = (game_version.normalize_minimum(module_json.get("min_game_version"))
               if isinstance(module_json, dict) else None)
    return ZipMetadata(module_json=module_json, min_game_version=minimum,
                       battle_format=fmt, floor=floor, floor_reason=reason)


def arena_client_version() -> ClientVersion:
    """The game the arena runtime will run modules on (its own Omnipet
    version; a 1.0 runtime or none at all counts as 1.0)."""
    try:
        from omninet.arena.runtime import ArenaRuntime
        raw = ArenaRuntime().game_version()
    except Exception as exc:  # noqa: BLE001 - unknown: the 1.0 view, as before
        print(f"[modules] could not read the arena runtime's game version: {exc}")
        return LEGACY_CLIENT
    client = ClientVersion.from_request_values(raw, None)
    return client if client.versioned else LEGACY_CLIENT


class ModuleService:
    """Service for module-related operations."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.logging_service = LoggingService(db)
        self.user_service = UserService(db)
        # The version row of the last successful publish_module call.
        self.last_publish: ModuleVersion | None = None

    async def get_by_id(self, module_id: UUID) -> GameModule | None:
        """Get module by ID."""
        query = (
            select(GameModule)
            .options(
                selectinload(GameModule.owner),
                selectinload(GameModule.category),
                selectinload(GameModule.contributors).selectinload(ModuleContributor.user),
            )
            .where(GameModule.id == module_id)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_by_name(self, name: str) -> GameModule | None:
        """Get module by name."""
        query = (
            select(GameModule)
            .options(
                selectinload(GameModule.owner),
                selectinload(GameModule.category),
            )
            .where(func.lower(GameModule.name) == name.lower())
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Versions
    # ------------------------------------------------------------------

    async def get_versions(self, module_id: UUID) -> list[ModuleVersion]:
        """Every version row of a module, newest upload first."""
        result = await self.db.execute(
            select(ModuleVersion)
            .where(ModuleVersion.module_id == module_id)
            .order_by(ModuleVersion.created_at.desc())
        )
        return list(result.scalars().all())

    async def versions_by_module(self, module_ids) -> dict[UUID, list[ModuleVersion]]:
        """Version rows of several modules at once, by module id."""
        ids = list({m for m in module_ids})
        grouped: dict[UUID, list[ModuleVersion]] = {m: [] for m in ids}
        if not ids:
            return grouped
        result = await self.db.execute(
            select(ModuleVersion).where(ModuleVersion.module_id.in_(ids))
        )
        for row in result.scalars().all():
            grouped.setdefault(row.module_id, []).append(row)
        return grouped

    async def resolve(self, module: GameModule, client: ClientVersion) -> Resolution:
        """The version of *module* that *client* gets (see resolve_versions)."""
        return resolve_versions(module, client, await self.get_versions(module.id))

    async def resolve_many(
        self, modules: list[GameModule], client: ClientVersion
    ) -> dict[UUID, Resolution]:
        rows = await self.versions_by_module(m.id for m in modules)
        return {m.id: resolve_versions(m, client, rows.get(m.id, [])) for m in modules}

    async def legacy_names(self, modules: list[GameModule]) -> dict[UUID, str]:
        """The name each module has in the 1.0 listing (its 1.0 version's)."""
        rows = await self.versions_by_module(m.id for m in modules)
        return {m.id: legacy_name(m, rows.get(m.id, [])) for m in modules}

    async def list_published(self) -> list[GameModule]:
        """Every published module, whatever versions it has."""
        result = await self.db.execute(
            select(GameModule).where(GameModule.status == ModuleStatus.PUBLISHED)
        )
        return list(result.scalars().all())

    async def legacy_listing_names(self) -> set[str]:
        """Every module name the 1.0 listing carries: the modules an Omnipet
        1.0 client can have installed from Omninet."""
        modules = [m for m in await self.list_published() if m.file_name]
        return set((await self.legacy_names(modules)).values())

    def _refresh_legacy_view(self, module: GameModule, rows: list[ModuleVersion]) -> None:
        """Point the game_modules columns (the 1.0 view) at the newest
        published version a 1.0 client can run, or at nothing."""
        for row in published_newest_first(rows):
            if game_version.legacy_can_run(row.min_game_version):
                if (module.version, module.file_name, module.file_size) != (
                        row.version, row.file_name, row.file_size):
                    module.version = row.version
                    module.file_name = row.file_name
                    module.file_size = row.file_size
                if row.description is not None and module.description != row.description:
                    module.description = row.description
                return
        if module.file_name is not None:
            module.file_name = None

    async def set_version_status(
        self, module_id: UUID, version: str, status: ModuleVersionStatus
    ) -> tuple[bool, str, GameModule | None]:
        """Withdraw a version (clients fall back to the one before) or
        restore it.  The 1.0 view follows: it is always the newest published
        version a 1.0 client can run."""
        module = await self.get_by_id(module_id)
        if not module:
            return False, "Module not found", None
        rows = await self.get_versions(module.id)
        row = next((r for r in rows if r.version == version), None)
        if row is None:
            return False, f"{module.name} has no version {version}", module
        row.status = status
        self._refresh_legacy_view(module, rows)
        await self.db.flush()
        await self.queue_for_arena(module, rows)
        await self.logging_service.log_activity(
            activity_type=ActivityType.MODULE_UPDATED,
            user_id=module.owner_id,
            target_id=module.id,
            target_type="module",
            description=f"Module {module.name} v{version} {status.value}",
            log_metadata={"version": version, "status": status.value,
                          "legacy_version": module.version if module.file_name else None},
        )
        return True, f"{module.name} {version} is now {status.value}", module

    async def queue_for_arena(
        self, module: GameModule, rows: list[ModuleVersion] | None = None,
        only_file: str | None = None,
    ) -> str | None:
        """Queue for the arena the newest version of *module* that the arena
        runtime's own game version can run (a 1.1-only version waits for a
        1.1 runtime).  With *only_file*, only if that is the one.  Returns
        the queued zip's file name, or None."""
        try:
            from omninet.arena.runtime import ArenaRuntime
            if rows is None:
                rows = await self.get_versions(module.id)
            client = arena_client_version()
            chosen = resolve_versions(module, client, rows).chosen
            if chosen is None or not chosen.file_name:
                return None
            if only_file is not None and chosen.file_name != only_file:
                print(f"[modules] {module.name}: the arena runtime keeps another version "
                      f"(runs game {game_version.format_version(client.effective)})")
                return None
            path = settings.modules_path / chosen.file_name
            if not path.is_file():
                return None
            name = module.name if client.legacy_view else chosen.name
            ArenaRuntime().queue_module(name, path)
            return chosen.file_name
        except Exception as exc:  # noqa: BLE001 - publishing still succeeded
            print(f"[modules] could not queue {module.name} for the arena: {exc}")
            return None

    async def fill_missing_hashes(self, rows: list[ModuleVersion]) -> None:
        """SHA-256 for rows that have none (the backfill could not read
        files), computed once from the stored zip."""
        changed = False
        for row in rows:
            if row.sha256 or not row.file_name:
                continue
            path = settings.modules_path / row.file_name
            if not path.is_file():
                continue
            digest = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    digest.update(chunk)
            row.sha256 = digest.hexdigest()
            changed = True
        if changed:
            await self.db.flush()

    async def get_or_create_category(
        self, name: str, description: str = ""
    ) -> ModuleCategory:
        """Get or create a module category."""
        query = select(ModuleCategory).where(
            func.lower(ModuleCategory.name) == name.lower()
        )
        result = await self.db.execute(query)
        category = result.scalar_one_or_none()

        if not category:
            category = ModuleCategory(name=name, description=description)
            self.db.add(category)
            await self.db.flush()

        return category

    async def get_categories(self) -> list[ModuleCategory]:
        """Get all categories."""
        query = select(ModuleCategory).order_by(ModuleCategory.display_order)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def check_publish_permission(
        self, user: User, module_name: str, version: str
    ) -> dict:
        """
        Check if user can publish a module.
        Returns dict with can_publish, is_new, is_update, message, module_id.
        """
        module = await self.get_by_name(module_name)

        if module is None:
            # New module
            return {
                "can_publish": True,
                "is_new": True,
                "is_update": False,
                "message": "Ready to publish new module",
                "module_id": None,
            }

        # Check if user is owner
        if module.owner_id == user.id:
            return {
                "can_publish": True,
                "is_new": False,
                "is_update": True,
                "message": "Ready to update existing module",
                "module_id": module.id,
            }

        # Check if user is contributor
        is_contributor = any(c.user_id == user.id for c in module.contributors)
        if is_contributor:
            return {
                "can_publish": True,
                "is_new": False,
                "is_update": True,
                "message": "Ready to update module as contributor",
                "module_id": module.id,
            }

        return {
            "can_publish": False,
            "is_new": False,
            "is_update": False,
            "message": "Module name is reserved by another user",
            "module_id": module.id,
        }

    async def publish_outlook(
        self,
        module_name: str,
        version: str,
        min_game_version: str | None,
        battle_fmt: int | None,
    ) -> dict:
        """check-publish's version answer: the minimum declared, the
        server's floor for the content, and the version 1.0 players keep
        after this publish (None: they see no version of the module)."""
        minimum = game_version.normalize_minimum(min_game_version)
        floor, reason = game_version.content_floor(battle_fmt)
        module = await self.get_by_name(module_name)
        current = module.version if module is not None and module.file_name else None
        refused = (game_version.minimum_refusal(minimum)
                   or game_version.floor_refusal(minimum, floor, reason))
        legacy = version if (not refused and game_version.legacy_can_run(minimum)) else current
        return {
            "min_game_version": minimum,
            "server_floor": floor,
            "legacy_version": legacy,
        }

    async def create_module(
        self,
        owner_id: UUID,
        name: str,
        version: str,
        description: str | None = None,
        category_name: str | None = None,
    ) -> GameModule:
        """Create a new module."""
        category = None
        if category_name:
            category = await self.get_or_create_category(category_name)

        module = GameModule(
            owner_id=owner_id,
            name=name,
            version=version,
            description=description,
            category_id=category.id if category else None,
            status=ModuleStatus.DRAFT,
        )
        self.db.add(module)
        await self.db.flush()

        # Log activity
        await self.logging_service.log_activity(
            activity_type=ActivityType.MODULE_CREATED,
            user_id=owner_id,
            target_id=module.id,
            target_type="module",
            description=f"Module {name} created",
        )

        return module

    async def update_module(
        self,
        module: GameModule,
        version: str | None = None,
        description: str | None = None,
        category_name: str | None = None,
        name: str | None = None,
    ) -> GameModule:
        """Update module metadata."""
        if name and name != module.name:
            # Modules are matched case-insensitively (see get_by_name), so a
            # republish with corrected capitalisation lands on this record
            # rather than creating a second one -- but the stored name was
            # never refreshed, which is how "PENC" stayed listed as "PenC".
            module.name = name
        if version:
            module.version = version
        if description is not None:
            module.description = description
        if category_name:
            category = await self.get_or_create_category(category_name)
            module.category_id = category.id

        await self.db.flush()
        await self.db.refresh(module)

        # Log activity
        await self.logging_service.log_activity(
            activity_type=ActivityType.MODULE_UPDATED,
            user_id=module.owner_id,
            target_id=module.id,
            target_type="module",
            description=f"Module {module.name} updated to v{module.version}",
        )

        return module

    async def publish_module(
        self,
        user: User,
        module_name: str,
        zip_data: bytes,
    ) -> tuple[bool, str, GameModule | None]:
        """
        Publish or update a module from zip file.
        Returns (success, message, module).
        """
        self.last_publish = None
        try:
            # Read zip file: module.json, the game it asks for, and the
            # lowest game its content needs (battle.json format 2: 1.1.0).
            meta = read_module_zip(zip_data)
            if meta is None:
                return False, "module.json not found in zip file", None
            module_json = meta.module_json

            # Extract module info
            name = module_json.get("name", module_name)
            version = module_json.get("version", "1.0.0")
            description = module_json.get("description", "")
            category_name = module_json.get("category", "Custom")
            minimum = meta.min_game_version

            # A module must ask for at least the game its content needs: a
            # 1.0 editor republishing a 1.1 module drops the field.
            refusal = (game_version.minimum_refusal(minimum)
                       or game_version.floor_refusal(minimum, meta.floor, meta.floor_reason))
            if refusal:
                return False, refusal, None
            # Omnipet 1.0 clients get this version (it moves the 1.0 view).
            for_legacy = game_version.legacy_can_run(minimum)

            # Check permission
            permission = await self.check_publish_permission(user, name, version)
            if not permission["can_publish"]:
                return False, permission["message"], None

            # Create or get module
            if permission["is_new"]:
                module = await self.create_module(
                    owner_id=user.id,
                    name=name,
                    version=version,
                    description=description,
                    category_name=category_name,
                )
                rows: list[ModuleVersion] = []
            else:
                module = await self.get_by_id(permission["module_id"])
                if not module:
                    return False, "Module not found", None
                rows = await self.get_versions(module.id)
                if (not for_legacy and module.file_name
                        and module.version == version):
                    # Its zip is what 1.0 players download: replacing it
                    # with content they cannot run would reach them.
                    return False, (
                        f"{module.name} {version} is the version Omnipet 1.0 players "
                        f"download: publish content that needs Omnipet {minimum} "
                        "under a new version number"), None
                if for_legacy or not module.file_name:
                    module = await self.update_module(
                        module=module,
                        version=version,
                        description=description,
                        category_name=category_name,
                        name=name,
                    )
                else:
                    # A version 1.0 clients cannot run: their view (version,
                    # description, category) stays as it is.  The stored
                    # name is the module's identity and follows, as before;
                    # the 1.0 listing shows its own version's name.
                    module = await self.update_module(module=module, name=name)

            # Save zip file
            file_name = f"{module.id}_{version}.zip"
            file_path = settings.modules_path / file_name

            with open(file_path, "wb") as f:
                f.write(zip_data)

            # The version row (re-uploading a version replaces its row)
            sha256 = hashlib.sha256(zip_data).hexdigest()
            row = next((r for r in rows if r.version == version), None)
            if row is None:
                row = ModuleVersion(module_id=module.id, version=version)
                self.db.add(row)
                rows.append(row)
            # The newest upload is the newest version (clock_timestamp, not
            # now(): two uploads in one transaction still differ).
            row.created_at = func.clock_timestamp()
            row.name = name
            row.description = description
            row.file_name = file_name
            row.file_size = len(zip_data)
            row.sha256 = sha256
            row.min_game_version = minimum
            row.status = ModuleVersionStatus.PUBLISHED

            # Update module file info: the 1.0 view moves only to a version
            # a 1.0 client can run.
            if for_legacy:
                module.file_name = file_name
                module.file_size = len(zip_data)
            if module.status != ModuleStatus.PUBLISHED:
                # Only on a change: an UPDATE would move updated_at, which
                # the 1.0 public listing shows.
                module.status = ModuleStatus.PUBLISHED

            await self.db.flush()
            await self.db.refresh(row)
            self.last_publish = row

            # The arena picks the update up when the current season ends,
            # if its runtime's game can run this version.
            await self.queue_for_arena(module, rows, only_file=file_name)

            # Log activity
            await self.logging_service.log_activity(
                activity_type=ActivityType.MODULE_PUBLISHED,
                user_id=user.id,
                target_id=module.id,
                target_type="module",
                description=f"Module {name} v{version} published",
                log_metadata={"version": version, "size": len(zip_data),
                              "min_game_version": minimum,
                              "legacy_version": module.version if module.file_name else None},
            )

            return True, "Module published successfully", module

        except json.JSONDecodeError:
            return False, "Invalid module.json format", None
        except zipfile.BadZipFile:
            return False, "Invalid zip file", None
        except Exception as e:
            return False, f"Error publishing module: {str(e)}", None

    async def unpublish_module(
        self,
        user: User,
        module_id: UUID,
    ) -> tuple[bool, str]:
        """Unpublish a module (only owner can do this)."""
        module = await self.get_by_id(module_id)
        if not module:
            return False, "Module not found"

        if module.owner_id != user.id:
            return False, "Only the owner can unpublish a module"

        module.status = ModuleStatus.UNPUBLISHED
        await self.db.flush()

        # Log activity
        await self.logging_service.log_activity(
            activity_type=ActivityType.MODULE_UNPUBLISHED,
            user_id=user.id,
            target_id=module.id,
            target_type="module",
            description=f"Module {module.name} unpublished",
        )

        return True, "Module unpublished successfully"

    async def get_module_sprite(
        self, module_id: UUID, filename: str, client: ClientVersion = LEGACY_CLIENT
    ) -> bytes | None:
        """Extract a PNG sprite from the root of a module's zip file.

        A 1.0 client reads the 1.0 version's zip; a client that sent its
        version the zip of the version it is offered (the newest one when it
        can run none: the shop still shows the module, greyed).
        """
        module = await self.get_by_id(module_id)
        if not module:
            return None
        file_name = module.file_name
        if client.versioned:
            shown = (await self.resolve(module, client)).shown
            file_name = shown.file_name if shown else None
        if not file_name:
            return None

        file_path = settings.modules_path / file_name
        if not file_path.exists():
            return None

        with open(file_path, "rb") as f:
            zip_data = f.read()

        with zipfile.ZipFile(BytesIO(zip_data), "r") as zf:
            if filename not in zf.namelist():
                return None
            with zf.open(filename) as img_file:
                return img_file.read()

    async def get_module_file(
        self,
        module_id: UUID,
        client: ClientVersion = LEGACY_CLIENT,
        version: str | None = None,
    ) -> tuple[bytes, str] | None:
        """Get module zip file data and filename.

        Without *version*: the version *client* is offered (a 1.0 client the
        1.0 view, as always; None when the module has no version it can
        run).  With *version*: that published version, only if *client* can
        run it.
        """
        module = await self.get_by_id(module_id)
        if not module:
            return None
        file_name = module.file_name
        if version is not None:
            row = next((r for r in await self.get_versions(module.id)
                        if r.version == version
                        and _status_value(r) == ModuleVersionStatus.PUBLISHED.value), None)
            file_name = (row.file_name if row is not None
                         and client.can_run(row.min_game_version) else None)
        elif client.versioned:
            chosen = (await self.resolve(module, client)).chosen
            file_name = chosen.file_name if chosen else None
        if not file_name:
            return None

        file_path = settings.modules_path / file_name
        if not file_path.exists():
            return None

        with open(file_path, "rb") as f:
            data = f.read()

        # Increment download count
        module.download_count += 1
        await self.db.flush()

        # Log activity
        await self.logging_service.log_activity(
            activity_type=ActivityType.MODULE_DOWNLOADED,
            target_id=module.id,
            target_type="module",
            description=f"Module {module.name} downloaded",
        )

        return data, file_name

    async def list_modules(
        self,
        category_id: UUID | None = None,
        status: ModuleStatus | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
        client: ClientVersion = LEGACY_CLIENT,
    ) -> tuple[list[GameModule], int]:
        """List modules with optional filters.

        Only modules *client* is offered: a 1.0 client never sees a module
        with no 1.0 version.
        """
        query = (
            select(GameModule)
            .options(
                selectinload(GameModule.owner),
                selectinload(GameModule.category),
            )
            .where(offered_filter(client))
        )

        # Apply filters
        if category_id:
            query = query.where(GameModule.category_id == category_id)
        if status:
            query = query.where(GameModule.status == status)
        else:
            # Default to published modules
            query = query.where(GameModule.status == ModuleStatus.PUBLISHED)
        if search:
            search_pattern = f"%{search}%"
            query = query.where(
                or_(
                    GameModule.name.ilike(search_pattern),
                    GameModule.description.ilike(search_pattern),
                )
            )

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        count_result = await self.db.execute(count_query)
        total = count_result.scalar_one()

        # Apply pagination
        query = (
            query.order_by(GameModule.updated_at.desc())
            .limit(limit)
            .offset(offset)
        )

        result = await self.db.execute(query)
        modules = list(result.scalars().all())

        return modules, total

    async def get_user_modules(self, user_id: UUID) -> list[GameModule]:
        """Get all modules owned by or contributed to by a user."""
        query = (
            select(GameModule)
            .options(
                selectinload(GameModule.owner),
                selectinload(GameModule.category),
                selectinload(GameModule.contributors),
            )
            .outerjoin(ModuleContributor)
            .where(
                or_(
                    GameModule.owner_id == user_id,
                    ModuleContributor.user_id == user_id,
                )
            )
            .distinct()
            .order_by(GameModule.updated_at.desc())
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def add_contributor(
        self,
        owner: User,
        module_id: UUID,
        contributor_nickname: str,
    ) -> tuple[bool, str]:
        """Add a contributor to a module."""
        module = await self.get_by_id(module_id)
        if not module:
            return False, "Module not found"

        if module.owner_id != owner.id:
            return False, "Only the owner can manage contributors"

        # Find contributor user
        contributor = await self.user_service.get_by_nickname(contributor_nickname)
        if not contributor:
            return False, f"User '{contributor_nickname}' not found"

        if contributor.id == owner.id:
            return False, "Cannot add yourself as a contributor"

        # Check if already a contributor
        existing = any(c.user_id == contributor.id for c in module.contributors)
        if existing:
            return False, f"'{contributor_nickname}' is already a contributor"

        # Add contributor
        mc = ModuleContributor(
            user_id=contributor.id,
            module_id=module.id,
            added_by=owner.id,
        )
        self.db.add(mc)
        await self.db.flush()

        # Log activity
        await self.logging_service.log_activity(
            activity_type=ActivityType.MODULE_CONTRIBUTOR_ADDED,
            user_id=owner.id,
            target_id=module.id,
            target_type="module",
            description=f"Contributor {contributor_nickname} added to {module.name}",
            log_metadata={"contributor_id": str(contributor.id)},
        )

        return True, f"'{contributor_nickname}' added as contributor"

    async def remove_contributor(
        self,
        owner: User,
        module_id: UUID,
        contributor_nickname: str,
    ) -> tuple[bool, str]:
        """Remove a contributor from a module."""
        module = await self.get_by_id(module_id)
        if not module:
            return False, "Module not found"

        if module.owner_id != owner.id:
            return False, "Only the owner can manage contributors"

        # Find contributor
        contributor = await self.user_service.get_by_nickname(contributor_nickname)
        if not contributor:
            return False, f"User '{contributor_nickname}' not found"

        # Find and remove contributor relationship
        for mc in module.contributors:
            if mc.user_id == contributor.id:
                await self.db.delete(mc)
                await self.db.flush()

                # Log activity
                await self.logging_service.log_activity(
                    activity_type=ActivityType.MODULE_CONTRIBUTOR_REMOVED,
                    user_id=owner.id,
                    target_id=module.id,
                    target_type="module",
                    description=f"Contributor {contributor_nickname} removed from {module.name}",
                )

                return True, f"'{contributor_nickname}' removed from contributors"

        return False, f"'{contributor_nickname}' is not a contributor"

    async def get_contributors(self, module_id: UUID) -> list[ModuleContributor]:
        """Get all contributors for a module."""
        query = (
            select(ModuleContributor)
            .options(selectinload(ModuleContributor.user))
            .where(ModuleContributor.module_id == module_id)
            .order_by(ModuleContributor.added_at)
        )
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def update_contributors(
        self,
        owner: User,
        module_id: UUID,
        contributor_nicknames: list[str],
    ) -> tuple[bool, str, list[str]]:
        """
        Update the list of contributors for a module.
        Returns (success, message, invalid_nicknames).
        """
        module = await self.get_by_id(module_id)
        if not module:
            return False, "Module not found", []

        if module.owner_id != owner.id:
            return False, "Only the owner can manage contributors", []

        # Validate all nicknames
        valid_users = await self.user_service.get_users_by_nicknames(contributor_nicknames)
        valid_nicknames = {u.nickname.lower() for u in valid_users}
        invalid_nicknames = [
            n for n in contributor_nicknames if n.lower() not in valid_nicknames
        ]

        if invalid_nicknames:
            return False, f"Some users not found: {', '.join(invalid_nicknames)}", invalid_nicknames

        # Get current contributors
        current_ids = {c.user_id for c in module.contributors}
        new_ids = {u.id for u in valid_users if u.id != owner.id}

        # Remove contributors not in new list
        for mc in module.contributors:
            if mc.user_id not in new_ids:
                await self.db.delete(mc)

        # Add new contributors
        for user in valid_users:
            if user.id != owner.id and user.id not in current_ids:
                mc = ModuleContributor(
                    user_id=user.id,
                    module_id=module.id,
                    added_by=owner.id,
                )
                self.db.add(mc)

        await self.db.flush()

        return True, "Contributors updated successfully", []
