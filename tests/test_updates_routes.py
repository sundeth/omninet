"""The game update files (omninet/routes/updates.py): served as written, and
nothing outside their folder."""
import hashlib
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omninet.config import settings
from omninet.main import app as omninet_app
from omninet.routes import updates_router

BLOB = b"new file\n"
SHA = hashlib.sha256(BLOB).hexdigest()
UPDATE = {"version": "1.1.0 Beta 10", "platform": "gamepi"}


@pytest.fixture(scope="module")
def client():
    root = settings.updates_path
    for name, data in {
        "stable/gamepi.json": json.dumps(UPDATE).encode(),
        "files/1.1.0-beta-1/gamepi.json": b'{"files": {}}',
        "apk/1.1.1.apk": b"PK",
        f"blobs/{SHA[:2]}/{SHA}": BLOB,
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(data)
    (root.parent / "secret.json").write_text("{}")
    # the router alone: the whole app's start connects to the database
    app = FastAPI()
    app.include_router(updates_router, prefix="/api/v1")
    with TestClient(app) as test_client:
        yield test_client


def test_served_as_written(client):
    assert client.get("/api/v1/updates/files/1.1.0-beta-1/gamepi.json").json() == {"files": {}}
    assert client.get("/api/v1/updates/apk/Omnipet-1.1.1.apk").content == b"PK"
    blob = client.get(f"/api/v1/updates/blobs/{SHA}")
    assert blob.content == BLOB
    assert "immutable" in blob.headers["cache-control"]


@pytest.mark.parametrize(("version", "platform", "told"), [
    ("1.0.1", "gamepi", True), ("1.1.0 Beta 1", "gamepi", True), ("1.1.0 Beta 9", "gamepi", True),
    ("1.1.0 Beta 10", "gamepi", False), ("1.1.0", "gamepi", False), ("1.2.0", "gamepi", False),
    ("1.1.0 Beta 1", "windows", False), ("1.1.0 Beta 1", None, False), (None, "gamepi", False),
    ("soon", "gamepi", False), ("1.0.1", "../stable/gamepi", False), ("1.0.1", "..\\secret", False)])
def test_the_client_says_its_version(client, version, platform, told):
    headers = {"X-Omnipet-Version": version, "X-Omnipet-Platform": platform}
    answer = client.get("/api/v1/updates/check", headers={k: v for k, v in headers.items() if v})
    assert (answer.status_code, answer.json()) == (200, {"update": UPDATE if told else None})
    assert answer.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", [
    "stable/gamepi.json", f"blobs/{'0' * 64}", "blobs/xyz",
    "files/9.9.9/gamepi.json", "../secret.json", "%2e%2e/secret.json", "..%2fsecret.json",
    "stable/..%2f..%2fsecret.json", "files/..%2f../secret.json", "files/1..1/gamepi.json",
    "stable/GAMEPI.json", "blobs/..%5c..%5csecret.json"])
def test_not_found(client, path):
    answer = client.get(f"/api/v1/updates/{path}")
    assert answer.status_code == 404
    assert "immutable" not in answer.headers.get("cache-control", "")


def test_in_the_app():
    assert "/api/v1/updates/check" in omninet_app.openapi()["paths"]
    assert all(set(route.methods) <= {"GET", "HEAD"} for route in updates_router.routes)
