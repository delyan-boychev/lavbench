"""Shared spectree SpecTree instance for route decorators + OpenAPI generation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from spectree import SpecTree
from spectree.models import InType, SecureType, SecurityScheme, SecuritySchemeData
from spectree.plugins.flask_plugin import FlaskPlugin

from schemas.responses.common import ErrorResponse
from utils.version import __version__


def _validation_before_handler(
    req: Any, resp: Any, req_validation_error: Any, instance: Any
) -> None:
    """Reformat validation errors to project convention."""
    if req_validation_error is not None and resp is not None:
        from schemas import _format_validation_error_for_response

        _format_validation_error_for_response(resp, req_validation_error)


class _FlaskPlugin(FlaskPlugin):
    """Keep Content-Length true to the body spectree re-serialises."""

    def validate_response(self, *args: Any, **kwargs: Any) -> Any:
        response, error = super().validate_response(*args, **kwargs)
        # Spectree copies the handler's headers, including its old Content-Length
        if not response.is_streamed:
            response.content_length = len(response.get_data())
        return response, error


class _AllowListSpecTree(SpecTree):
    """Serialise every response through its model, so undeclared keys never leave the server."""

    def validate(self, *args: Any, **kwargs: Any) -> Callable[..., Any]:
        kwargs.setdefault("force_resp_serialize", True)
        return super().validate(*args, **kwargs)


api = _AllowListSpecTree(
    "flask",
    backend=_FlaskPlugin,
    before=_validation_before_handler,
    title="LavBench API",
    version=__version__,
    description="Machine Learning Competition Platform — REST + SSE Endpoints",
    openapi_version="3.0.3",
    # Most route handlers declare HTTP_422=ErrorResponse explicitly, but every
    # route without such a declaration would otherwise get spectree's default
    # ValidationError schema (a pydantic ctx/loc/msg/type array) that the API
    # never returns — the before-handler reformats all errors to {code, error}
    validation_error_model=ErrorResponse,
    security_schemes=[
        SecurityScheme(
            name="cookieAuth",
            data=SecuritySchemeData(
                type=SecureType.API_KEY,
                name="auth_token",
                **{"in": InType.COOKIE},
                description="Session cookie required for most endpoints.",
            ),
        ),
    ],
)
