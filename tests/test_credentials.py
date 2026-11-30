"""Credentials and permissions over synthetic installations."""

import hashlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import sqlalchemy as sa
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from src.cli.compose import admin_app
from src.cli.view import viewer_app
from src.control.operations import credentials, delivery_tokens, schema_info
from src.control.service import MiroirService
from src.kernel.errors import OperationError
from src.kernel.permissions import (
    CATALOGUE,
    DELIVER,
    CredentialRecord,
    Permission,
    allows,
    check_grant,
    definition,
    grantable,
    opening_pages,
)
from src.viewer.settings import ViewerSettings
from src.web.shell.auth import (
    ACCESS_COOKIE,
    ACCESS_TTL,
    SESSION_COOKIE,
    VIEW_TTL,
    AccessTokens,
    PermissionCheck,
    Principal,
    is_public,
    requires,
)
from tests.test_collector_reports import (
    ADMIN,
    METRICS,
    REPORT,
    ReportFixture,
    bearer,
    report,
)


class AccessTokenTests(unittest.TestCase):
    def test_sign_verify_expired_and_tampered(self):
        signer = AccessTokens(ADMIN)
        principal = Principal("token", "synthetic", ("timeline:read",))
        with patch("src.web.shell.auth.time", return_value=10_000):
            token = signer.sign(principal)
            self.assertEqual(signer.verify(token), (principal, 10_600))
            self.assertNotIn("=", token)
            payload, sig = token.split(".")
            self.assertEqual(signer.verify(f"{payload}A.{sig}"), "invalid")
            self.assertEqual(
                AccessTokens("other-synthetic-key").verify(token), "invalid"
            )
            self.assertEqual(signer.verify(signer.sign(principal, ttl=-1)), "expired")


class CatalogueTests(unittest.TestCase):
    def test_what_each_permission_opens(self):
        self.assertTrue(allows(["admin"], "timeline:read"))
        self.assertFalse(allows(["admin"], "metrics:read"))
        self.assertFalse(allows(["admin"], "deliver:screen"))
        self.assertFalse(allows(["timeline:read"], "admin"))
        self.assertTrue(allows(["deliver:screen"], "deliver:screen"))
        self.assertFalse(allows(["deliver:screen"], "deliver:browser"))
        self.assertEqual(DELIVER.of({"connection_id": "screen"}), "deliver:screen")
        self.assertIs(definition("deliver:screen"), DELIVER)
        self.assertIsNone(definition("deliver:"))
        self.assertEqual(opening_pages(["metrics:read", "admin"]), ("admin",))

    def test_what_a_token_may_be_granted(self):
        self.assertEqual(
            check_grant(["timeline:read", "timeline:read"]), ("timeline:read",)
        )
        for names, message in (
            ([], "at least one"),
            (["owner"], "Unknown permission"),
            (["deliver:screen"], "connection's page"),
        ):
            with (
                self.subTest(names=names),
                self.assertRaisesRegex(OperationError, message),
            ):
                check_grant(names)
        self.assertNotIn(DELIVER, grantable())

    def test_a_route_can_only_require_a_catalogued_permission(self):
        with self.assertRaises(ValueError):
            requires(Permission("timline:read", "A typo"))

    def test_secrets_say_what_they_are(self):
        signer = AccessTokens(ADMIN)
        self.assertTrue(
            signer.sign(Principal("token", "a", ("timeline:read",))).startswith(
                "miroir_at_"
            )
        )
        self.assertEqual(signer.verify("miroir_tok_" + "a" * 43), "invalid")


