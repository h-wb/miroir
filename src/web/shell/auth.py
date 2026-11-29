"""The shell's credentials, signed access claims and route permissions."""

import base64
import hashlib
import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass
from time import time
from typing import Literal, Protocol
from urllib.parse import unquote, urlsplit

from fastapi import Request
from fastapi.params import Depends

SESSION_COOKIE = "miroir_session"
ACCESS_COOKIE = "miroir_access"
ACCESS_TTL = 600
VIEW_TTL = 12 * 3600
SESSION_TTL = 30 * 24 * 3600
PUBLIC_PATHS = frozenset(
    {"/login", "/logout", "/healthz", "/api/auth/token", "/auth/refresh"}
)


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith("/static/")


@dataclass(frozen=True)
class Principal:
    id: str
    permissions: tuple[str, ...]

    def allows(self, permission: str) -> bool:
        return permission in self.permissions or (
            permission == "timeline:read" and "admin" in self.permissions
        )


class CredentialStore(Protocol):
    def check_credential(
        self, secret: str, kinds: tuple[str, ...]
    ) -> tuple[str, tuple[str, ...]] | None: ...

    def active_credential(self, credential_id: str) -> tuple[str, ...] | None: ...

    def create_session(
        self, permissions: tuple[str, ...]
    ) -> tuple[str, str] | None: ...

    def revoke_credential(self, credential_id: str) -> None: ...

    def touch_credential(self, credential_id: str) -> None: ...


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class AccessTokens:
    def __init__(self, admin_token: str) -> None:
        self._key = hmac.digest(admin_token.encode(), b"miroir-access-v1", "sha256")

    def _signature(self, encoded: str) -> str:
        return _b64(hmac.digest(self._key, encoded.encode(), hashlib.sha256))

    def sign(self, principal: Principal, ttl: int = ACCESS_TTL) -> str:
        payload = _b64(
            json.dumps(
                {
                    "v": 1,
                    "sub": principal.id,
                    "prm": principal.permissions,
                    "exp": int(time()) + ttl,
                },
                separators=(",", ":"),
            ).encode()
        )
        return f"{payload}.{self._signature(payload)}"

    def verify(
        self, token: str
    ) -> tuple[Principal, int] | Literal["invalid", "expired"]:
        payload, sep, signature = token.partition(".")
        if not sep or not hmac.compare_digest(
            signature.encode(), self._signature(payload).encode()
        ):
            return "invalid"
        try:
            claims = json.loads(
                base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
            )
            if (
                not isinstance(claims, dict)
                or claims.get("v") != 1
                or not isinstance(claims.get("sub"), str)
                or type(claims.get("exp")) is not int
                or not isinstance(claims.get("prm"), list)
                or not all(isinstance(value, str) for value in claims["prm"])
            ):
                return "invalid"
        except (ValueError, RecursionError):
            return "invalid"
        if claims["exp"] <= time():
            return "expired"
        return Principal(claims["sub"], tuple(claims["prm"])), claims["exp"]


def bearer_token(request: Request) -> str | None:
    scheme, _, secret = request.headers.get("authorization", "").partition(" ")
    return secret.strip() if scheme.lower() == "bearer" else None


def same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if request.method == "GET" or not origin:
        return True
    if origin == "null":
        return request.headers.get("sec-fetch-site") == "same-origin"
    try:
        return urlsplit(origin).netloc == request.url.netloc
    except ValueError:
        return False


def local_path(value: str) -> str:
    decoded = unquote(value)
    if not value.startswith("/") or decoded.startswith("//") or "\\" in decoded:
        return "/"
    return "/" if any(ord(c) < 32 or ord(c) == 127 for c in value) else value


class Forbidden(Exception):
    pass


class DeliveryUnavailable(Exception):
    pass


@dataclass(frozen=True, eq=False)
class PermissionCheck:
    permission: Callable[[Request], str]
    available: Callable[[Request], bool] | None = None

    def __call__(self, request: Request) -> None:
        principal: Principal = request.state.principal
        if not principal.allows(self.permission(request)):
            raise Forbidden
        if self.available is not None and not self.available(request):
            raise DeliveryUnavailable


def requires(permission: str) -> Depends:
    return Depends(PermissionCheck(lambda request: permission))


def requires_delivery(accepts_delivery: Callable[[str], bool]) -> Depends:
    return Depends(
        PermissionCheck(
            lambda request: f"deliver:{request.path_params['connection_id']}",
            lambda request: accepts_delivery(request.path_params["connection_id"]),
        )
    )
