"""The route class of the image intake: the token is checked before the body is read.

FastAPI reads and parses the whole body before it solves a route's dependencies, so
without this a caller with no valid token could make the server read a body, and
a refused body would have no caller to record it under.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute
from fastapi.security import SecurityScopes

from audittrace.auth import oauth2_scheme, require_user, validate_jwt
from audittrace.image_body_refusal import publish_caller


class AuthFirstRoute(APIRoute):
    """Resolve the caller from the headers, publish them, then let the framework read."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        framework = super().get_route_handler()

        async def handler(request: Request) -> Response:
            token = await oauth2_scheme(request)
            await validate_jwt(SecurityScopes(scopes=[]), token)
            publish_caller(request, await require_user(request, token))
            return await framework(request)

        return handler
