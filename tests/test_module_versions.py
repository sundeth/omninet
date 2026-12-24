"""Module versions by game version (Omnipet 1.1): plan-module-min-version.md.

Protects: a client that sends no game version (Omnipet 1.0.0 / 1.0.1, Module
Editor 1.0) gets exactly the listing, downloads and names it got before
versions existed, and never sees a module with no 1.0 version; a client that
sends ``X-Omnipet-Version`` (or ``?game_version=``) gets the newest published
version its game can run, or ``compatible: false``; publishing refuses a zip
that asks for less than its content needs and never moves the 1.0 view to a
version 1.0 cannot run; a withdrawn version falls back to the one before; the
arena queues only what its runtime's own game can run; and an Omnipet 1.0
viewer can replay a battle against a module it cannot have.

Three parts:
- plain logic (parsing, choosing a version, the floor, zips, battle logs);
- the services and routes over an in-memory stand-in for the database
  (``store``): every query method the paths here use is replaced, so these
  run anywhere;
- the same against Postgres (the migration up and down, a publish flow), only
  when ARENA_TEST_DATABASE_URL names a disposable database whose name
  contains "test" (conftest.py; its user and module tables are truncated).
"""
import asyncio
import io
import itertools
import json
import os
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.sql.elements import ClauseElement

from omninet import game_version as gv
from omninet.game_version import LEGACY_CLIENT, ClientVersion
from omninet.models.battle import BattleResult
from omninet.models.module import (
    GameModule,
    ModuleCategory,
    ModuleStatus,
    ModuleVersion,
    ModuleVersionStatus,
)
from omninet.models.user import User
from omninet.schemas.shop import ModuleShopListItem, ModuleShopListResponse
from omninet.services import module as module_service_module
from omninet.services.battle import BattleService, battle_log_for_legacy_viewer
from omninet.services.module import ModuleService, read_module_zip, resolve_versions
from omninet.services.shop import ShopService

V11 = {gv.VERSION_HEADER: "1.1.0"}
REFUSAL_NO_MINIMUM = ("This module uses journeys (battle.json format 2) but asks for no "
                      "game version: set Requires Omnipet in Module Editor 1.1")
#: The fields of a 1.0 shop listing entry, in order (omninet 4e88862).
SHOP_1_0_FIELDS = ["id", "name", "version", "description", "category", "price",
                   "owner_nickname", "is_official"]
#: The fields of a 1.0 public listing entry, in order (omninet 4e88862).
LIST_1_0_FIELDS = ["id", "name", "version", "description", "category_name", "status",
                   "owner_nickname", "download_count", "updated_at"]
VERSION_FIELDS = {"min_game_version", "compatible", "latest_version", "latest_min_game_version"}


def module_zip(name: str, version: str, *, battle_format: int | None = None,
               min_game_version=None, description: str = "", category: str = "Classics",
               folder: bool = False, bom: bool = False, extra: dict | None = None) -> bytes:
    """A module zip as the Module Editor publishes it (its files at the root;
    *folder* puts them in a folder named after the module)."""
    meta = {"name": name, "version": version, "description": description,
            "category": category}
    if min_game_version is not None:
        meta["min_game_version"] = min_game_version
    prefix = f"{name}/" if folder else ""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(f"{prefix}module.json", json.dumps(meta))
        zf.writestr(f"{prefix}monster.json", json.dumps({"monster": []}))
        if battle_format is not None:
            battle = {"format": battle_format, "journeys": []} if battle_format >= 2 \
                else {"enemies": []}
            text = json.dumps(battle).encode("utf-8")
            zf.writestr(f"{prefix}battle.json", (b"\xef\xbb\xbf" + text) if bom else text)
        zf.writestr(f"{prefix}logo.png", f"logo of {name} {version}".encode())
        for member, data in (extra or {}).items():
            zf.writestr(member, data)
    return buffer.getvalue()


# ===========================================================================
# 1. Plain logic
# ===========================================================================

@pytest.mark.parametrize("text, parsed", [
    ("1.1", (1, 1, 0)), ("1.1.0", (1, 1, 0)), ("1", (1, 0, 0)), ("9.9", (9, 9, 0)),
    ("1.1.0 Beta 1", (1, 1, 0)), (" 1.0.1 ", (1, 0, 1)), ("10.20.30", (10, 20, 30)),
    ("1.1.0.0", None), ("v1.1", None), ("1.x", None), ("1..1", None), ("", None),
    ("   ", None), (None, None), ("Beta 1.1", None), ("1.1-beta", None), (True, None),
    (1.1, (1, 1, 0)),
])
def test_versions_are_read_as_the_game_reads_them(text, parsed):
    assert gv.parse(text) == parsed


def test_a_minimum_is_none_empty_or_a_version_and_unreadable_runs_nowhere():
    for none in (None, "", "   ", 0):
        assert gv.normalize_minimum(none) is None
        assert gv.can_run((1, 0, 1), none)
    assert gv.normalize_minimum(" 1.1.0 ") == "1.1.0"
    assert gv.can_run((1, 1, 0), "1.1") and gv.can_run((1, 1, 0), "1.1.0 Beta 2")
    assert not gv.can_run((1, 0, 1), "1.1.0")
    assert not gv.can_run((9, 9, 0), "soon"), "an unreadable minimum is never satisfied"
    assert gv.legacy_can_run(None) and gv.legacy_can_run("1.0.1") and gv.legacy_can_run("1.0")
    assert not gv.legacy_can_run("1.0.2")


def test_the_client_version_comes_from_the_header_else_the_query():
    none = ClientVersion.from_request_values(None, None)
    assert not none.versioned and none.legacy_view and none.effective == (1, 0, 1)
    assert ClientVersion.from_request_values("", "") == none
    header = ClientVersion.from_request_values("1.1.0 Beta 1", "9.9")
    assert header.version == (1, 1, 0) and header.raw == "1.1.0 Beta 1"
    query = ClientVersion.from_request_values(None, "1.1")
    assert query.version == (1, 1, 0) and not query.legacy_view
    # The header wins, even an unreadable one: that client is a 1.0 client.
    garbage = ClientVersion.from_request_values("not a version", "1.1.0")
    assert not garbage.versioned and garbage.legacy_view
    old = ClientVersion.from_request_values("1.0.1", None)
    assert old.versioned and old.legacy_view, "1.0.1 named outright still gets the 1.0 view"


_clock = itertools.count()


