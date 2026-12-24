"""
Game updates: the files Omnipet 1.1 and later update themselves from.

Read-only and public. The owner's publish script writes the tree under
``settings.updates_storage_path``; nothing here writes or needs the database:

    stable/{platform}.json           the newest version published for a build
    files/{version}/{platform}.json  that version's file list
    blobs/{aa}/{sha256}              one file's bytes, named by their hash
    apk/{version}.apk                the Android build, installed by hand

The game sends its version and build (``X-Omnipet-Version``,
``X-Omnipet-Platform``) and is told of an update only when there is a newer
one.  Omnipet 1.0 never asks for any of this.
"""
import json
import re
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Response, status
from fastapi.responses import FileResponse

from omninet import game_version
from omninet.config import settings
from omninet.routes.deps import GameClient

router = APIRouter(prefix="/updates", tags=["updates"])

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_VERSION = re.compile(r"[0-9][0-9a-z]*(?:[.-][0-9a-z]+)*")
_SHA256 = re.compile(r"[0-9a-f]{64}")

# A manifest changes when an update is published: asked for again each time.
_FRESH = {"Cache-Control": "no-cache"}
# A blob's name is its content: kept by Cloudflare and never asked for twice.
_FOREVER = {"Cache-Control": "public, max-age=31536000, immutable"}


def _answer(path: Path, media_type: str, headers: dict[str, str]) -> FileResponse:
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such update file",
                            headers={"Cache-Control": "no-store"})
    return FileResponse(path, media_type=media_type, headers=headers)


def _check(pattern: re.Pattern[str], *values: str) -> None:
    """Every part of a path is matched whole: no name can leave the folder."""
    if not all(pattern.fullmatch(value) for value in values):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such update file")


def order(version: str | None) -> tuple | None:
    """Versions in the order they were made: "1.1.0 Beta 2" before "1.1.0 Beta
    10" before "1.1.0" (as the game's services/update_service.py)."""
    numbers = game_version.parse(version)
    if numbers is None:
        return None
    words = re.findall(r"[0-9]+|[a-z]+", " ".join(str(version).split()[1:]).lower())
    return numbers, not words, [(1, int(w), "") if w.isdigit() else (0, 0, w) for w in words]


@router.get("/check")
async def check(
    response: Response,
    client: GameClient,
    x_omnipet_platform: Annotated[str | None, Header()] = None,
) -> dict:
    """``{"update": ...}``: the newest version published for the caller's
    build when it is newer than the caller's, else null."""
    response.headers["Cache-Control"] = "no-store"
    platform = x_omnipet_platform or ""
    have = order(client.raw)
    path = settings.updates_path / "stable" / f"{platform}.json"
    if have is None or not _NAME.fullmatch(platform) or not path.is_file():
        return {"update": None}
    newest = json.loads(path.read_text(encoding="utf-8"))
    return {"update": newest if order(newest["version"]) > have else None}


@router.get("/blobs/{sha256}")
async def get_blob(sha256: str) -> FileResponse:
    """One file of a build, by the sha256 of its content."""
    _check(_SHA256, sha256)
    return _answer(settings.updates_path / "blobs" / sha256[:2] / sha256,
                   "application/octet-stream", _FOREVER)


@router.get("/apk/Omnipet-{version}.apk")
async def get_apk(version: str) -> FileResponse:
    """The Android build: the game opens this link in the browser."""
    _check(_VERSION, version)
    return _answer(settings.updates_path / "apk" / f"{version}.apk",
                   "application/vnd.android.package-archive", _FOREVER)


@router.get("/files/{version}/{platform}.json")
async def get_file_list(version: str, platform: str) -> FileResponse:
    """Every file of one version's build, with its size and sha256."""
    _check(_VERSION, version)
    _check(_NAME, platform)
    return _answer(settings.updates_path / "files" / version / f"{platform}.json",
                   "application/json", _FRESH)
