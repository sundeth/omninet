"""
Game versions: which Omnipet a client runs, and which module versions it can run.

Omnipet 1.1 and Module Editor 1.1 send ``X-Omnipet-Version`` on every request
(Omninet also takes the ``game_version`` query parameter; the header wins when
both are given).  Omnipet 1.0.0 and 1.0.1 send nothing: a request without a
readable version is a 1.0 client, treated as LEGACY_CLIENT_VERSION, and gets
exactly what 1.0 clients always got (the ``game_modules`` columns).

A module names the oldest game it runs on in its module.json
(``"min_game_version": "1.1.0"``); missing, null or "" means no minimum.

Parsing follows the game's ``src/utils/game_version.py``: one to three
dot-separated whole numbers, missing parts are 0 ("1.1" == "1.1.0"), anything
after the first space is ignored ("1.1.0 Beta 1" is 1.1.0), anything else is
unreadable (None).
"""
import json
import re
from dataclasses import dataclass

VERSION_HEADER = "X-Omnipet-Version"
VERSION_QUERY = "game_version"

#: What a client that names no version (Omnipet 1.0.0 / 1.0.1) counts as.
LEGACY_CLIENT_VERSION = "1.0.1"

_NUMBERS = re.compile(r"[0-9]+(?:\.[0-9]+){0,2}")

Version = tuple[int, int, int]


def parse(text) -> Version | None:
    """``(major, minor, patch)``, or None when *text* is not a game version."""
    if text is None or isinstance(text, bool):
        return None
    head = str(text).strip().split(" ", 1)[0]
    if not _NUMBERS.fullmatch(head):
        return None
    parts = [int(p) for p in head.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return parts[0], parts[1], parts[2]


LEGACY: Version = parse(LEGACY_CLIENT_VERSION)  # type: ignore[assignment]


def format_version(version: Version) -> str:
    """``(1, 1, 0)`` -> ``"1.1.0"``."""
    return ".".join(str(p) for p in version)


def normalize_minimum(value) -> str | None:
    """A module.json ``min_game_version`` as stored: None for no minimum."""
    text = str(value or "").strip()
    return text or None


def can_run(game: Version, minimum: str | None) -> bool:
    """Can a game at *game* run a module that needs *minimum*?

    No minimum: yes.  An unreadable minimum: no game can be sure to, so no
    (publishing refuses one; this only guards stored data).
    """
    if normalize_minimum(minimum) is None:
        return True
    needed = parse(minimum)
    return needed is not None and game >= needed


def legacy_can_run(minimum: str | None) -> bool:
    """Can a 1.0 client run a module that needs *minimum*?"""
    return can_run(LEGACY, minimum)


@dataclass(frozen=True)
class ClientVersion:
    """The game version a request came from.

    ``version`` is None for a 1.0 client (no version, or one that cannot be
    read).  ``raw`` is what was sent, kept for logs and future limits.
    """

    version: Version | None = None
    raw: str | None = None

    @classmethod
    def from_request_values(cls, header: str | None, query: str | None) -> "ClientVersion":
        """The header wins over the query parameter when both are given."""
        raw = header if header is not None and header.strip() else query
        if raw is None or not raw.strip():
            return cls()
        return cls(version=parse(raw), raw=raw.strip()[:100])

    @property
    def versioned(self) -> bool:
        """True for a client that named a readable version (1.1 and later)."""
        return self.version is not None

    @property
    def effective(self) -> Version:
        """The version module choices are made for."""
        return self.version or LEGACY

    @property
    def legacy_view(self) -> bool:
        """True when this client gets the 1.0 view (the game_modules columns)."""
        return self.effective <= LEGACY

    def can_run(self, minimum: str | None) -> bool:
        return can_run(self.effective, minimum)


LEGACY_CLIENT = ClientVersion()


# ---------------------------------------------------------------------------
# The server's floor: the lowest game a module's content needs
# ---------------------------------------------------------------------------

#: battle.json format 2 (journeys) needs Omnipet 1.1.0.  The game and the
#: Module Editor check more rules (name_format, non_combat, permanent items);
#: the server checks only this one.  Add a row here with each release.
JOURNEYS_FORMAT = 2
JOURNEYS_GAME_VERSION = "1.1.0"


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def battle_format(battle_json: dict | None) -> int | None:
    """battle.json's ``format`` as a number, or None without a readable one."""
    if not isinstance(battle_json, dict):
        return None
    return _int(battle_json.get("format"))


def content_floor(battle_fmt: int | None) -> tuple[str | None, str | None]:
    """(lowest game version, the reason) for a module's content, by the
    server's rules; (None, None) when it needs no particular game."""
    if battle_fmt is not None and battle_fmt >= JOURNEYS_FORMAT:
        return JOURNEYS_GAME_VERSION, f"journeys (battle.json format {battle_fmt})"
    return None, None


def floor_refusal(declared: str | None, floor: str | None, reason: str | None) -> str | None:
    """The publish refusal when *declared* is below the content's *floor*."""
    if floor is None:
        return None
    declared = normalize_minimum(declared)
    if declared is None:
        return (f"This module uses {reason} but asks for no game version: "
                "set Requires Omnipet in Module Editor 1.1")
    declared_version = parse(declared)
    if declared_version is None:
        return None  # unreadable: refused on its own (minimum_refusal)
    if declared_version < parse(floor):
        return (f"This module uses {reason}, which needs Omnipet {floor}, but asks for "
                f"{declared}: set Requires Omnipet in Module Editor 1.1")
    return None


def minimum_refusal(declared: str | None) -> str | None:
    """The publish refusal for a ``min_game_version`` that cannot be read."""
    declared = normalize_minimum(declared)
    if declared is not None and parse(declared) is None:
        return (f"min_game_version {declared!r} is not a game version: "
                "write it as numbers, such as 1.1.0")
    return None


def read_json_member(data: bytes) -> dict | None:
    """A zip member's JSON (BOM or not), or None when it cannot be read."""
    try:
        value = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None