def row(version, minimum=None, status="published", name="DMC", file_name=None,
        description=None, sha=None):
    """A version row as plain data, each one uploaded after the last."""
    return SimpleNamespace(
        version=version, min_game_version=minimum, status=status, name=name,
        description=description, file_name=file_name or f"dmc_{version}.zip",
        file_size=len(version), sha256=sha,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=next(_clock)))


def plain_module(version="1.0.4", file_name="dmc_1.0.4.zip", name="DMC"):
    return SimpleNamespace(name=name, version=version, file_name=file_name, file_size=7,
                           description="the 1.0 text")


@pytest.mark.parametrize("sent, expected", [
    (None, "1.0.4"), ("1.0.1", "1.0.4"), ("1.0.0", "1.0.4"), ("garbage", "1.0.4"),
    ("1.1.0", "1.0.5"), ("1.1.9", "1.0.5"), ("1.2", "1.0.6"), ("9.9", "1.0.6"),
])
def test_each_client_gets_the_newest_version_it_can_run(sent, expected):
    rows = [row("1.0.4"), row("1.0.5", "1.1.0"), row("1.0.6", "1.2.0")]
    client = ClientVersion.from_request_values(sent, None)
    chosen = resolve_versions(plain_module(), client, rows)
    assert chosen.chosen.version == expected
    assert chosen.latest.version == "1.0.6" and chosen.latest.min_game_version == "1.2.0"
    assert chosen.compatible


def test_upload_order_decides_never_the_version_string():
    rows = [row("1.0.10"), row("1.0.9", "1.1.0")]  # 1.0.9 uploaded last
    chosen = resolve_versions(plain_module("1.0.10", "dmc_1.0.10.zip"),
                              ClientVersion((1, 1, 0)), rows).chosen
    assert chosen.version == "1.0.9"


def test_a_module_with_no_version_for_the_client_is_not_compatible():
    module = plain_module(version="1.0.0", file_name=None, name="TAMA")
    rows = [row("1.0.0", "1.1.0", name="TAMA")]
    for_1_0 = resolve_versions(module, LEGACY_CLIENT, rows)
    assert for_1_0.chosen is None and not for_1_0.compatible
    assert for_1_0.shown.version == "1.0.0" and for_1_0.shown.min_game_version == "1.1.0"
    assert resolve_versions(module, ClientVersion((1, 1, 0)), rows).chosen.version == "1.0.0"
    needs_1_2 = [row("1.0.1", "1.2.0", name="TAMA")]
    later = resolve_versions(module, ClientVersion((1, 1, 0)), needs_1_2)
    assert not later.compatible and later.latest.min_game_version == "1.2.0"


def test_withdrawn_versions_are_skipped_and_a_module_without_rows_keeps_its_1_0_view():
    rows = [row("1.0.4"), row("1.0.5", "1.1.0", status="withdrawn")]
    assert resolve_versions(plain_module(), ClientVersion((1, 1, 0)), rows).chosen.version == "1.0.4"
    alone = resolve_versions(plain_module(), ClientVersion((1, 1, 0)), [])
    assert alone.chosen.version == "1.0.4" and alone.chosen.file_name == "dmc_1.0.4.zip"


def test_the_1_0_view_keeps_the_name_of_its_own_version_after_a_rename_in_place():
    # omninet_rename_dmvr_20261122.py renames game_modules.name in place.
    module = plain_module(name="DMVR", version="1.0.7", file_name="dmc_1.0.7.zip")
    rows = [row("1.0.7", name="DMRV"), row("1.0.8", "1.1.0", name="DMVR")]
    assert module_service_module.legacy_name(module, rows) == "DMRV"
    assert resolve_versions(module, LEGACY_CLIENT, rows).chosen.name == "DMRV"
    assert resolve_versions(module, ClientVersion((1, 1, 0)), rows).chosen.name == "DMVR"


def test_the_floor_refuses_a_journeys_module_that_asks_for_no_game():
    assert gv.content_floor(2) == ("1.1.0", "journeys (battle.json format 2)")
    assert gv.content_floor(1) == (None, None) and gv.content_floor(None) == (None, None)
    floor, reason = gv.content_floor(2)
    assert gv.floor_refusal(None, floor, reason) == REFUSAL_NO_MINIMUM
    assert gv.floor_refusal("", floor, reason) == REFUSAL_NO_MINIMUM
    assert "asks for 1.0.5" in gv.floor_refusal("1.0.5", floor, reason)
    assert gv.floor_refusal("1.1", floor, reason) is None
    assert gv.floor_refusal("1.2.0", floor, reason) is None
    assert gv.floor_refusal(None, None, None) is None
    assert gv.minimum_refusal("next year") and gv.minimum_refusal("1.1.0") is None


def test_zips_are_read_for_their_minimum_and_battle_format():
    meta = read_module_zip(module_zip("DMC", "1.0.5", battle_format=2, min_game_version="1.1.0",
                                      folder=True))
    assert (meta.min_game_version, meta.battle_format, meta.floor) == ("1.1.0", 2, "1.1.0")
    flat = read_module_zip(module_zip("DMC", "1.0.5", battle_format=2, folder=False, bom=True))
    assert (flat.min_game_version, flat.battle_format, flat.floor) == (None, 2, "1.1.0")
    old = read_module_zip(module_zip("DMC", "1.0.4", battle_format=1, min_game_version=""))
    assert (old.min_game_version, old.floor) == (None, None)
    assert read_module_zip(module_zip("DMC", "1.0.4")).battle_format is None
    # Another folder's battle.json is not this module's.
    for folder in (False, True):
        stray = read_module_zip(module_zip("DMC", "1.0.4", folder=folder, extra={
            "other/battle.json": json.dumps({"format": 2})}))
        assert stray.floor is None


def _log(attacker_modules, defender_modules):
    def pets(modules, owner):
        return [{"module": m, "module_version": "1.0.0", "name": f"{owner}{i}", "version": 1,
                 "index": i, "stage": 3, "attribute": "Va", "level": 1, "power": 40 + i,
                 "hp": 12, "atk_main": 3, "atk_alt": 4, "atk_alt_2": 0, "traited": False,
                 "shook": False} for i, m in enumerate(modules)]
    return {"version": 2, "attacker": {"nickname": "alice", "pets": pets(attacker_modules, "a")},
            "defender": {"nickname": "bob", "pets": pets(defender_modules, "d")},
            "hp": {"team1": [12], "team2": [12]}, "result": {"winner": "device1"}}


