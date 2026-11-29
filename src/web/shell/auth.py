"""Who is asking, and what they may open ([Credentials and
permissions](../../../docs/decisions/2026-11-29-credentials.md)).

The shell's mechanism, with no product in it: what each permission is and opens
is the kernel's catalogue (`src.kernel.permissions`), and stored credentials are
the control plane's, handed in as a `CredentialStore` on `serve` and absent on
`view`. `Authenticator` turns a request into an `Authentication` through a list
of small checks, one per way of logging in; `requires` makes the dependency a
route declares; `Caller` gives a handler the principal.
"""

import base64
import hashlib
import hmac
import json
from collections.abc import Callable
from dataclasses import dataclass
from time import time
from typing import Annotated, Literal, Protocol
from urllib.parse import unquote, urlsplit

from fastapi import Request
from fastapi.params import Depends

from src.kernel.permissions import (
    CATALOGUE,
    CredentialRecord,
    Permission,
    allows,
    opening_pages,
)

SESSION_COOKIE = "miroir_session"
ACCESS_COOKIE = "miroir_access"
ACCESS_TTL = 600
VIEW_TTL = 12 * 3600
SESSION_TTL = 30 * 24 * 3600
# An access token says what it is, as stored secrets do (src.control.credentials).
ACCESS_PREFIX = "miroir_at_"
PUBLIC_PATHS = frozenset(
    {"/login", "/logout", "/healthz", "/api/auth/token", "/auth/refresh"}
)

Kind = Literal["admin", "metrics", "token", "session", "delivery"]


def is_public(path: str) -> bool:
    return path in PUBLIC_PATHS or path.startswith("/static/")


@dataclass(frozen=True)
class Principal:
    """Who is asking: the admin token, the metrics token, or a stored
    credential (`id` set) of a kind."""

    kind: Kind
    id: str | None
    permissions: tuple[str, ...]

    def allows(self, permission: Permission | str) -> bool:
        wanted = permission if isinstance(permission, str) else permission.name
        return allows(self.permissions, wanted)

    @property
    def stored(self) -> bool:
        return self.id is not None


ADMIN_PRINCIPAL = Principal("admin", None, ("admin",))
METRICS_PRINCIPAL = Principal("metrics", None, ("metrics:read",))


class CredentialStore(Protocol):
    """The control plane's credentials, as the shell needs them on `serve`."""

    def check(self, secret: str, kinds: tuple[str, ...]) -> CredentialRecord | None: ...

    def active(self, credential_id: str) -> CredentialRecord | None: ...

    def create_session(self, permissions: tuple[str, ...]) -> tuple[str, str] | None:
        """A new session's id and secret, or None when none can be recorded."""
        ...

    def revoke(self, credential_id: str) -> None: ...

    def touch(self, credential_id: str) -> None: ...


def _principal(record: CredentialRecord) -> Principal:
    kind: Kind = record.kind  # type: ignore[assignment]
    return Principal(kind, record.id, record.permissions)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


class AccessTokens:
    """Ten-minute tokens `serve` signs and both processes verify, with a key
    derived from the admin token."""

    def __init__(self, admin_token: str) -> None:
        self._key = hmac.digest(admin_token.encode(), b"miroir-access-v1", "sha256")

    def _signature(self, encoded: str) -> str:
        return _b64(hmac.digest(self._key, encoded.encode(), hashlib.sha256))

    def sign(self, principal: Principal, ttl: int = ACCESS_TTL) -> str:
        payload = _b64(
            json.dumps(
                {
                    "v": 1,
                    "knd": principal.kind,
                    "sub": principal.id,
                    "prm": principal.permissions,
                    "exp": int(time()) + ttl,
                },
                separators=(",", ":"),
            ).encode()
        )
        return f"{ACCESS_PREFIX}{payload}.{self._signature(payload)}"

    def verify(
        self, token: str
    ) -> tuple[Principal, int] | Literal["invalid", "expired"]:
        if not token.startswith(ACCESS_PREFIX):
            return "invalid"
        payload, sep, signature = token.removeprefix(ACCESS_PREFIX).partition(".")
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
                or claims.get("knd") not in ("admin", "token", "session")
                or not isinstance(claims.get("sub"), str | None)
                or type(claims.get("exp")) is not int
                or not isinstance(claims.get("prm"), list)
                or not all(isinstance(value, str) for value in claims["prm"])
            ):
                return "invalid"
        except (ValueError, RecursionError):
            return "invalid"
        if claims["exp"] <= time():
            return "expired"
        principal = Principal(claims["knd"], claims["sub"], tuple(claims["prm"]))
        return principal, claims["exp"]


@dataclass(frozen=True)
class Authentication:
    """What a request proved: who (None for nobody), whether it carried an
    access token that has expired, and whether `serve` should renew the
    access cookie on the way out."""

    principal: Principal | None = None
    expired: bool = False
    renew: bool = False


NOBODY = Authentication()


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


