"""module versions: each module's published versions and the game each needs

Revision ID: 20261222modver
Revises: 20261021contrib
Create Date: 2026-12-22 00:00:00.000000

Changes:
- module_versions: one row per uploaded version of a module (its zip, size,
  SHA-256, module.json name and description, and min_game_version, NULL for
  no minimum), unique by (module_id, version), status 'published' or
  'withdrawn'.
- Backfill: one row per game_modules row that has a file, at its current
  version, with min_game_version NULL: every module already published needs
  no particular game.

game_modules is untouched: it stays the 1.0 view (what Omnipet 1.0 clients,
which send no game version, are listed and served).  Additive only: a server
still running the previous code keeps working against the upgraded database,
and running this again adds nothing twice.
"""
from collections.abc import Sequence

from alembic import op

revision: str = "20261222modver"
down_revision: str | None = "20261021contrib"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


UPGRADE_SQL = (
    """
    CREATE TABLE IF NOT EXISTS module_versions (
        id               UUID         PRIMARY KEY DEFAULT gen_random_uuid(),
        module_id        UUID         NOT NULL REFERENCES game_modules(id) ON DELETE CASCADE,
        version          VARCHAR(50)  NOT NULL,
        name             VARCHAR(200) NOT NULL,
        description      TEXT,
        file_name        VARCHAR(255) NOT NULL,
        file_size        INTEGER      NOT NULL DEFAULT 0,
        sha256           VARCHAR(64),
        min_game_version VARCHAR(50),
        status           VARCHAR(20)  NOT NULL DEFAULT 'published',
        created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
        CONSTRAINT uq_module_versions_module_version UNIQUE (module_id, version)
    )
    """,
    """
    INSERT INTO module_versions
        (id, module_id, version, name, description, file_name, file_size,
         sha256, min_game_version, status, created_at)
    SELECT gen_random_uuid(), m.id, m.version, m.name, m.description, m.file_name,
           COALESCE(m.file_size, 0), NULL, NULL, 'published', COALESCE(m.updated_at, now())
    FROM game_modules m
    WHERE m.file_name IS NOT NULL
    ON CONFLICT (module_id, version) DO NOTHING
    """,
)

DOWNGRADE_SQL = (
    "DROP TABLE IF EXISTS module_versions",
)


def upgrade() -> None:
    for statement in UPGRADE_SQL:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE_SQL:
        op.execute(statement)