def test_a_1_0_viewer_sees_opponents_of_modules_it_cannot_have_under_its_own_module():
    listed = {"DMC", "DMX", "DMRV"}
    log = _log(["DMX", "DMC"], ["TAMA", "DMC", "DMVR", None])
    seen = battle_log_for_legacy_viewer(log, "attacker", listed)
    assert [p["module"] for p in seen["defender"]["pets"]] == ["DMX", "DMC", "DMX", "DMX"]
    # Only the module changed: the battle replays as it was fought.
    for before, after in zip(log["defender"]["pets"], seen["defender"]["pets"]):
        assert {k: v for k, v in before.items() if k != "module"} == \
               {k: v for k, v in after.items() if k != "module"}
    assert seen["attacker"] == log["attacker"] and seen["result"] == log["result"]
    assert log["defender"]["pets"][0]["module"] == "TAMA", "the stored log is never changed"
    # The defender's view: the attacker side is the opponent.
    as_defender = battle_log_for_legacy_viewer(_log(["TAMA"], ["DMC"]), "defender", listed)
    assert as_defender["attacker"]["pets"][0]["module"] == "DMC"
    # Its own first module that 1.0 lists stands in.
    own_unlisted = battle_log_for_legacy_viewer(_log(["DINOKUN", "DMX"], ["TAMA"]),
                                                "attacker", listed)
    assert own_unlisted["defender"]["pets"][0]["module"] == "DMX"


def test_opponents_of_listed_modules_are_left_as_they_are():
    log = _log(["DMC"], ["DMX", "DMC"])
    assert battle_log_for_legacy_viewer(log, "attacker", {"DMC", "DMX"}) is log
    assert battle_log_for_legacy_viewer(None, "attacker", {"DMC"}) is None
    assert battle_log_for_legacy_viewer({"version": 1}, "attacker", {"DMC"}) == {"version": 1}


def test_the_arena_runtime_reports_its_game_version(tmp_path):
    from omninet.arena.runtime import ArenaRuntime
    runtime = ArenaRuntime(tmp_path / "arena")
    assert runtime.game_version() is None
    # The live snapshot's src/core/version.py ...
    live = runtime.runtimes_dir / "20260101-000000-000000"
    (live / "src" / "core").mkdir(parents=True)
    (live / "src" / "core" / "version.py").write_text('"""doc"""\n\nVERSION = "1.0.1"\n')
    (runtime.runtimes_dir / "current.json").write_text(json.dumps({"version": live.name}))
    assert runtime.game_version() == "1.0.1"
    # ... unless a build is queued: the next rollover runs that one.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("Omnipet/src/battle/arena/engine.py", "# engine")
        zf.writestr("Omnipet/src/core/version.py", "VERSION = '1.1.0 Beta 1'\n")
    runtime.queue_omnipet(buffer.getvalue())
    assert runtime.game_version() == "1.1.0 Beta 1"


def test_the_listing_filters_compile_for_postgres():
    from sqlalchemy.dialects import postgresql
    legacy = str(module_service_module.offered_filter(LEGACY_CLIENT).compile(
        dialect=postgresql.dialect()))
    assert legacy == "game_modules.file_name IS NOT NULL"
    versioned = str(module_service_module.offered_filter(ClientVersion((1, 1, 0))).compile(
        dialect=postgresql.dialect()))
    assert versioned.startswith("game_modules.file_name IS NOT NULL OR")
    assert "EXISTS (SELECT module_versions.id" in versioned
    assert "module_versions.module_id = game_modules.id" in versioned
    assert "module_versions.status" in versioned


def test_the_migration_only_adds_and_backfills_with_no_minimum():
    import importlib.util
    path = os.path.join(os.path.dirname(__file__), "..", "alembic", "versions",
                        "20261222_000000_module_versions.py")
    spec = importlib.util.spec_from_file_location("migration_module_versions", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("20261222modver", "20261021contrib")
    upgrade = " ".join(migration.UPGRADE_SQL)
    assert "CREATE TABLE IF NOT EXISTS module_versions" in upgrade
    assert "ON CONFLICT (module_id, version) DO NOTHING" in upgrade
    assert "WHERE m.file_name IS NOT NULL" in upgrade
    for word in ("ALTER TABLE game_modules", "UPDATE game_modules", "DELETE FROM", "DROP"):
        assert word not in upgrade
    assert migration.DOWNGRADE_SQL == ("DROP TABLE IF EXISTS module_versions",)


# ===========================================================================
# 2. Services and routes over an in-memory stand-in for the database
# ===========================================================================

class MemoryDb:
    """Just enough of an AsyncSession: objects are kept in lists, and every
    query the paths under test run is a replaced service method (below)."""

    def __init__(self):
        self.modules: dict[uuid.UUID, GameModule] = {}
        self.rows: list[ModuleVersion] = []
        self.categories: dict[str, ModuleCategory] = {}
        self.users: dict[uuid.UUID, User] = {}
        self.battles: dict[uuid.UUID, SimpleNamespace] = {}
        self.logs: list = []
        self._tick = itertools.count(1)

    def now(self) -> datetime:
        return datetime(2026, 12, 22, tzinfo=UTC) + timedelta(seconds=next(self._tick))

    def add(self, obj):
        if isinstance(obj, GameModule):
            obj.id = obj.id or uuid.uuid4()
            for key, value in (("file_size", 0), ("download_count", 0), ("price", 0),
                               ("sell_count", 0), ("is_official", False)):
                if getattr(obj, key) is None:
                    setattr(obj, key, value)
            obj.created_at = obj.updated_at = self.now()
            self.modules[obj.id] = obj
        elif isinstance(obj, ModuleVersion):
            self.rows.append(obj)
        elif isinstance(obj, ModuleCategory):
            pass
        else:
            self.logs.append(obj)

    def _settle(self):
        for module in self.modules.values():
            if module.category is None and module.category_id is not None:
                module.category = next(c for c in self.categories.values()
                                       if c.id == module.category_id)
            if module.owner is None and module.owner_id in self.users:
                module.owner = self.users[module.owner_id]
        for r in self.rows:
            r.id = r.id or uuid.uuid4()
            if r.created_at is None or isinstance(r.created_at, ClauseElement):
                r.created_at = self.now()

    async def flush(self):
        self._settle()

    async def refresh(self, obj, attribute_names=None):
        self._settle()

    async def commit(self):
        self._settle()

    async def rollback(self):
        pass

    async def close(self):
        pass

    async def execute(self, *args, **kwargs):
        raise AssertionError("a query that the in-memory tests do not stand in for")


def _offered(db: MemoryDb, module, client: ClientVersion) -> bool:
    """offered_filter, in Python."""
    if module.file_name:
        return True
    return client.versioned and any(
        r.module_id == module.id and r.status == ModuleVersionStatus.PUBLISHED for r in db.rows)


@pytest.fixture
def store(monkeypatch, tmp_path):
    """The in-memory database, the storage folders in tmp, and the arena's
    game version (store.arena_version) under the test's control."""
    from omninet.config import settings

    db = MemoryDb()
    db.arena_version = LEGACY_CLIENT
    monkeypatch.setattr(settings, "modules_storage_path", str(tmp_path / "modules"))
    monkeypatch.setattr(settings, "arena_storage_path", str(tmp_path / "arena"))
    monkeypatch.setattr(module_service_module, "arena_client_version", lambda: db.arena_version)
    import omninet.routes.arena as arena_routes
    monkeypatch.setattr(arena_routes, "arena_client_version", lambda: db.arena_version)

    async def get_by_name(self, name):
        return next((m for m in self.db.modules.values() if m.name.lower() == name.lower()), None)

    async def get_by_id(self, module_id):
        return self.db.modules.get(module_id)

    async def get_versions(self, module_id):
        rows = [r for r in self.db.rows if r.module_id == module_id]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)

    async def versions_by_module(self, module_ids):
        ids = set(module_ids)
        grouped = {m: [] for m in ids}
        for r in self.db.rows:
            if r.module_id in ids:
                grouped[r.module_id].append(r)
        return grouped

    async def get_or_create_category(self, name, description=""):
        if name.lower() not in self.db.categories:
            self.db.categories[name.lower()] = ModuleCategory(
                id=uuid.uuid4(), name=name, description=None, display_order=0)
        return self.db.categories[name.lower()]

    async def list_published(self):
        return [m for m in self.db.modules.values() if m.status == ModuleStatus.PUBLISHED]

    async def list_modules(self, category_id=None, status=None, search=None, limit=50,
                           offset=0, client=LEGACY_CLIENT):
        found = [m for m in self.db.modules.values()
                 if m.status == (status or ModuleStatus.PUBLISHED) and _offered(self.db, m, client)]
        found.sort(key=lambda m: m.updated_at, reverse=True)
        return found[offset:offset + limit], len(found)

    async def get_user_modules(self, user_id):
        return [m for m in self.db.modules.values() if m.owner_id == user_id]

    async def shop_list_modules(self, category=None, client=LEGACY_CLIENT):
        found = [m for m in self.db.modules.values()
                 if m.status == ModuleStatus.PUBLISHED and _offered(self.db, m, client)
                 and (not category or (m.category and m.category.name == category))]
        return sorted(found, key=lambda m: m.name)

    async def battle_by_id(self, battle_id):
        return self.db.battles.get(battle_id)

    for name, function in (("get_by_name", get_by_name), ("get_by_id", get_by_id),
                           ("get_versions", get_versions),
                           ("versions_by_module", versions_by_module),
                           ("get_or_create_category", get_or_create_category),
                           ("list_published", list_published), ("list_modules", list_modules),
                           ("get_user_modules", get_user_modules)):
        monkeypatch.setattr(ModuleService, name, function)
    monkeypatch.setattr(ShopService, "list_modules", shop_list_modules)
    monkeypatch.setattr(ShopService, "get_module", get_by_id)
    monkeypatch.setattr(BattleService, "get_by_id", battle_by_id)
    return db