class CredentialTests(ReportFixture):
    def setUp(self):
        super().setUp()
        self.serve_app = admin_app(self.service, ADMIN, metrics_token=METRICS)
        self.view_app = viewer_app(ADMIN, ViewerSettings(None, self.fail))

    def client_for(self, app):
        return TestClient(
            app, follow_redirects=False, base_url="https://miroir.example"
        )

    def test_every_api_route_declares_its_permission(self):
        def routes(router, inherited=()):
            for route in router.routes:
                if isinstance(route, APIRoute):
                    yield route, (*inherited, *route.dependencies)
                elif hasattr(route, "original_router"):
                    # FastAPI keeps included routers nested and applies their
                    # dependencies from the include context at routing time.
                    yield from routes(
                        route.original_router,
                        (*inherited, *route.include_context.dependencies),
                    )

        for app in (self.serve_app, self.view_app):
            for route, dependencies in routes(app):
                if not is_public(route.path):
                    with self.subTest(path=route.path, methods=route.methods):
                        checks = [
                            d.dependency
                            for d in dependencies
                            if isinstance(d.dependency, PermissionCheck)
                        ]
                        self.assertTrue(checks)
                        for check in checks:
                            self.assertIn(check.permission, CATALOGUE)

    def test_permission_matrix(self):
        timeline = self.service.credentials.create("Timeline", ["timeline:read"])[
            "secret"
        ]
        revoked = self.service.credentials.create("Revoked", ["admin"])
        self.service.credentials.revoke(revoked["id"])
        expired = self.service.credentials.create(
            "Expired", ["admin"], datetime.now(timezone.utc) - timedelta(days=1)
        )
        session = self.client_for(self.serve_app)
        self.assertEqual(session.post("/login", data={"token": ADMIN}).status_code, 303)
        browser_report = REPORT.replace("screen", "browser")
        requests = (
            (self.serve_app, "GET", "/api/credentials", None),
            (self.serve_app, "POST", REPORT, report()),
            (self.serve_app, "POST", browser_report, report()),
            (self.serve_app, "GET", "/metrics", None),
            (self.view_app, "GET", "/api/timeline/health", None),
        )
        for label, headers, cookies, expected in (
            ("admin", bearer(ADMIN), {}, (200, 403, 403, 403, 503)),
            ("timeline secret", bearer(timeline), {}, (403, 403, 403, 403, 401)),
            ("delivery", self.screen, {}, (403, 204, 403, 403, 401)),
            ("metrics", bearer(METRICS), {}, (403, 403, 403, 200, 401)),
            ("session", {}, dict(session.cookies), (200, 403, 403, 403, 503)),
            (
                "session as bearer",
                bearer(session.cookies[SESSION_COOKIE]),
                {},
                (401,) * 5,
            ),
            ("revoked", bearer(revoked["secret"]), {}, (401,) * 5),
            ("expired", bearer(expired["secret"]), {}, (401,) * 5),
        ):
            for (app, method, path, body), status in zip(
                requests, expected, strict=True
            ):
                with self.subTest(credential=label, path=path):
                    client = self.client_for(app)
                    client.cookies.update(cookies)
                    response = client.request(method, path, headers=headers, json=body)
                    self.assertEqual(response.status_code, status, response.text)
                    if status == 403 and path.startswith("/api/"):
                        self.assertEqual(response.json(), {"error": "forbidden"})

    def test_a_bearer_gets_json_on_every_path(self):
        expired = AccessTokens(ADMIN).sign(
            Principal("token", "synthetic", ("timeline:read",)), ttl=-1
        )
        for app in (self.serve_app, self.view_app):
            for path in ("/media/screen/screenshots/a.jpeg", "/timeline"):
                for secret, error in ((expired, "expired"), ("wrong", "unauthorized")):
                    with self.subTest(app=app, path=path, error=error):
                        response = self.client_for(app).get(
                            path, headers=bearer(secret)
                        )
                        self.assertEqual(response.status_code, 401)
                        self.assertEqual(response.json(), {"error": error})

    def test_new_delivery_and_session_secrets_are_prefixed(self):
        self.assertTrue(
            self.service.create_delivery_token("screen").startswith("miroir_dlv_")
        )
        session = self.client_for(self.serve_app)
        session.post("/login", data={"token": ADMIN})
        self.assertTrue(session.cookies[SESSION_COOKIE].startswith("miroir_ses_"))

    def test_management_exchange_and_revocation(self):
        serve = self.client_for(self.serve_app)
        view = self.client_for(self.view_app)
        for body in (
            {"name": " ", "permissions": ["admin"]},
            {"name": "Phone", "permissions": ["deliver:missing"]},
            {"name": "Phone", "permissions": ["timeline:read", "deliver:screen"]},
            {"name": "Phone", "permissions": ["owner"]},
        ):
            self.assertEqual(
                serve.post(
                    "/api/credentials", headers=bearer(ADMIN), json=body
                ).status_code,
                400,
            )
        with self.assertRaisesRegex(OperationError, "connection's page"):
            self.service.credentials.create("Phone", ["deliver:screen"])
        response = serve.post(
            "/api/credentials",
            headers=bearer(ADMIN),
            json={"name": "Phone", "permissions": ["timeline:read"]},
        )
        self.assertEqual(response.status_code, 201)
        credential = response.json()
        secret = credential.pop("secret")
        listing = serve.get("/api/credentials", headers=bearer(ADMIN))
        self.assertIn(credential, listing.json())
        self.assertNotIn(secret, listing.text)
        self.assertNotIn("hash", listing.text)
        for headers in ({}, bearer(METRICS), self.screen):
            self.assertEqual(
                serve.post("/api/auth/token", headers=headers).status_code, 401
            )
        for token, permissions in ((ADMIN, ["admin"]), (secret, ["timeline:read"])):
            exchanged = serve.post("/api/auth/token", headers=bearer(token)).json()
            self.assertEqual(exchanged["expires_in"], ACCESS_TTL)
            self.assertEqual(exchanged["permissions"], permissions)
            self.assertEqual(exchanged["token_type"], "Bearer")
        access = bearer(exchanged["access_token"])
        self.assertEqual(serve.post("/api/auth/token", headers=access).status_code, 401)
        self.assertEqual(
            view.post("/api/auth/token", headers=bearer(secret)).status_code, 404
        )
        self.assertEqual(
            view.get("/api/timeline/health", headers=access).status_code, 503
        )
        first_use = next(
            c for c in self.service.credentials.records() if c["id"] == credential["id"]
        )["last_used_at"]
        self.assertIsNotNone(first_use)
        self.assertEqual(serve.get("/api/credentials", headers=access).status_code, 403)
        self.assertEqual(
            next(
                c
                for c in self.service.credentials.records()
                if c["id"] == credential["id"]
            )["last_used_at"],
            first_use,
        )
        self.assertEqual(
            serve.post(
                f"/api/credentials/{credential['id']}/revoke", headers=bearer(ADMIN)
            ).status_code,
            204,
        )
        self.assertEqual(serve.get("/api/credentials", headers=access).status_code, 401)
        self.assertEqual(
            serve.post("/api/auth/token", headers=bearer(secret)).status_code, 401
        )
        self.assertEqual(
            view.get("/api/timeline/health", headers=access).status_code, 503
        )

    def test_login_refresh_logout_and_expired_view_paths(self):
        serve = self.client_for(self.serve_app)
        view = self.client_for(self.view_app)
        mixed = self.service.credentials.create(
            "Phone", ["timeline:read", "metrics:read"]
        )["secret"]
        with patch("src.web.shell.auth.time", return_value=10_000):
            logged_in = serve.post("/login", data={"token": mixed})
        self.assertEqual(logged_in.status_code, 303)
        for cookie in logged_in.headers.get_list("set-cookie"):
            for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
                self.assertIn(attribute, cookie)
        old = dict(serve.cookies)
        (session,) = [
            c for c in self.service.credentials.records() if c["kind"] == "session"
        ]
        self.assertEqual(session["permissions"], ["timeline:read"])
        self.assertEqual(serve.get("/api/credentials").status_code, 403)
        renewed = serve.cookies[ACCESS_COOKIE]
        self.assertNotEqual(renewed, old[ACCESS_COOKIE])
        view.cookies.update(old)
        expired = view.get("/api/timeline/health")
        self.assertEqual(
            (expired.status_code, expired.json()), (401, {"error": "expired"})
        )
        for headers, next_path in (
            ({}, "/timeline?day=2026-11-20"),
            (
                {
                    "HX-Request": "true",
                    "HX-Current-URL": "https://miroir.example/timeline/day?q=now",
                },
                "/timeline/day",
            ),
        ):
            page = view.get("/timeline?day=2026-11-20", headers=headers)
            htmx = bool(headers)
            self.assertEqual(page.status_code, 401 if htmx else 303)
            url = urlsplit(page.headers["HX-Redirect" if htmx else "Location"])
            self.assertEqual(url.path, "/auth/refresh")
            self.assertEqual(parse_qs(url.query), {"next": [next_path]})
        self.assertEqual(
            serve.get("/auth/refresh", params={"next": "/timeline?x=1"}).headers[
                "Location"
            ],
            "/timeline?x=1",
        )
        self.assertEqual(
            serve.get("/auth/refresh", params={"next": "//other.example"}).headers[
                "Location"
            ],
            "/",
        )
        self.assertEqual(
            serve.post(
                "/auth/refresh", headers={"Origin": "https://other.example"}
            ).status_code,
            401,
        )
        self.assertEqual(serve.post("/auth/refresh").status_code, 204)
        self.assertEqual(view.post("/auth/refresh").status_code, 401)
        self.assertEqual(view.get("/auth/refresh").headers["Location"], "/login")
        logout = serve.post("/logout")
        self.assertEqual(logout.status_code, 303)
        self.assertFalse(serve.cookies)
        self.assertTrue(
            next(
                c
                for c in self.service.credentials.records()
                if c["id"] == session["id"]
            )["revoked_at"]
        )
        serve.cookies.update({**old, ACCESS_COOKIE: renewed})
        self.assertEqual(serve.post("/auth/refresh").status_code, 401)
        self.assertEqual(serve.get("/auth/refresh").headers["Location"], "/login")
        self.assertEqual(
            serve.get("/api/credentials", headers=bearer(renewed)).status_code, 401
        )
        self.assertEqual(view.post("/login", data={"token": mixed}).status_code, 401)
        view.cookies.clear()
        with patch("src.web.shell.auth.time", return_value=10_000):
            standalone = view.post("/login", data={"token": ADMIN})
            self.assertNotIn(SESSION_COOKIE, standalone.cookies)
            self.assertEqual(
                AccessTokens(ADMIN).verify(standalone.cookies[ACCESS_COOKIE])[1],
                10_000 + VIEW_TTL,
            )

    def test_admin_can_open_config_editor_with_broken_config_at_startup(self):
        for text, has_id in (
            (json.dumps({"id": "test", "connections": "broken"}), True),
            ("{", False),
        ):
            with self.subTest(has_id=has_id):
                self.config.write_text(text)
                service = MiroirService(
                    self.config,
                    self.store,
                    self.root / "artifacts",
                    self.service.executor,
                )
                serve = self.client_for(admin_app(service, ADMIN))
                self.assertEqual(
                    serve.post("/login", data={"token": ADMIN}).status_code, 303
                )
                self.assertEqual(SESSION_COOKIE in serve.cookies, has_id)
                self.assertEqual(serve.get("/config").status_code, 200)
                self.assertEqual(
                    serve.get("/api/credentials", headers=bearer("wrong")).status_code,
                    401,
                )
                if has_id:
                    with patch(
                        "src.control.credentials.load_miroir_id",
                        side_effect=AssertionError("ID already cached"),
                    ):
                        self.assertEqual(serve.get("/api/credentials").status_code, 200)

    def test_logout_clears_stale_cookies_and_login_purges_dead_sessions(self):
        serve = self.client_for(self.serve_app)
        view = self.client_for(self.view_app)
        with patch("src.web.shell.auth.time", return_value=10_000):
            self.assertEqual(
                serve.post("/login", data={"token": ADMIN}).status_code, 303
            )
        view.cookies.update(serve.cookies)
        refused = serve.post("/logout", headers={"Origin": "https://other.example"})
        self.assertNotIn("set-cookie", refused.headers)
        self.assertEqual(serve.post("/auth/refresh").status_code, 204)
        (session,) = [
            c for c in self.service.credentials.records() if c["kind"] == "session"
        ]
        self.service.credentials.revoke(session["id"])
        for client in (view, serve):
            with self.subTest(app=client.app):
                logout = client.post("/logout")
                self.assertEqual(logout.headers["location"], "/login")
                self.assertEqual(
                    logout.headers["clear-site-data"], '"cache", "storage"'
                )
                self.assertFalse(client.cookies)
                self.assertEqual(client.post("/auth/refresh").status_code, 401)
        self.store.create_credential(
            "test",
            name="Expired",
            kind="session",
            permissions=["admin"],
            secret_hash="a" * 64,
            expires_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
        self.assertEqual(serve.post("/login", data={"token": ADMIN}).status_code, 303)
        (current,) = [
            c for c in self.service.credentials.records() if c["kind"] == "session"
        ]
        self.assertNotEqual(current["id"], session["id"])
        self.assertEqual(current["name"], "Browser session")

    def test_migrates_v8_delivery_credential_and_keeps_delivering(self):
        secret = "synthetic-v8-delivery-key"
        created = datetime(2026, 11, 20, tzinfo=timezone.utc)
        with self.store.engine.begin() as db:
            credentials.drop(db)
            delivery_tokens.create(db)
            db.execute(schema_info.update().values(version=8))
            db.execute(
                delivery_tokens.insert().values(
                    miroir_id="test",
                    connection_id="screen",
                    token_hash=hashlib.sha256(secret.encode()).hexdigest(),
                    updated_at=created,
                )
            )
        self.store.migrate()
        self.store.migrate()
        self.assertFalse(sa.inspect(self.store.engine).has_table("delivery_tokens"))
        (migrated,) = self.service.credentials.records()
        self.assertEqual(migrated["name"], "screen delivery")
        self.assertEqual(migrated["created_at"], created.isoformat())
        self.assertEqual(
            self.client_for(self.serve_app)
            .post(REPORT, headers=bearer(secret), json=report())
            .status_code,
            204,
        )


class CredentialPageAndCliTests(ReportFixture):
    def setUp(self):
        super().setUp()
        self.client = TestClient(
            admin_app(self.service, ADMIN, metrics_token=METRICS),
            follow_redirects=False,
            base_url="https://miroir.example",
        )
        self.assertEqual(
            self.client.post("/login", data={"token": ADMIN}).status_code, 303
        )

    def test_the_page_makes_shows_once_and_revokes(self):
        page = self.client.get("/credentials")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Browser session", page.text)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        made = self.client.post(
            "/credentials",
            data={"name": "Phone", "permissions": ["timeline:read"]},
        )
        self.assertEqual(made.status_code, 200)
        phone = next(
            c for c in self.service.credentials.records() if c["name"] == "Phone"
        )
        secret = made.text.split('aria-label="Credential secret" type="text" value="')[
            1
        ].split('"')[0]
        self.assertEqual(
            self.service.credentials.check(secret, ("token",)),
            CredentialRecord(phone["id"], "token", ("timeline:read",)),
        )
        self.assertNotIn(secret, self.client.get("/credentials").text)
        refused = self.client.post(
            "/credentials", data={"name": "Phone", "expires_days": "soon"}
        )
        self.assertEqual(refused.status_code, 400)
        revoked = self.client.post(f"/credentials/{phone['id']}/revoke")
        self.assertEqual(revoked.headers["Location"], "/credentials")
        self.assertIsNone(self.service.credentials.check(secret, ("token",)))

    def test_revoking_the_own_session_logs_out(self):
        session = next(
            c for c in self.service.credentials.records() if c["kind"] == "session"
        )
        revoked = self.client.post(f"/credentials/{session['id']}/revoke")
        self.assertEqual(revoked.headers["Location"], "/login")
        self.assertEqual(self.client.get("/credentials").status_code, 303)

    def test_a_timeline_reader_cannot_open_the_page(self):
        made = self.service.credentials.create("Phone", ["timeline:read"])
        reader = TestClient(
            admin_app(self.service, ADMIN), base_url="https://miroir.example"
        )
        self.assertEqual(
            reader.get("/credentials", headers=bearer(made["secret"])).status_code,
            403,
        )

    def test_the_cli_lists_creates_and_revokes(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        from src.cli.main import main

        def run(*argv):
            out, err = StringIO(), StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(
                    [
                        "--config",
                        str(self.config),
                        "credentials",
                        "--metadata",
                        str(self.store.engine.url),
                        *argv,
                    ]
                )
            return code, out.getvalue(), err.getvalue()

        code, out, _ = run(
            "create", "--name", "Scraper", "--permission", "metrics:read"
        )
        self.assertEqual(code, 0)
        made = json.loads(out)
        self.assertEqual(made["permissions"], ["metrics:read"])
        self.assertTrue(made["secret"].startswith("miroir_tok_"))
        code, out, _ = run("list")
        self.assertEqual(code, 0)
        self.assertIn(made["id"], out)
        self.assertNotIn(made["secret"], out)
        code, _, err = run("create", "--name", "Bad", "--permission", "deliver:screen")
        self.assertEqual(code, 1)
        self.assertIn("connection's page", err)
        code, _, err = run(
            "create", "--name", "Bad", "--permission", "admin", "--expires-days", "0"
        )
        self.assertEqual(code, 1)
        self.assertEqual(run("revoke", made["id"])[0], 0)
        self.assertIsNone(self.service.credentials.check(made["secret"], ("token",)))
        self.assertEqual(run("revoke", "0123456789abcdef")[0], 1)
