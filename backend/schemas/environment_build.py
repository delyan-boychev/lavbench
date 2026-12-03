"""Pydantic schemas for custom environments: a base image plus libraries."""

from __future__ import annotations

import re
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.environment import IMAGE_ID_PATTERN
from schemas.exceptions import SchemaError

PACKAGE_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")
PACKAGE_VERSION = re.compile(r"^[0-9][0-9A-Za-z.]{0,62}$")
APT_NAME = re.compile(r"^[a-z0-9][a-z0-9+.-]{1,62}$")
MAX_PACKAGES = 50
MAX_APT_PACKAGES = 30


def normalize(name: str) -> str:
    """The PEP 503 form of a package name."""
    return re.sub(r"[-_.]+", "-", name).lower()


class EnvironmentPackage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    version: str | None = Field(default=None, max_length=63)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if not PACKAGE_NAME.fullmatch(value.strip()):
            raise SchemaError("ERR_INVALID_PACKAGES", f"'{value}' is not a valid package name.")
        return normalize(value.strip())

    @field_validator("version")
    @classmethod
    def valid_version(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        if not PACKAGE_VERSION.fullmatch(value.strip()):
            raise SchemaError("ERR_INVALID_PACKAGES", f"'{value}' is not an exact version.")
        return value.strip()


class EnvironmentBuildSchema(BaseModel):
    """A base from nanoColab's catalog and the libraries to add on top of it."""

    model_config = ConfigDict(extra="forbid")

    base_image_id: str = Field(max_length=63)
    packages: list[EnvironmentPackage] = Field(default_factory=list, max_length=MAX_PACKAGES)
    apt_packages: list[str] = Field(default_factory=list, max_length=MAX_APT_PACKAGES)

    @field_validator("base_image_id")
    @classmethod
    def valid_base(cls, value: str) -> str:
        if not IMAGE_ID_PATTERN.fullmatch(value):
            raise SchemaError("ERR_INVALID_WORKSPACE_IMAGE", "Choose an environment from the list.")
        return value

    @field_validator("apt_packages")
    @classmethod
    def valid_apt(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        for value in cleaned:
            if not APT_NAME.fullmatch(value):
                raise SchemaError(
                    "ERR_INVALID_PACKAGES", f"'{value}' is not a valid system package."
                )
        return sorted(set(cleaned))

    @model_validator(mode="after")
    def unique_packages(self) -> Self:
        names = [item.name for item in self.packages]
        if len(set(names)) != len(names):
            raise SchemaError("ERR_INVALID_PACKAGES", "Each library can be listed only once.")
        self.packages = sorted(self.packages, key=lambda item: item.name)
        return self