@pytest.fixture
def owner(store):
    user = User(id=uuid.uuid4(), nickname="owner", email="owner@test.local",
                password_hash="x", is_active=True)
    store.users[user.id] = user
    return user


@pytest.fixture
def api(store, owner):
    from omninet.database import get_db
    from omninet.routes.admin import router as admin_router
    from omninet.routes.battles import router as battles_router
    from omninet.routes.deps import get_admin_user, get_current_user
    from omninet.routes.modules import router as modules_router
    from omninet.routes.shop import router as shop_router

    app = FastAPI()
    for router in (modules_router, shop_router, battles_router, admin_router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: store
    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_admin_user] = lambda: owner

    # The 1.0 shop listing as omninet 4e88862 built it (routes/shop.py), over
    # every published module: what a 1.0 client got before versions existed.
    @app.get("/frozen-1.0/shop/modules", response_model=ModuleShopListResponse)
    async def frozen_shop_listing():
        from omninet.config import settings
        modules = sorted((m for m in store.modules.values()
                          if m.status == ModuleStatus.PUBLISHED), key=lambda m: m.name)
        items = [
            ModuleShopListItem(
                id=m.id,
                name=m.name,
                version=m.version,
                description=m.description,
                category=m.category.name if m.category else None,
                price=settings.module_fixed_price,
                owner_nickname=m.owner.nickname if m.owner else "Unknown",
                is_official=m.is_official,
            )
            for m in modules
        ]
        return ModuleShopListResponse(modules=items, total=len(items))

    return TestClient(app)


def publish(api, data: bytes, headers=None):
    return api.post("/api/v1/modules/publish", headers=headers or {},
                    files={"file": ("module.zip", data, "application/zip")})


def production_1_0(api):
    """Today's production in small: modules published by 1.0 editors."""
    for name, version in (("DMC", "1.0.4"), ("DMX", "1.0.2"), ("PENC", "1.0.1")):
        answer = publish(api, module_zip(name, version, battle_format=1,
                                         description=f"{name} for everyone"))
        assert answer.status_code == 200, answer.text


def publish_1_1(api, headers=None):
    """The 1.1 modules: DMC's next version and a module 1.0 never had."""
    for name, version in (("DMC", "1.0.5"), ("TAMA", "1.0.0")):
        answer = publish(api, module_zip(name, version, battle_format=2, min_game_version="1.1.0",
                                         description=f"{name} for 1.1"), headers)
        assert answer.status_code == 200, answer.text


def test_the_1_0_listing_is_byte_for_byte_what_1_0_clients_got_and_stays_so(api, store):
    production_1_0(api)
    before = api.get("/api/v1/shop/modules")
    frozen = api.get("/frozen-1.0/shop/modules")
    assert before.status_code == 200
    assert before.content == frozen.content, "the 1.0 view changed"
    entries = before.json()["modules"]
    assert [list(e) for e in entries] == [SHOP_1_0_FIELDS] * 3
    assert [(e["name"], e["version"]) for e in entries] == [
        ("DMC", "1.0.4"), ("DMX", "1.0.2"), ("PENC", "1.0.1")]
    downloads_before = {e["id"]: api.get(f"/api/v1/modules/{e['id']}/download").content
                        for e in entries}
    public_before = api.get("/api/v1/modules").content

    publish_1_1(api)

    after = api.get("/api/v1/shop/modules")
    assert after.content == before.content, "a 1.1 publish reached the 1.0 listing"
    assert after.headers["vary"] == gv.VERSION_HEADER
    assert all(f not in after.text for f in VERSION_FIELDS)
    public_after = api.get("/api/v1/modules")
    assert public_after.content == public_before, "a 1.1 publish reached the 1.0 public list"
    assert [list(e) for e in public_after.json()["items"]] == [LIST_1_0_FIELDS] * 3
    assert {e["version"] for e in public_after.json()["items"]} == {"1.0.4", "1.0.2", "1.0.1"}
    for module_id, data in downloads_before.items():
        assert api.get(f"/api/v1/modules/{module_id}/download").content == data
    assert "TAMA" not in api.get("/api/v1/modules").text


