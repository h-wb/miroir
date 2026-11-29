"""The web shell (package split, step 8): one HTTP surface that the control
plane's admin pages and the viewer both mount, so neither imports the other.

The shell owns credential checks, `/login`, `/logout`, and the security
headers with a content security policy per mounted
part, `/static/` over its own folder (and each part's that has no prefix of
its own; a part's prefix lets a gateway route its files by path), the template
loader over its own folder (`base.html`, `login.html`, `error.html`) and each
part's, and the header's navigation, to which each part adds its links. A part
adds its routes to `Shell.app` or hands them to `Shell.mount`; the composition
root (`src.cli`) decides which parts a process mounts. It imports only the kernel.
"""

import hmac
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool

from src.web.shell.auth import (
    ACCESS_COOKIE,
    ACCESS_TTL,
    SESSION_TTL,
    VIEW_TTL,
    AccessTokens,
    CredentialStore,
    DeliveryUnavailable,
    Forbidden,
    Principal,
    bearer_token,
    is_public,
    local_path,
    same_origin,
)
from src.web.shell.auth import (
    SESSION_COOKIE as SESSION_COOKIE,
)

STATIC_URL = "/static"
TEMPLATES_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"
# The policy of every response a part does not widen. Pages load styles,
# scripts and images from /static only; no address reaches another host;
# "no-referrer" would also make browsers post our own forms with
# "Origin: null", which the login check cannot tell from another site.
POLICY: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("default-src", ("'self'",)),
    ("img-src", ("'self'",)),
    ("object-src", ("'none'",)),
    ("base-uri", ("'none'",)),
    ("form-action", ("'self'",)),
    ("frame-ancestors", ("'none'",)),
)


def content_security_policy(extra: Mapping[str, Sequence[str]] | None = None) -> str:
    """The shell's policy, with a part's sources added to its directives."""
    extra = extra or {}
    unknown = set(extra) - {name for name, _ in POLICY}
    if unknown:
        raise ValueError(f"A part may only widen the shell's directives: {unknown}")
    return "; ".join(
        " ".join((name, *sources, *extra.get(name, ()))) for name, sources in POLICY
    )