class Authenticator:
    """Every way of logging in, each a small check. A bearer check answers
    None when the secret is not of its kind, so the next one tries."""

    def __init__(
        self,
        admin_token: str,
        credentials: CredentialStore | None = None,
        metrics_token: str | None = None,
    ) -> None:
        self.tokens = AccessTokens(admin_token)
        self.credentials = credentials
        self._admin_token = admin_token
        self._metrics_token = metrics_token
        self._bearers: tuple[Callable[[str], Authentication | None], ...] = (
            self._admin,
            self._metrics,
            self._access,
            self._stored,
        )

    @property
    def records_sessions(self) -> bool:
        """Whether this process holds the store: `serve`, not `view`."""
        return self.credentials is not None

    def authenticate(self, request: Request) -> Authentication:
        secret = bearer_token(request)
        if secret is not None:
            for check in self._bearers:
                found = check(secret)
                if found is not None:
                    return found
            return NOBODY
        if not same_origin(request):
            return NOBODY
        if self.credentials is not None and SESSION_COOKIE in request.cookies:
            return self._session_cookie(request)
        access = request.cookies.get(ACCESS_COOKIE)
        return self._access(access) or NOBODY if access else NOBODY

    def is_admin_token(self, secret: str) -> bool:
        return hmac.compare_digest(secret.encode(), self._admin_token.encode())

    def _admin(self, secret: str) -> Authentication | None:
        return Authentication(ADMIN_PRINCIPAL) if self.is_admin_token(secret) else None

    def _metrics(self, secret: str) -> Authentication | None:
        if self.credentials is None or not self._metrics_token:
            return None
        if hmac.compare_digest(secret.encode(), self._metrics_token.encode()):
            return Authentication(METRICS_PRINCIPAL)
        return None

    def _access(self, secret: str) -> Authentication | None:
        if not secret.startswith(ACCESS_PREFIX):
            return None
        verified = self.tokens.verify(secret)
        if isinstance(verified, str):
            return Authentication(expired=verified == "expired")
        principal, _ = verified
        if self.credentials is not None and principal.stored:
            # On serve a revoked credential's token stops at once.
            assert principal.id is not None
            record = self.credentials.active(principal.id)
            if record is None:
                return NOBODY
            principal = Principal(
                principal.kind,
                principal.id,
                tuple(p for p in principal.permissions if p in record.permissions),
            )
        return Authentication(principal)

    def _stored(self, secret: str) -> Authentication | None:
        principal = self._checked(secret, ("token", "delivery"))
        return Authentication(principal) if principal else NOBODY

    def _checked(self, secret: str, kinds: tuple[str, ...]) -> Principal | None:
        if not secret or self.credentials is None:
            return None
        record = self.credentials.check(secret, kinds)
        return _principal(record) if record else None

    def session(self, request: Request) -> Principal | None:
        """The session the cookie names, when valid and the request same-origin."""
        if not same_origin(request):
            return None
        return self._checked(request.cookies.get(SESSION_COOKIE, ""), ("session",))

    def _session_cookie(self, request: Request) -> Authentication:
        session = self.session(request)
        if session is None:
            return NOBODY
        verified = self.tokens.verify(request.cookies.get(ACCESS_COOKIE, ""))
        renew = (
            isinstance(verified, str)
            or verified[0] != session
            or verified[1] - time() <= ACCESS_TTL / 2
        )
        return Authentication(session, renew=renew)

    def login(self, secret: str) -> Principal | None:
        """Who a login or a token exchange with this secret is: the admin token,
        or on serve a `token` credential holding a permission that opens pages."""
        if self.is_admin_token(secret):
            return ADMIN_PRINCIPAL
        principal = self._checked(secret, ("token",))
        if principal is None or not opening_pages(principal.permissions):
            return None
        return principal

    def touch(self, principal: Principal) -> None:
        if self.credentials is not None and principal.id is not None:
            self.credentials.touch(principal.id)


class Forbidden(Exception):
    pass


@dataclass(frozen=True, eq=False)
class PermissionCheck:
    """The dependency a route declares: the catalogue's permission, its scope
    filled from the route's path."""

    permission: Permission

    def __call__(self, request: Request) -> None:
        principal: Principal = request.state.principal
        wanted = self.permission.of(request.path_params)
        if not principal.allows(wanted):
            raise Forbidden


def requires(permission: Permission) -> Depends:
    """`dependencies=[requires(TIMELINE_READ)]`; a scoped permission takes its
    scope from the path: `requires(DELIVER)` on `/…/{connection_id}/…`."""
    if permission not in CATALOGUE:
        raise ValueError(f"Not in the permission catalogue: {permission.name}")
    return Depends(PermissionCheck(permission))


def current_principal(request: Request) -> Principal:
    """Who is asking, for a handler: set by the shell before any route runs."""
    principal: Principal = request.state.principal
    return principal


Caller = Annotated[Principal, Depends(current_principal)]
