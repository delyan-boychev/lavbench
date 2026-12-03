"""Auth endpoint response models."""

from __future__ import annotations

from pydantic import BaseModel, Field

from schemas.responses._base import RESPONSE_CONFIG
from schemas.responses.admin import UserResponse


class LoginResponse(BaseModel):
    message: str
    user: UserResponse
    session_expires_at: str = Field(..., description="RFC 3339 UTC end of this session")

    model_config = RESPONSE_CONFIG


class CurrentUserResponse(BaseModel):
    user: UserResponse
    session_expires_at: str = Field(..., description="RFC 3339 UTC end of this session")

    model_config = RESPONSE_CONFIG


class CsrfTokenResponse(BaseModel):
    csrf_token: str

    model_config = RESPONSE_CONFIG


class LogoutResponse(BaseModel):
    message: str

    model_config = RESPONSE_CONFIG
