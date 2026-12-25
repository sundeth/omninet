"""
Module-related Pydantic schemas.
"""
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from omninet.models.module import ModuleStatus


class CategoryResponse(BaseModel):
    """Schema for category response."""

    id: UUID
    name: str
    description: str | None = None
    display_order: int

    model_config = {"from_attributes": True}


class ModuleCreate(BaseModel):
    """Schema for creating a module."""

    name: str = Field(..., min_length=1, max_length=200)
    version: str = Field(..., min_length=1, max_length=50)
    description: str | None = None
    category_id: UUID | None = None


class ModuleUpdate(BaseModel):
    """Schema for updating a module."""

    description: str | None = None
    category_id: UUID | None = None


class ModulePublishRequest(BaseModel):
    """Request to check if module can be published."""

    name: str
    version: str
    # Module Editor 1.1: what the module asks for and its battle.json format,
    # so the answer can say which version 1.0 players keep.
    min_game_version: str | None = None
    battle_format: int | None = None


class ModulePublishResponse(BaseModel):
    """Response for publish check."""

    can_publish: bool
    is_new: bool
    is_update: bool
    message: str
    module_id: UUID | None = None


class ModulePublishVersionedResponse(ModulePublishResponse):
    """check-publish for a client that sent its game version."""

    # The minimum the module asks for (from the request: no zip is sent yet)
    min_game_version: str | None = None
    # The lowest game the content needs, by the server's rules
    server_floor: str | None = None
    # The version Omnipet 1.0 players keep after this publish (None: none)
    legacy_version: str | None = None


class ModuleResponse(BaseModel):
    """Schema for module response."""

    id: UUID
    name: str
    version: str
    description: str | None = None
    category: CategoryResponse | None = None
    status: ModuleStatus
    owner_nickname: str
    file_size: int
    download_count: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ModuleListResponse(BaseModel):
    """Schema for listing modules (simplified)."""

    id: UUID
    name: str
    version: str
    description: str | None = None
    category_name: str | None = None
    status: ModuleStatus
    owner_nickname: str
    download_count: int
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# For clients that send their game version (X-Omnipet-Version): the fields
# below are added; a 1.0 client's answers never carry them.
# ---------------------------------------------------------------------------

class ModuleVersionedResponse(ModuleResponse):
    """A module as a client that sent its game version sees it: ``version``
    is the version chosen for that client."""

    min_game_version: str | None = None
    compatible: bool = True
    latest_version: str | None = None
    latest_min_game_version: str | None = None


class ModuleListVersionedResponse(ModuleListResponse):
    """A listing entry for a client that sent its game version."""

    min_game_version: str | None = None
    compatible: bool = True
    latest_version: str | None = None
    latest_min_game_version: str | None = None


class ModulePublishedResponse(ModuleResponse):
    """The publish answer for a client that sent its game version."""

    min_game_version: str | None = None
    server_floor: str | None = None
    legacy_version: str | None = None


class ModuleVersionResponse(BaseModel):
    """One entry of GET /modules/{id}/versions."""

    version: str
    min_game_version: str | None = None
    status: str
    file_size: int
    sha256: str | None = None
    created_at: datetime


class ContributorRequest(BaseModel):
    """Request to add/remove contributors."""

    nicknames: list[str] = Field(..., max_length=50)


class ContributorResponse(BaseModel):
    """Response for contributor info."""

    user_id: UUID
    nickname: str
    can_publish: bool
    added_at: datetime

    model_config = {"from_attributes": True}


class ModuleContributorsResponse(BaseModel):
    """Response listing all contributors for a module."""

    module_id: UUID
    module_name: str
    owner_nickname: str
    contributors: list[ContributorResponse]