# On every response; the policy is the shell's unless a mounted part answers
# the path and widens it (`Part.policy`).
SECURITY_HEADERS = {
    "Content-Security-Policy": content_security_policy(),
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


@dataclass(frozen=True)
class Link:
    """A link in the header of every page but the login."""

    href: str
    label: str


def _no_links() -> Sequence[Link]:
    return ()


@dataclass(frozen=True)
class Part:
    """What a part brings to the shell besides its routes."""

    # Its templates, found after the shell's and earlier parts'; they extend
    # `base.html` by name.
    templates: Path | None = None
    # Its static files, served under `static_url`: `/static/` beside the shell's,
    # or a prefix below it of its own, such as `/static/viewer`.
    static: Path | None = None
    static_url: str = STATIC_URL
    # The paths it answers, for its policy: "/timeline" is it and what is below.
    paths: tuple[str, ...] = ()
    # Sources it adds to the shell's directives, on its own paths only.
    policy: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Its header links, asked each time a page with a header is drawn.
    links: Callable[[], Sequence[Link]] = _no_links
    # Fixed messages a redirect names by `?notice=`: nothing is reflected.
    notices: Mapping[str, str] = field(default_factory=dict)


class NoQueryInAccessLog(logging.Filter):
    """uvicorn's access lines name the path with its query string (client,
    method, path, version, status). The query is dropped, on every path: an
    address may carry what was looked for (decision 040)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def quiet_access_log() -> None:
    """Install the filter on uvicorn's access logger, once. Logger filters
    survive uvicorn's own logging configuration, which replaces handlers."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, NoQueryInAccessLog) for f in logger.filters):
        logger.addFilter(NoQueryInAccessLog())


def _answers(prefix: str, path: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


class Shell:
    """The HTTP surface parts mount into: build it, mount each part, then
    `finish` it into the application to serve."""

    def __init__(
        self,
        token: str,
        home: str = "/",
        *,
        credentials: CredentialStore | None = None,
        metrics_token: str | None = None,
    ) -> None:
        """`home` is where a login lands: the page of this process to start on."""
        if len(token) < 16:
            raise ValueError("MIROIR_API_TOKEN must be at least 16 characters")
        self._token = token
        self._home = home
        self._access = AccessTokens(token)
        self._credentials = credentials
        self._metrics_token = metrics_token
        self._admin = Principal("admin", ("admin",))
        self._parts: list[Part] = []
        # Each part that widens the policy: its paths and its policy.
        self._policies: list[tuple[tuple[str, ...], str]] = []
        self._notices: dict[str, str] = {}
        self._static: list[Path] = [STATIC_DIR]
        # Parts' folders served under a prefix of their own: (prefix, folder).
        self._prefixed: list[tuple[str, Path]] = []
        self._loader = FileSystemLoader([str(TEMPLATES_DIR)])
        self.templates = Jinja2Templates(
            env=Environment(loader=self._loader, autoescape=select_autoescape())
        )
        # Drawn lazily by base.html, so a page without a header asks no part.
        self.templates.env.globals["navigation"] = self.navigation
        self._finished = False
        quiet_access_log()
        self.app = FastAPI(
            title="Miroir", docs_url=None, redoc_url=None, openapi_url=None
        )
        self._routes()

    def accepts(self, token: str) -> bool:
        """Whether this is the admin token."""
        return hmac.compare_digest(token.encode(), self._token.encode())

    def _checked(self, secret: str, kinds: tuple[str, ...]) -> Principal | None:
        if not secret or self._credentials is None:
            return None
        match = self._credentials.check_credential(secret, kinds)
        return Principal(*match) if match else None

    def _session(self, request: Request) -> Principal | None:
        if not same_origin(request):
            return None
        return self._checked(request.cookies.get(SESSION_COOKIE, ""), ("session",))

    def _login_principal(self, secret: str) -> Principal | None:
        if self.accepts(secret):
            return self._admin
        principal = self._checked(secret, ("token",))
        return principal if principal and principal.allows("timeline:read") else None

    def _signed_principal(self, token: str) -> tuple[Principal | None, bool]:
        verified = self._access.verify(token)
        if isinstance(verified, str):
            return None, verified == "expired"
        principal, _ = verified
        if self._credentials is not None and principal.id != "admin":
            active = self._credentials.active_credential(principal.id)
            if active is None:
                return None, False
            principal = Principal(
                principal.id, tuple(p for p in principal.permissions if p in active)
            )
        return principal, False

    def _authenticate(self, request: Request) -> tuple[Principal | None, bool, bool]:
        """Return the principal, whether access expired and whether to renew it."""
        secret = bearer_token(request)
        if secret is not None:
            if self.accepts(secret):
                return self._admin, False, False
            if (
                self._credentials is not None
                and self._metrics_token
                and hmac.compare_digest(secret.encode(), self._metrics_token.encode())
            ):
                return Principal("metrics", ("metrics:read",)), False, False
            if "." in secret:
                principal, expired = self._signed_principal(secret)
                return principal, expired, False
            return self._checked(secret, ("token", "delivery")), False, False
        if not same_origin(request):
            return None, False, False
        access = request.cookies.get(ACCESS_COOKIE, "")
        if self._credentials is not None and SESSION_COOKIE in request.cookies:
            session = self._session(request)
            if session is None:
                return None, False, False
            verified = self._access.verify(access)
            renew = (
                isinstance(verified, str)
                or verified[0] != session
                or verified[1] - time.time() <= ACCESS_TTL / 2
            )
            return session, False, renew
        principal, expired = self._signed_principal(access)
        return principal, expired, False

    def _touch(self, principal: Principal) -> None:
        if self._credentials is not None and principal.id not in ("admin", "metrics"):
            self._credentials.touch_credential(principal.id)

    @staticmethod
    def _cookie(
        response: Response, request: Request, name: str, value: str, ttl: int
    ) -> None:
        response.set_cookie(
            name,
            value,
            max_age=ttl,
            path="/",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )

    def _access_cookie(
        self,
        response: Response,
        request: Request,
        principal: Principal,
        ttl: int = ACCESS_TTL,
        *,
        cookie_ttl: int | None = None,
    ) -> None:
        # Keep an expired serve token available to view, so it can send the browser
        # to the refresh route even after a long idle period.
        lifetime = cookie_ttl or (SESSION_TTL if self._credentials is not None else ttl)
        self._cookie(
            response,
            request,
            ACCESS_COOKIE,
            self._access.sign(principal, ttl),
            lifetime,
        )

    @staticmethod
    def _clear_cookie(response: Response, request: Request, name: str) -> None:
        response.delete_cookie(
            name,
            path="/",
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
        )

    def mount(self, part: Part, routers: Sequence[APIRouter] = ()) -> None:
        """Add a part: its folders, links and policy, and the
        routers it hands over, in their order."""
        if self._finished:
            raise RuntimeError("The shell is finished: mount every part before")
        if part.policy and not part.paths:
            raise ValueError("A part that widens the policy names the paths it answers")
        if any(prefix.rstrip("/") == "" for prefix in part.paths):
            raise ValueError("A part cannot widen the policy of every page")
        url = part.static_url.rstrip("/")
        if url != STATIC_URL and not url.startswith(STATIC_URL + "/"):
            raise ValueError(f"A part's static files are served below {STATIC_URL}/")
        if url in (prefix for prefix, _ in self._prefixed):
            raise ValueError(f"Two parts serve their static files at {url}")
        self._parts.append(part)
        if part.policy:
            self._policies.append((part.paths, content_security_policy(part.policy)))
        self._notices.update(part.notices)
        if part.templates is not None:
            self._loader.searchpath.append(str(part.templates))
        if part.static is not None and url == STATIC_URL:
            self._static.append(part.static)
        elif part.static is not None:
            self._prefixed.append((url, part.static))
        for router in routers:
            self.app.include_router(router)

    def navigation(self) -> list[Link]:
        """The header's links: each part's, in the order they were mounted."""
        return [link for part in self._parts for link in part.links()]

    def page(self, request: Request, name: str, **context: Any) -> HTMLResponse:
        context["notice"] = self._notices.get(request.query_params.get("notice", ""))
        return self.templates.TemplateResponse(request, name, context)

    def policy(self, path: str) -> str:
        """The content security policy of a path: that of the part that answers
        it, or the shell's."""
        for paths, policy in self._policies:
            if any(_answers(prefix, path) for prefix in paths):
                return policy
        return SECURITY_HEADERS["Content-Security-Policy"]

    def finish(self) -> FastAPI:
        """The application: the login check and the headers wrap every part's
        own middleware, and `/static/` serves every part's folder, each under
        its prefix."""
        if self._finished:
            raise RuntimeError("The shell is already finished")
        self._finished = True
        app = self.app

        @app.middleware("http")
        async def require_login(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            path = request.url.path
            if is_public(path):
                return await call_next(request)
            principal, expired, renew = await run_in_threadpool(
                self._authenticate, request
            )
            if principal is None:
                htmx = request.headers.get("hx-request") == "true"
                target = "/login"
                if (
                    expired
                    and self._credentials is None
                    and (htmx or request.method == "GET")
                ):
                    next_path = request.url.path
                    if htmx:
                        try:
                            next_path = urlsplit(
                                request.headers.get("hx-current-url", "")
                            ).path
                        except ValueError:
                            next_path = "/"
                    elif request.url.query:
                        next_path += "?" + request.url.query
                    target = "/auth/refresh?" + urlencode(
                        {"next": local_path(next_path)}
                    )
                if htmx and expired and self._credentials is None:
                    return Response(status_code=401, headers={"HX-Redirect": target})
                if path.startswith("/api/") or path == "/metrics":
                    return JSONResponse(
                        {"error": "expired" if expired else "unauthorized"},
                        status_code=401,
                    )
                if htmx:
                    return Response(status_code=401, headers={"HX-Redirect": target})
                return RedirectResponse(target, status_code=303)
            request.state.principal = principal
            await run_in_threadpool(self._touch, principal)
            response = await call_next(request)
            if renew:
                self._access_cookie(response, request, principal)
            return response

        @app.middleware("http")
        async def security_headers(
            request: Request, call_next: Callable[[Request], Awaitable[Response]]
        ) -> Response:
            response = await call_next(request)
            response.headers.update(SECURITY_HEADERS)
            response.headers["Content-Security-Policy"] = self.policy(request.url.path)
            if request.url.path.startswith("/static/"):
                # Names carry no version: revalidate (ETag) so a deploy shows at once.
                response.headers["Cache-Control"] = "no-cache"
            return response

        # A prefix of a part's own first: the first mount that matches answers.
        for url, folder in self._prefixed:
            app.mount(url, StaticFiles(directory=folder))
        static = StaticFiles(directory=STATIC_DIR)
        # A name is looked for in the shell's folder, then in each part's.
        static.all_directories = list(self._static)
        app.mount(STATIC_URL, static, name="static")
        return app

    def _routes(self) -> None:
        app = self.app

        @app.exception_handler(DeliveryUnavailable)
        async def delivery_unavailable(request: Request, error: Exception) -> Response:
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        @app.exception_handler(Forbidden)
        async def forbidden(request: Request, error: Exception) -> Response:
            if request.url.path.startswith("/api/"):
                return JSONResponse({"error": "forbidden"}, status_code=403)
            return self.templates.TemplateResponse(
                request, "error.html", {"message": "Forbidden"}, status_code=403
            )

        @app.get("/login", response_class=HTMLResponse)
        def login_form(request: Request) -> HTMLResponse:
            return self.page(request, "login.html", failed=False)

        @app.post("/login")
        def login(request: Request, token_input: str = Form(alias="token")) -> Response:
            principal = (
                self._login_principal(token_input) if same_origin(request) else None
            )
            if principal is None:
                return self.templates.TemplateResponse(
                    request,
                    "login.html",
                    {"failed": True, "notice": None},
                    status_code=401,
                )
            response = RedirectResponse(self._home, status_code=303)
            if self._credentials is not None:
                self._touch(principal)
                permissions = tuple(
                    p for p in principal.permissions if p in ("admin", "timeline:read")
                )
                session = self._credentials.create_session(permissions)
                if session is None:
                    # Without an installation ID, only the admin can sign in;
                    # give them time to repair the file without creating a session.
                    self._clear_cookie(response, request, SESSION_COOKIE)
                    self._access_cookie(
                        response, request, principal, cookie_ttl=ACCESS_TTL
                    )
                else:
                    credential_id, secret = session
                    self._cookie(response, request, SESSION_COOKIE, secret, SESSION_TTL)
                    self._access_cookie(
                        response, request, Principal(credential_id, permissions)
                    )
            else:
                self._access_cookie(response, request, principal, VIEW_TTL)
            return response

        @app.post("/logout")
        def logout(request: Request) -> Response:
            has_cookie = any(
                name in request.cookies for name in (SESSION_COOKIE, ACCESS_COOKIE)
            )
            if has_cookie and not same_origin(request):
                return RedirectResponse("/login", status_code=303)
            session = self._session(request)
            if self._credentials is not None and session is not None:
                self._credentials.revoke_credential(session.id)
            response = RedirectResponse("/login", status_code=303)
            for name in (SESSION_COOKIE, ACCESS_COOKIE):
                self._clear_cookie(response, request, name)
            # Screenshots stay in the browser's cache for a year otherwise, and htmx
            # keeps the last address (a search's words) in session storage.
            response.headers["Clear-Site-Data"] = '"cache", "storage"'
            return response

        @app.api_route("/auth/refresh", methods=["GET", "POST"])
        def refresh(request: Request) -> Response:
            principal = self._session(request)
            if principal is None:
                if request.method == "GET":
                    return RedirectResponse("/login", status_code=303)
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            self._touch(principal)
            response = (
                RedirectResponse(
                    local_path(request.query_params.get("next", "/")), status_code=303
                )
                if request.method == "GET"
                else Response(status_code=204)
            )
            self._access_cookie(response, request, principal)
            return response

        if self._credentials is not None:

            @app.post("/api/auth/token")
            def exchange(request: Request) -> Response:
                principal = self._login_principal(bearer_token(request) or "")
                if principal is None:
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                self._touch(principal)
                return JSONResponse(
                    {
                        "access_token": self._access.sign(principal),
                        "token_type": "Bearer",
                        "expires_in": ACCESS_TTL,
                        "permissions": principal.permissions,
                    },
                    headers={"Cache-Control": "no-store"},
                )