def test_a_versioned_client_gets_the_newest_version_its_game_can_run(api, store):
    production_1_0(api)
    publish_1_1(api)
    shop = api.get("/api/v1/shop/modules", headers=V11)
    assert shop.headers["vary"] == gv.VERSION_HEADER
    entries = {e["name"]: e for e in shop.json()["modules"]}
    assert set(entries) == {"DMC", "DMX", "PENC", "TAMA"}
    dmc = entries["DMC"]
    assert list(dmc)[:len(SHOP_1_0_FIELDS)] == SHOP_1_0_FIELDS, "fields are only added"
    assert (dmc["version"], dmc["min_game_version"], dmc["compatible"]) == ("1.0.5", "1.1.0", True)
    assert (dmc["latest_version"], dmc["latest_min_game_version"]) == ("1.0.5", "1.1.0")
    assert dmc["description"] == "DMC for 1.1"
    assert (entries["DMX"]["version"], entries["DMX"]["min_game_version"]) == ("1.0.2", None)
    assert entries["TAMA"]["compatible"] and entries["TAMA"]["version"] == "1.0.0"

    # The query parameter works too; the header wins over it.
    by_query = api.get("/api/v1/shop/modules?game_version=1.1").json()["modules"]
    assert {e["name"]: e["version"] for e in by_query}["DMC"] == "1.0.5"
    header_wins = api.get("/api/v1/shop/modules?game_version=1.1",
                          headers={gv.VERSION_HEADER: "1.0.1"}).json()["modules"]
    assert {e["name"]: e["version"] for e in header_wins}["DMC"] == "1.0.4"

    # A game that names 1.0.1 outright: the 1.0 versions, and TAMA greyed.
    old = {e["name"]: e for e in api.get(
        "/api/v1/shop/modules", headers={gv.VERSION_HEADER: "1.0.1"}).json()["modules"]}
    assert old["DMC"]["version"] == "1.0.4" and old["DMC"]["compatible"]
    assert old["DMC"]["latest_version"] == "1.0.5"
    assert (old["TAMA"]["compatible"], old["TAMA"]["min_game_version"]) == (False, "1.1.0")

    # 9.9: still the newest there is.
    future = {e["name"]: e["version"] for e in api.get(
        "/api/v1/shop/modules", headers={gv.VERSION_HEADER: "9.9"}).json()["modules"]}
    assert future["DMC"] == "1.0.5"

    public = {e["name"]: e for e in api.get("/api/v1/modules", headers=V11).json()["items"]}
    assert public["DMC"]["version"] == "1.0.5" and public["TAMA"]["compatible"]
    assert list(public["DMC"])[:len(LIST_1_0_FIELDS)] == LIST_1_0_FIELDS


def test_a_download_leaves_in_blocks_with_the_database_let_go(api, store, monkeypatch):
    """A zip sent line by line cost a minute of CPU for 95 MB, and the
    counter's row stayed locked until the player had the whole file."""
    from omninet.config import settings
    production_1_0(api)
    dmc = next(m for m in store.modules.values() if m.name == "DMC")
    data = b"\n" * 200_000
    (settings.modules_path / dmc.file_name).write_bytes(data)
    events = []

    async def commit():
        events.append("commit")

    async def send(message):
        events.append(len(message.get("body", b"")))

    async def receive():
        await asyncio.Event().wait()

    monkeypatch.setattr(store, "commit", commit)
    path = f"/api/v1/modules/{dmc.id}/download"
    asyncio.run(api.app({"type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
                         "query_string": b"", "headers": [], "scheme": "http", "http_version": "1.1",
                         "server": ("test", 80), "client": ("test", 1), "root_path": "",
                         "asgi": {"version": "3.0", "spec_version": "2.3"}}, receive, send))
    assert events[0] == "commit" and sum(events[1:]) == len(data)
    assert len(events) < 30


def test_a_renamed_modules_page_names_it_as_the_listing_does(api, store):
    production_1_0(api)
    dmc = next(m for m in store.modules.values() if m.name == "DMC")
    dmc.name = "DMNEW"                                  # renamed in place
    publish_1_1(api)
    listed = {e["id"]: e["name"] for e in api.get("/api/v1/modules?page_size=100").json()["items"]}
    assert listed[str(dmc.id)] == "DMC"
    assert api.get(f"/api/v1/modules/{dmc.id}").json()["name"] == "DMC"


def test_downloads_follow_the_callers_game(api, store):
    production_1_0(api)
    publish_1_1(api)
    ids = {m.name: m.id for m in store.modules.values()}
    dmc, tama = ids["DMC"], ids["TAMA"]
    legacy = api.get(f"/api/v1/modules/{dmc}/download")
    assert legacy.status_code == 200 and read_module_zip(legacy.content).module_json["version"] == "1.0.4"
    assert legacy.headers["content-length"] == str(len(legacy.content))
    newer = api.get(f"/api/v1/modules/{dmc}/download", headers=V11)
    assert read_module_zip(newer.content).module_json["version"] == "1.0.5"
    assert api.get(f"/api/v1/modules/{tama}/download").status_code == 404
    assert api.get(f"/api/v1/modules/{tama}/download", headers=V11).status_code == 200
    # ?version= serves only a version the caller can run.
    assert api.get(f"/api/v1/modules/{dmc}/download?version=1.0.5").status_code == 404
    older = api.get(f"/api/v1/modules/{dmc}/download?version=1.0.4", headers=V11)
    assert read_module_zip(older.content).module_json["version"] == "1.0.4"
    assert api.get(f"/api/v1/modules/{dmc}/download?version=9.9.9", headers=V11).status_code == 404
    # The logo comes from the version the caller is offered.
    assert api.get(f"/api/v1/modules/{dmc}/logo").content == b"logo of DMC 1.0.4"
    assert api.get(f"/api/v1/modules/{dmc}/logo", headers=V11).content == b"logo of DMC 1.0.5"
    assert api.get(f"/api/v1/modules/{tama}/logo").status_code == 404
    assert api.get(f"/api/v1/modules/{tama}/logo",
                   headers={gv.VERSION_HEADER: "1.0.1"}).status_code == 200, "greyed, with its logo"


def test_publishing_refuses_less_than_the_content_needs(api, store):
    production_1_0(api)
    refused = publish(api, module_zip("DMC", "1.0.5", battle_format=2))
    assert refused.status_code == 400 and refused.json()["detail"] == REFUSAL_NO_MINIMUM
    low = publish(api, module_zip("DMC", "1.0.5", battle_format=2, min_game_version="1.0.5"))
    assert low.status_code == 400 and "needs Omnipet 1.1.0" in low.json()["detail"]
    unreadable = publish(api, module_zip("DMC", "1.0.5", min_game_version="someday"))
    assert unreadable.status_code == 400 and "not a game version" in unreadable.json()["detail"]
    # The version 1.0 players download is never replaced by 1.1 content.
    same = publish(api, module_zip("DMC", "1.0.4", battle_format=2, min_game_version="1.1.0"))
    assert same.status_code == 400 and "under a new version number" in same.json()["detail"]
    dmc = next(m for m in store.modules.values() if m.name == "DMC")
    assert (dmc.version, len([r for r in store.rows if r.module_id == dmc.id])) == ("1.0.4", 1)


def test_a_1_1_publish_leaves_the_1_0_columns_where_they_were(api, store):
    production_1_0(api)
    dmc = next(m for m in store.modules.values() if m.name == "DMC")
    before = (dmc.version, dmc.file_name, dmc.file_size, dmc.description, dmc.category_id,
              dmc.updated_at)
    answer = publish(api, module_zip("DMC", "1.0.5", battle_format=2, min_game_version="1.1.0",
                                     description="new text", category="Modern"), V11)
    assert answer.status_code == 200
    body = answer.json()
    assert (body["version"], body["min_game_version"]) == ("1.0.5", "1.1.0")
    assert (body["server_floor"], body["legacy_version"]) == ("1.1.0", "1.0.4")
    assert (dmc.version, dmc.file_name, dmc.file_size, dmc.description, dmc.category_id,
            dmc.updated_at) == before
    # A version 1.0 can run moves them, as publishing always did.
    answer = publish(api, module_zip("DMC", "1.0.4b", battle_format=1, description="fix"))
    assert answer.status_code == 200 and list(answer.json())[-1] == "updated_at"
    assert (dmc.version, dmc.description) == ("1.0.4b", "fix")
    # A new module with no 1.0 version stays out of the 1.0 view.
    publish(api, module_zip("TAMA", "1.0.0", battle_format=2, min_game_version="1.1.0"))
    tama = next(m for m in store.modules.values() if m.name == "TAMA")
    assert tama.file_name is None and tama.status == ModuleStatus.PUBLISHED
    row = next(r for r in store.rows if r.module_id == tama.id)
    assert (row.min_game_version, row.status) == ("1.1.0", ModuleVersionStatus.PUBLISHED)
    assert len(row.sha256) == 64 and row.file_size > 0


def test_check_publish_tells_the_editor_what_1_0_players_keep(api, store):
    production_1_0(api)
    body = {"name": "DMC", "version": "1.0.5"}
    legacy = api.post("/api/v1/modules/check-publish", json=body).json()
    assert list(legacy) == ["can_publish", "is_new", "is_update", "message", "module_id"]
    answer = api.post("/api/v1/modules/check-publish", headers=V11, json=dict(
        body, min_game_version="1.1.0", battle_format=2)).json()
    assert answer["can_publish"] and answer["is_update"]
    assert (answer["min_game_version"], answer["server_floor"], answer["legacy_version"]) == (
        "1.1.0", "1.1.0", "1.0.4")
    plain = api.post("/api/v1/modules/check-publish", headers=V11, json=dict(
        body, battle_format=1)).json()
    assert (plain["min_game_version"], plain["server_floor"], plain["legacy_version"]) == (
        None, None, "1.0.5")
    new = api.post("/api/v1/modules/check-publish", headers=V11, json={
        "name": "TAMA", "version": "1.0.0", "min_game_version": "1.1.0",
        "battle_format": 2}).json()
    assert new["is_new"] and new["legacy_version"] is None


def test_the_versions_endpoint_lists_every_version_newest_first(api, store):
    production_1_0(api)
    publish_1_1(api)
    dmc = next(m for m in store.modules.values() if m.name == "DMC")
    # A backfilled row has no hash yet: it is filled from the stored zip.
    next(r for r in store.rows if r.version == "1.0.4").sha256 = None
    versions = api.get(f"/api/v1/modules/{dmc.id}/versions").json()
    assert [(v["version"], v["min_game_version"], v["status"]) for v in versions] == [
        ("1.0.5", "1.1.0", "published"), ("1.0.4", None, "published")]
    assert all(len(v["sha256"]) == 64 and v["file_size"] > 0 for v in versions)
    assert list(versions[0]) == ["version", "min_game_version", "status", "file_size",
                                 "sha256", "created_at"]
    assert api.get(f"/api/v1/modules/{uuid.uuid4()}/versions").status_code == 404


def test_a_withdrawn_version_falls_back_to_the_one_before(api, store):
    production_1_0(api)
    publish_1_1(api)
    dmc = next(m for m in store.modules.values() if m.name == "DMC")
    withdrawn = api.post(f"/api/v1/admin/modules/{dmc.id}/versions/1.0.5/withdraw")
    assert withdrawn.status_code == 200, withdrawn.text
    shop = {e["name"]: e for e in api.get("/api/v1/shop/modules", headers=V11).json()["modules"]}
    assert shop["DMC"]["version"] == "1.0.4" and shop["DMC"]["latest_version"] == "1.0.4"
    assert api.post(f"/api/v1/admin/modules/{dmc.id}/versions/1.0.5/restore").status_code == 200
    assert {e["name"]: e["version"] for e in api.get(
        "/api/v1/shop/modules", headers=V11).json()["modules"]}["DMC"] == "1.0.5"
    # Withdrawing the 1.0 version moves the 1.0 view back, or takes the
    # module out of it when no 1.0 version is left.
    publish(api, module_zip("DMC", "1.0.4b", battle_format=1))
    assert dmc.version == "1.0.4b"
    api.post(f"/api/v1/admin/modules/{dmc.id}/versions/1.0.4b/withdraw")
    assert (dmc.version, dmc.file_name) == ("1.0.4", f"{dmc.id}_1.0.4.zip")
    api.post(f"/api/v1/admin/modules/{dmc.id}/versions/1.0.4/withdraw")
    assert dmc.file_name is None
    assert "DMC" not in api.get("/api/v1/shop/modules").text
    assert api.post(f"/api/v1/admin/modules/{dmc.id}/versions/7.7.7/withdraw").status_code == 404


def test_the_arena_queues_what_its_own_runtime_can_run(api, store):
    from omninet.arena.runtime import ArenaRuntime
    from omninet.routes.arena import _queue_published_modules

    production_1_0(api)
    queued = ArenaRuntime().module_updates_dir
    assert sorted(p.name for p in queued.glob("*.zip")) == ["DMC.zip", "DMX.zip", "PENC.zip"]
    for path in queued.glob("*.zip"):
        path.unlink()

    publish_1_1(api)  # a 1.0 runtime: neither 1.1 version is queued
    assert list(queued.glob("*.zip")) == []
    assert asyncio.run(_queue_published_modules(store)) == ["DMC", "DMX", "PENC"]
    assert read_module_zip((queued / "DMC.zip").read_bytes()).module_json["version"] == "1.0.4"

    store.arena_version = ClientVersion((1, 1, 0))  # a 1.1 runtime is queued or live
    for path in queued.glob("*.zip"):
        path.unlink()
    assert sorted(asyncio.run(_queue_published_modules(store))) == ["DMC", "DMX", "PENC", "TAMA"]
    assert read_module_zip((queued / "DMC.zip").read_bytes()).module_json["version"] == "1.0.5"
    publish(api, module_zip("DMX", "1.0.3", battle_format=2, min_game_version="1.1.0"))
    assert read_module_zip((queued / "DMX.zip").read_bytes()).module_json["version"] == "1.0.3"


def _battle(store, owner, log):
    other = uuid.uuid4()
    battle = SimpleNamespace(
        id=uuid.uuid4(), team1_id=uuid.uuid4(), team2_id=uuid.uuid4(),
        result=BattleResult.TEAM1_WIN, winner_id=None, team1_score_change=25,
        team2_score_change=-12, duration_seconds=9, fought_at=datetime(2026, 12, 22, tzinfo=UTC),
        battle_log=log, team1=SimpleNamespace(owner_id=owner.id),
        team2=SimpleNamespace(owner_id=other))
    store.battles[battle.id] = battle
    return battle


def test_a_1_0_viewer_replays_against_a_module_it_cannot_have(api, store, owner, monkeypatch):
    production_1_0(api)
    publish_1_1(api)
    log = _log(["DMC", "DMX"], ["TAMA", "DMX", "DMC"])
    battle = _battle(store, owner, log)

    legacy = api.get(f"/api/v1/battles/{battle.id}").json()["battle_log"]
    assert [p["module"] for p in legacy["defender"]["pets"]] == ["DMC", "DMX", "DMC"]
    assert legacy["defender"]["pets"][0]["name"] == "d0"
    versioned = api.get(f"/api/v1/battles/{battle.id}", headers=V11).json()["battle_log"]
    assert versioned == log
    untouched = _battle(store, owner, _log(["DMC"], ["DMX", "PENC"]))
    assert api.get(f"/api/v1/battles/{untouched.id}").json()["battle_log"] == untouched.battle_log

    # The battle a 1.0 client has just fought, from find.
    async def find_battle(self, user, team_id):
        return True, "Battle completed", battle, 3
    monkeypatch.setattr(BattleService, "find_battle", find_battle)
    found = api.post(f"/api/v1/battles/find/{battle.team1_id}").json()
    assert [p["module"] for p in found["battle"]["battle_log"]["defender"]["pets"]] == [
        "DMC", "DMX", "DMC"]
    found = api.post(f"/api/v1/battles/find/{battle.team1_id}", headers=V11).json()
    assert found["battle"]["battle_log"] == log


def test_the_shop_download_reads_the_storage_folder_and_follows_the_game(api, store, owner,
                                                                         monkeypatch):
    """GET /shop/download/module/{id} read settings.MODULES_STORAGE_PATH,
    which config.py never defined (an AttributeError on every call)."""
    production_1_0(api)
    publish_1_1(api)

    async def user_by_key(self, key):
        return owner

    async def owns(self, user_id, item_id, purchase_type):
        return True
    monkeypatch.setattr(ShopService, "get_user_by_device_key", user_by_key)
    monkeypatch.setattr(ShopService, "user_owns_item", owns)
    ids = {m.name: m.id for m in store.modules.values()}
    import base64
    legacy = api.get(f"/api/v1/shop/download/module/{ids['DMC']}", headers={"X-Device-Key": "k"})
    assert legacy.status_code == 200 and legacy.json()["version"] == "1.0.4"
    zipped = base64.b64decode(legacy.json()["file_data"])
    assert read_module_zip(zipped).module_json["version"] == "1.0.4"
    newer = api.get(f"/api/v1/shop/download/module/{ids['DMC']}",
                    headers={"X-Device-Key": "k", **V11})
    assert newer.json()["version"] == "1.0.5"
    assert api.get(f"/api/v1/shop/download/module/{ids['TAMA']}",
                   headers={"X-Device-Key": "k"}).status_code == 404


def test_module_details_add_the_version_fields_only_for_versioned_callers(api, store):
    production_1_0(api)
    publish_1_1(api)
    dmc = next(m for m in store.modules.values() if m.name == "DMC")
    legacy = api.get(f"/api/v1/modules/{dmc.id}").json()
    assert legacy["version"] == "1.0.4" and not VERSION_FIELDS & set(legacy)
    versioned = api.get(f"/api/v1/modules/{dmc.id}", headers=V11).json()
    assert versioned["version"] == "1.0.5" and versioned["compatible"]
    mine = {m["name"]: m for m in api.get("/api/v1/modules/mine", headers=V11).json()}
    assert mine["TAMA"]["version"] == "1.0.0" and mine["DMC"]["latest_version"] == "1.0.5"
    assert all(not VERSION_FIELDS & set(m) for m in api.get("/api/v1/modules/mine").json())


# ===========================================================================
# 3. Postgres (ARENA_TEST_DATABASE_URL)
# ===========================================================================

_DB_URL = os.environ.get("ARENA_TEST_DATABASE_URL", "")
needs_postgres = pytest.mark.skipif(
    "test" not in _DB_URL.rsplit("/", 1)[-1],
    reason="set ARENA_TEST_DATABASE_URL to a disposable *test* database")


def _run(coroutine):
    """One event loop per test; the engine's pooled connections belong to it."""
    async def run():
        from omninet.database import engine as db_engine
        await db_engine.dispose(close=False)
        try:
            await coroutine
        finally:
            await db_engine.dispose()
    asyncio.run(run())


async def _reset_database():
    from sqlalchemy import text

    from omninet.database import Base
    from omninet.database import engine as db_engine
    async with db_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(
            "TRUNCATE module_versions, module_contributors, game_modules, module_categories, "
            "user_purchases, game_battles, game_pets, game_teams, user_devices, activity_logs, "
            "reward_claims, users CASCADE"))


async def _admin_account() -> tuple[uuid.UUID, str]:
    from omninet.database import async_session_maker
    from omninet.services.device import DeviceService
    from omninet.services.user import UserService
    async with async_session_maker() as db:
        user = await UserService(db).create_user(
            nickname="publisher", email="publisher@test.local", password="pw", is_verified=True)
        key = (await DeviceService(db).create_device(user.id)).secret_key
        await db.commit()
        return user.id, key


@needs_postgres
def test_the_migration_runs_up_and_down_and_backfills(tmp_path):
    _run(_migration())


async def _migration():
    import importlib.util

    from sqlalchemy import text

    from omninet.database import engine as db_engine
    from omninet.models.module import GameModule as Module

    path = os.path.join(os.path.dirname(__file__), "..", "alembic", "versions",
                        "20261222_000000_module_versions.py")
    spec = importlib.util.spec_from_file_location("migration_module_versions", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    await _reset_database()
    user_id, _key = await _admin_account()
    async with db_engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS module_versions"))
        for name, file_name in (("DMC", "a_1.0.4.zip"), ("DRAFTY", None)):
            await conn.execute(Module.__table__.insert().values(
                id=uuid.uuid4(), owner_id=user_id, name=name, version="1.0.4",
                description=f"{name} text", status=ModuleStatus.PUBLISHED, file_name=file_name,
                file_size=10, download_count=0, price=0, sell_count=0, is_official=True))

    async def run(statements):
        async with db_engine.begin() as conn:
            for statement in statements:
                await conn.exec_driver_sql(statement)

    async def rows():
        async with db_engine.begin() as conn:
            return (await conn.execute(text(
                "SELECT m.name, v.version, v.name, v.description, v.file_name, v.file_size, "
                "v.min_game_version, v.status FROM module_versions v "
                "JOIN game_modules m ON m.id = v.module_id"))).all()

    await run(migration.UPGRADE_SQL)
    assert [tuple(r) for r in await rows()] == [
        ("DMC", "1.0.4", "DMC", "DMC text", "a_1.0.4.zip", 10, None, "published")]
    await run(migration.UPGRADE_SQL)  # again: nothing twice
    assert len(await rows()) == 1
    await run(migration.DOWNGRADE_SQL)
    async with db_engine.begin() as conn:
        assert (await conn.execute(text(
            "SELECT to_regclass('module_versions')"))).scalar() is None
        modules = (await conn.execute(text("SELECT count(*) FROM game_modules"))).scalar()
    assert modules == 2, "the downgrade leaves game_modules alone"
    await run(migration.UPGRADE_SQL)
    assert len(await rows()) == 1


@needs_postgres
def test_a_publish_flow_on_postgres(tmp_path, monkeypatch):
    from omninet.config import settings
    monkeypatch.setattr(settings, "modules_storage_path", str(tmp_path / "modules"))
    monkeypatch.setattr(settings, "arena_storage_path", str(tmp_path / "arena"))
    monkeypatch.setattr(module_service_module, "arena_client_version", lambda: LEGACY_CLIENT)
    _run(_publish_flow(monkeypatch))


async def _publish_flow(monkeypatch):
    import httpx

    from omninet.main import app
    from omninet.routes import deps

    await _reset_database()
    user_id, key = await _admin_account()
    real_admin = deps.get_admin_user

    async def admin(current_user=deps.Depends(deps.get_current_user)):
        return current_user
    app.dependency_overrides[real_admin] = admin
    auth = {"X-Device-Key": key}
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as api:
            async def up(data, headers=None):
                return await api.post("/api/v1/modules/publish", headers={**auth, **(headers or {})},
                                      files={"file": ("m.zip", data, "application/zip")})

            for name, version in (("DMC", "1.0.4"), ("DMX", "1.0.2")):
                assert (await up(module_zip(name, version, battle_format=1))).status_code == 200
            legacy_before = (await api.get("/api/v1/shop/modules")).content
            public_before = (await api.get("/api/v1/modules")).content

            refused = await up(module_zip("DMC", "1.0.5", battle_format=2))
            assert refused.status_code == 400 and refused.json()["detail"] == REFUSAL_NO_MINIMUM
            for name, version in (("DMC", "1.0.5"), ("TAMA", "1.0.0")):
                answer = await up(module_zip(name, version, battle_format=2,
                                             min_game_version="1.1.0"), V11)
                assert answer.status_code == 200, answer.text

            # Byte for byte: no column a 1.0 listing shows moved (updated_at
            # included), and TAMA is not there.
            assert (await api.get("/api/v1/shop/modules")).content == legacy_before
            assert (await api.get("/api/v1/modules")).content == public_before
            shop = {e["name"]: e for e in (await api.get(
                "/api/v1/shop/modules", headers=V11)).json()["modules"]}
            assert shop["DMC"]["version"] == "1.0.5" and shop["TAMA"]["compatible"]
            tama_id = shop["TAMA"]["id"]
            assert (await api.get(f"/api/v1/modules/{tama_id}/download")).status_code == 404
            assert (await api.get(f"/api/v1/modules/{tama_id}/download",
                                  headers=V11)).status_code == 200
            dmc_id = shop["DMC"]["id"]
            versions = (await api.get(f"/api/v1/modules/{dmc_id}/versions")).json()
            assert [v["version"] for v in versions] == ["1.0.5", "1.0.4"]

            withdrawn = await api.post(
                f"/api/v1/admin/modules/{dmc_id}/versions/1.0.5/withdraw", headers=auth)
            assert withdrawn.status_code == 200, withdrawn.text
            shop = {e["name"]: e["version"] for e in (await api.get(
                "/api/v1/shop/modules", headers=V11)).json()["modules"]}
            assert shop["DMC"] == "1.0.4"
            assert (await api.get("/api/v1/shop/modules")).content == legacy_before
    finally:
        app.dependency_overrides.pop(real_admin, None)
