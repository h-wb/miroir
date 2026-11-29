"""HTTP API and web interface over the shared services.

Executions run in-process (InlineExecutor) against temporary DuckDB and SQLite
files, except one test that drives the real subprocess executor. HTTP calls to
ListenBrainz are intercepted.
"""

import gzip
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import dlt
import requests
from fastapi.testclient import TestClient

from src.cli.compose import web_app
from src.control.config import load_miroir
from src.control.operations import MetadataStore, OrchestratorUnavailable
from src.control.runner import execute_operation
from src.control.service import InlineExecutor, MiroirService, SubprocessExecutor
from src.kernel.errors import OperationError
from src.web.app import create_app
from src.web.shell import SESSION_COOKIE
from tests.test_artifacts import export
from tests.test_browser_history_batch import FORMAT, batch, compress, record, snapshot
from tests.test_miroir import example
from tests.test_operations import listens_response

TOKEN = "test-token-0123456789"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


class WebFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        config = example()
        config["links"] = {
            "prefect_ui": "https://prefect.example",
            "metabase": "https://metabase.example/",
        }
        config["connections"][1]["dashboards"] = {"Health": 24}
        self.config_path = self.root / "miroir.json"
        self.config_path.write_text(json.dumps(config, indent=2))
        self.store = MetadataStore(f"sqlite:///{self.root / 'meta.sqlite'}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.executed = []
        self.transform = None
        self.service = MiroirService(
            self.config_path,
            self.store,
            self.root / "artifacts",
            InlineExecutor(self.execute),
        )
        retries = patch.dict(os.environ, {"RUNTIME__REQUEST_MAX_ATTEMPTS": "1"})
        retries.start()
        self.addCleanup(retries.stop)
        http = patch.object(requests.Session, "send", listens_response)
        http.start()
        self.addCleanup(http.stop)
        # What `serve` serves: the shell with the admin part and the viewer.
        self.client = TestClient(web_app(self.service, TOKEN, max_upload_bytes=4096))

    def execute(self, operation_id):
        self.executed.append(operation_id)
        return execute_operation(
            load_miroir(self.config_path),
            operation_id,
            store=self.store,
            destination=dlt.destinations.duckdb(
                credentials=str(self.root / "w.duckdb")
            ),
            resolve_credentials=lambda c: (
                {"access_token": "fake"} if c.config.credentials else {}
            ),
            pipelines_dir=str(self.root / "state"),
            transform=self.transform,
        )

    def login(self):
        response = self.client.post(
            "/login", data={"token": TOKEN}, follow_redirects=False
        )
        self.assertEqual(response.status_code, 303)
        return response


class WebTests(WebFixture):
    def test_cookie_post_with_a_hidden_origin_needs_a_same_origin_fetch_site(self):
        self.login()

        def enable(**headers):
            return self.client.post(
                "/connections/health/setup",
                data={"method": "webhook"},
                headers=headers,
                follow_redirects=False,
            )

        # Another site, or an origin the browser hid without vouching for it.
        for headers in (
            {"Origin": "https://elsewhere.example"},
            {"Origin": "null"},
            {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
            {"Origin": "null", "Sec-Fetch-Site": "same-site"},
        ):
            refused = enable(**headers)
            self.assertEqual(refused.status_code, 303, headers)
            self.assertEqual(refused.headers["location"], "/login", headers)
        self.assertFalse(
            self.service.connection_settings("health")["connection"]["delivery"][
                "enabled"
            ]
        )

        # The setup page's own form, as Firefox sends it.
        shown = enable(**{"Origin": "null", "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(shown.status_code, 200)
        self.assertEqual(shown.headers["referrer-policy"], "same-origin")
        self.assertTrue(
            self.service.connection_settings("health")["connection"]["delivery"][
                "enabled"
            ]
        )

    def test_analysis_rebuild_and_settings_have_independent_history(self):
        url = "/api/analyses/health/models"
        self.assertEqual(self.client.post(url, headers=BEARER).status_code, 400)
        self.client.post(
            "/api/connections/health/artifacts?role=ongoing&import=true",
            content=json.dumps(export(("2026-06-05", 1))),
            headers=BEARER,
        )
        loaded = self.service.connection("health")
        ingested = loaded["status"]["last_ingestion_success"]
        plans = []
        self.service.executor = InlineExecutor(
            lambda op: execute_operation(
                load_miroir(self.config_path),
                op,
                store=self.store,
                destination="unused",
                resolve_credentials=lambda c: self.fail(
                    "Rebuild tried to resolve source credentials"
                ),
                transform=plans.append,
            )
        )
        self.assertEqual(self.client.post(url, headers=BEARER).status_code, 202)
        detail = self.service.connection("health")
        self.assertEqual(self.service.analysis("health")["status"]["state"], "current")
        self.assertEqual(detail["operations"][0]["kind"], "models")
        self.assertEqual(detail["status"]["last_ingestion_success"], ingested)
        self.assertEqual(len(plans), 1)
        config = self.client.get("/api/config", headers=BEARER).json()
        revision = config["file_revision"]
        response = self.client.put(
            "/api/analyses/health",
            headers={**BEARER, "If-Match": revision},
            json={"timezone": "America/Toronto"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.service.analysis("health")["status"]["state"], "stale")
        self.assertEqual(self.service.connection("health")["configuration"], "applied")
        self.assertEqual(
            self.client.put(
                "/api/analyses/health",
                headers={**BEARER, "If-Match": revision},
                json={"timezone": "UTC"},
            ).status_code,
            409,
        )
        original = json.loads(config["text"])
        current = json.loads(self.config_path.read_text())
        self.assertEqual(current["connections"][0], original["connections"][0])
        self.assertEqual(
            current["connections"][1]["settings"],
            original["connections"][1]["settings"],
        )
        self.login()
        page = self.client.get("/analyses/health")
        self.assertIn("Rebuild analysis", page.text)
        self.assertIn("daily_summary", page.text)
        self.assertIn("Open Health", page.text)
        self.assertIn("Inputs and settings", page.text)
        # A rebuild from scratch, from the page and the API, reaches the plan.
        self.assertIn("Rebuild from scratch", page.text)
        self.client.post("/analyses/health/models")
        self.client.post("/analyses/health/models", data={"full_refresh": "true"})
        self.client.post(url + "?full_refresh=true", headers=BEARER)
        self.assertEqual([p.full_refresh for p in plans[1:]], [False, True, True])

    def test_everything_but_login_requires_the_token(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.get("/api/overview").status_code, 401)
        bad = {"Authorization": "Bearer wrong-token-0000000"}
        self.assertEqual(self.client.get("/api/overview", headers=bad).status_code, 401)
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(
            (response.status_code, response.headers["location"]), (303, "/login")
        )
        self.assertEqual(
            self.client.post("/login", data={"token": "nope"}).status_code, 401
        )
        self.assertEqual(
            self.client.get("/api/overview", headers=BEARER).status_code, 200
        )

    def test_session_cookie_is_not_the_token_and_blocks_cross_origin_posts(self):
        cookie = self.login().cookies[SESSION_COOKIE]
        self.assertNotIn(TOKEN, cookie)
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("music", page.text)
        self.assertIn("https://metabase.example/dashboard/24", page.text)
        response = self.client.post(
            "/connections/music/sync",
            headers={"Origin": "https://evil.example"},
            follow_redirects=False,
        )
        self.assertEqual(response.headers["location"], "/login")
        self.assertEqual(self.executed, [])

    def test_phone_push_stores_and_imports_once(self):
        body = json.dumps(export(("2026-06-05", 1)))
        url = (
            "/api/connections/health/artifacts?role=ongoing&import=true&name=auto.json"
        )
        first = self.client.post(url, content=body, headers=BEARER)
        self.assertEqual(first.status_code, 201)
        again = self.client.post(url, content=body, headers=BEARER)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["already_imported"], first.json()["operation_id"])
        detail = self.client.get("/api/connections/health", headers=BEARER).json()
        self.assertEqual(detail["status"]["last_attempt"]["ingestion"], "succeeded")
        self.assertEqual(detail["artifacts"][0]["original_name"], "auto.json")
        # This local DuckDB executor has no Postgres/dbt transform configured.
        self.assertEqual(self.service.analysis("health")["status"]["state"], "stale")
        self.assertEqual(detail["operations"][0]["artifact_name"], "auto.json")
        self.assertEqual(len(self.executed), 1)

    def delivery_headers(self, connection="health"):
        response = self.client.post(
            f"/api/connections/{connection}/delivery-token", headers=BEARER
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers["cache-control"], "no-store")
        return {"Authorization": "Bearer " + response.json()["token"]}

    def test_file_connection_needs_no_folder_and_imports_browser_upload(self):
        created = self.client.post(
            "/api/connections",
            headers=BEARER,
            json={
                "integration": "apple_health",
                "id": "new_health",
                "settings": {"cutoff": "2026-06-04"},
            },
        )
        self.assertEqual(created.status_code, 201)
        self.assertTrue(created.json()["check"]["ok"])
        self.assertIn("Ready to receive", created.json()["check"]["message"])
        self.login()
        page = self.client.get("/connections/new?integration=apple_health")
        self.assertIn("Advanced delivery methods", page.text)
        self.assertNotIn('name="setting.data_dir" required', page.text)
        page = self.client.get("/connections/new?integration=listenbrainz")
        self.assertIn('name="setting.username" required', page.text)
        page = self.client.get("/connections/new_health")
        self.assertNotIn("Scan folder", page.text)
        self.assertIn("Waiting for the first export", page.text)
        self.assertIn("/connections/new_health/settings#delivery", page.text)
        response = self.client.post(
            "/connections/new_health/upload",
            files={"file": ("export.json", json.dumps(export(("2026-06-05", 1))))},
            data={"option.role": "ongoing", "import_now": "true"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Last export received", response.text)
        detail = self.service.connection("new_health")
        self.assertEqual(detail["status"]["last_attempt"]["ingestion"], "succeeded")
        self.assertFalse(detail["can_sync"])
        response = self.client.post("/api/connections/new_health/sync", headers=BEARER)
        self.assertEqual(response.status_code, 400)
        self.assertIn("Nothing to sync", response.json()["error"])

    def test_receive_selects_browser_batch_format_and_defaults_to_snapshot(self):
        created = self.client.post(
            "/api/connections",
            headers=BEARER,
            json={"integration": "browser_history", "id": "browser", "settings": {}},
        )
        self.assertEqual(created.status_code, 201)
        headers = self.delivery_headers("browser")
        url = "/api/connections/browser/receive"
        content = compress(
            batch(record("moz_places", id=3, url="https://example.org/three"))
        )
        response = self.client.post(
            url + "?format=unknown", content=content, headers=headers
        )
        upload = self.client.post(
            "/api/connections/browser/artifacts?format=unknown",
            content=content,
            headers=BEARER,
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), upload.json())
        self.assertEqual(self.service.artifacts("browser"), [])
        self.assertFalse(any(p.is_file() for p in (self.root / "artifacts").rglob("*")))

        response = self.client.post(url, content=content, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("SQLite snapshot", response.json()["error"])
        response = self.client.post(
            url + "?format=" + FORMAT, content=content, headers=headers
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.service.artifacts("browser")[0]["input_format"], FORMAT)
        self.assertEqual(
            self.service.connection("browser")["status"]["last_attempt"]["ingestion"],
            "succeeded",
        )
        sqlite_path = snapshot(self.root / "places.sqlite")
        response = self.client.post(
            url, content=gzip.compress(sqlite_path.read_bytes()), headers=headers
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            {a["input_format"] for a in self.service.artifacts("browser")},
            {FORMAT, "firefox_places_snapshot"},
        )

    def test_receive_token_is_scoped_and_imports_duplicate_once(self):
        headers = self.delivery_headers()
        url = "/api/connections/health/receive"
        body = json.dumps(export(("2026-06-05", 1)))
        first = self.client.post(url, content=body, headers=headers)
        self.assertEqual(first.status_code, 201)
        initial_receipt = self.service.artifacts("health")[0]
        # Receive-only tokens cannot request historical/replay behavior.
        again = self.client.post(
            url + "?role=historical&replay=true&import=false",
            content=body,
            headers=headers,
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["already_imported"], first.json()["operation_id"])
        self.assertEqual(
            self.service.artifacts("health")[0]["options"], {"role": "ongoing"}
        )
        latest_receipt = self.service.artifacts("health")[0]
        self.assertEqual(initial_receipt["received_at"], latest_receipt["received_at"])
        self.assertLess(
            initial_receipt["last_received_at"], latest_receipt["last_received_at"]
        )
        self.assertEqual(
            self.service.connection("health")["delivery"]["last_received_at"],
            latest_receipt["last_received_at"],
        )
        self.assertEqual(set(first.json()), {"artifact_id", "new", "operation_id"})
        self.assertEqual(len(self.executed), 1)
        detail = self.service.connection("health")
        self.assertEqual(detail["operations"][0]["origin"], "webhook")
        self.assertEqual(detail["status"]["last_attempt"]["ingestion"], "succeeded")
        self.service.create_connection(
            "apple_health", "other", {"cutoff": "2026-06-04"}, {}
        )
        for other_url in (
            "/api/connections/other/receive",
            "/api/connections/music/receive",
            "/api/connections/missing/receive",
        ):
            self.assertEqual(
                self.client.post(other_url, content=body, headers=headers).status_code,
                403,
            )
        for method, path in (
            ("get", "/api/overview"),
            ("get", "/api/config"),
            ("get", "/api/connections/health"),
            ("post", "/api/connections/health/sync"),
            ("post", "/api/connections/health/delivery-token"),
            ("delete", "/api/connections/health/delivery-token"),
            ("post", "/api/connections/health/artifacts?role=historical"),
            ("get", url),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(
                    getattr(self.client, method)(path, headers=headers).status_code,
                    405 if method == "get" and path == url else 403,
                )

    def test_delivery_token_rotation_revocation_removal_and_restart(self):
        old = self.delivery_headers()
        new = self.delivery_headers()
        token = new["Authorization"][7:]
        self.assertIsNone(
            self.service.credentials.check(old["Authorization"][7:], ("delivery",))
        )
        self.assertEqual(
            self.service.credentials.check(token, ("delivery",)).permissions,
            ("deliver:health",),
        )
        self.assertNotIn(token, json.dumps(self.service.connection("health")))
        self.assertNotIn(token, self.config_path.read_text())
        self.assertNotIn(token.encode(), (self.root / "meta.sqlite").read_bytes())
        self.assertEqual(
            self.store.delivery_token("personal", "health")["secret_hash"],
            hashlib.sha256(token.encode()).hexdigest(),
        )
        restarted = MetadataStore(f"sqlite:///{self.root / 'meta.sqlite'}")
        self.addCleanup(restarted.engine.dispose)
        restarted.migrate()
        service = MiroirService(
            self.config_path,
            restarted,
            self.root / "artifacts",
            InlineExecutor(self.execute),
        )
        self.assertEqual(
            service.credentials.check(token, ("delivery",)).permissions,
            ("deliver:health",),
        )
        self.assertEqual(
            self.client.delete(
                "/api/connections/health/delivery-token", headers=BEARER
            ).status_code,
            204,
        )
        self.assertIsNone(service.credentials.check(token, ("delivery",)))
        headers = self.delivery_headers()
        self.service.remove_connection("health")
        self.service.create_connection(
            "apple_health", "health", {"cutoff": "2026-06-04"}, {}
        )
        self.assertIsNone(
            service.credentials.check(headers["Authorization"][7:], ("delivery",))
        )

    def test_delivery_refuses_a_matching_token_for_a_fetch_only_connection(self):
        token = "synthetic-migrated-fetch-token"
        self.store.set_delivery_token(
            "personal", "music", hashlib.sha256(token.encode()).hexdigest()
        )
        for suffix in ("receive", "report", "media/uploads", "media/confirm"):
            with self.subTest(suffix=suffix):
                response = self.client.post(
                    f"/api/connections/music/{suffix}",
                    headers={"Authorization": f"Bearer {token}"},
                    content=b"invalid body",
                )
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})

    def test_receive_acknowledges_queued_import_and_scanner_stays_optional(self):
        headers = self.delivery_headers()
        self.service.executor = type("Hold", (), {"submit": lambda self, op: None})()
        response = self.client.post(
            "/api/connections/health/receive",
            headers=headers,
            content=json.dumps(export(("2026-06-05", 1))),
        )
        self.assertEqual(response.status_code, 201)
        operation = self.store.get_operation(response.json()["operation_id"])
        self.assertEqual(operation.kind, "import")
        self.assertEqual(operation.origin, "webhook")
        self.assertEqual(self.store.attempts(operation.id), [])
        self.assertIsNotNone(
            self.service.connection("health")["delivery"]["last_received_at"]
        )
        # A pre-021 data_dir setting is read as a watched folder.
        self.service.create_connection(
            "apple_health",
            "folder_health",
            {"data_dir": str(self.root), "cutoff": "2026-06-04"},
            {},
        )
        self.assertTrue(self.service.connection("folder_health")["can_sync"])
        self.assertIn(
            "Watched folder is readable",
            self.service.check_connection("folder_health")["message"],
        )
        response = self.client.post(
            "/api/connections/folder_health/sync", headers=BEARER
        )
        self.assertEqual(response.status_code, 202)

    def test_unavailable_execution_is_503_and_a_resent_export_imports(self):
        headers = self.delivery_headers()
        url = "/api/connections/health/receive"
        body = json.dumps(export(("2026-06-05", 1)))
        working = self.service.executor
        self.service.executor = Mock()
        self.service.executor.submit.side_effect = OrchestratorUnavailable(
            "Execution is unavailable; try again."
        )
        refused = self.client.post(url, content=body, headers=headers)
        self.assertEqual(refused.status_code, 503)
        self.assertIn("try again", refused.json()["error"])
        self.assertEqual(len(self.service.artifacts("health")), 1)
        self.service.executor = working
        resent = self.client.post(url, content=body, headers=headers)
        self.assertEqual(resent.status_code, 200)
        self.assertFalse(resent.json()["new"])
        imported = self.store.attempts(resent.json()["operation_id"])
        self.assertEqual(imported[0]["ingestion"], "succeeded")
        # Preparing execution wraps the adapter's error; it is still retryable.
        self.service.orchestrator = Mock()
        self.service.orchestrator.plan.side_effect = OrchestratorUnavailable(
            "Execution is unavailable; try again."
        )
        self.assertEqual(
            self.client.post("/api/connections/music/sync", headers=BEARER).status_code,
            503,
        )
        self.login()
        page = self.client.post("/connections/music/sync")
        self.assertEqual(page.status_code, 503)
        self.assertIn("Your connection is saved", page.text)
        setup = self.client.post("/connections/health/setup", data={"method": "upload"})
        self.assertEqual(setup.status_code, 503)

    def test_receive_rejects_bad_auth_invalid_json_and_oversized_files(self):
        url = "/api/connections/health/receive"
        for headers in ({}, BEARER, {"Authorization": "Bearer wrong"}):
            self.assertEqual(
                self.client.post(url, content=b"x" * 5000, headers=headers).status_code,
                403 if headers == BEARER else 401,
            )
        self.assertFalse((self.root / "artifacts").exists())
        headers = self.delivery_headers()
        self.assertEqual(
            self.client.post(url, content=b"{}", headers=headers).status_code, 400
        )
        self.assertEqual(
            self.client.post(url, content=b"x" * 5000, headers=headers).status_code, 413
        )
        self.assertEqual(self.service.artifacts("health"), [])
        self.assertEqual(list((self.root / "artifacts").rglob(".upload-*")), [])
        self.assertEqual(
            self.client.post(
                "/api/connections/music/delivery-token", headers=BEARER
            ).status_code,
            400,
        )

    def test_delivery_token_form_shows_token_only_once_and_checks_origin(self):
        import re
        from html import unescape

        self.login()
        url = "/connections/health/delivery-token"
        refused = self.client.post(
            url, headers={"Origin": "https://evil.example"}, follow_redirects=False
        )
        self.assertEqual(refused.headers["location"], "/login")
        response = self.client.post(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        token = unescape(re.search(r'value="Bearer ([^"]+)"', response.text)[1])
        self.assertEqual(
            self.service.credentials.check(token, ("delivery",)).permissions,
            ("deliver:health",),
        )
        page = self.client.get("/connections/health/settings")
        self.assertNotIn(token, page.text)
        self.assertIn("Delivery token active", page.text)
        response = self.client.post(url + "/revoke")
        self.assertEqual(response.status_code, 200)
        self.assertIn("token revoked", response.text)
        self.assertIsNone(self.service.credentials.check(token, ("delivery",)))

    def test_bad_uploads_are_rejected_and_not_kept(self):
        url = "/api/connections/health/artifacts?role=ongoing"
        self.assertEqual(
            self.client.post(url, content=b"{}", headers=BEARER).status_code, 400
        )
        self.assertEqual(
            self.client.post(url, content=b"x" * 5000, headers=BEARER).status_code, 413
        )
        bad_role = "/api/connections/health/artifacts?role=other"
        body = json.dumps(export(("2026-06-05", 1)))
        self.assertEqual(
            self.client.post(bad_role, content=body, headers=BEARER).status_code, 400
        )
        no_files = "/api/connections/music/artifacts?role=ongoing"
        self.assertEqual(
            self.client.post(no_files, content=body, headers=BEARER).status_code, 400
        )
        stored = [p for p in (self.root / "artifacts").rglob("*") if p.is_file()]
        self.assertEqual(stored, [])

    def test_an_oversized_form_upload_is_refused_before_it_is_parsed(self):
        self.login()
        with patch("starlette.requests.Request.form") as parse:
            response = self.client.post(
                "/connections/health/upload",
                files={"file": ("big.json", b"x" * (4096 + 1024 * 1024 + 1))},
            )
        self.assertEqual(response.status_code, 413)
        parse.assert_not_called()
        self.assertEqual(self.service.artifacts("health"), [])

    def test_form_upload_escapes_file_names_and_offers_replay(self):
        self.login()
        response = self.client.post(
            "/connections/health/upload",
            files={
                "file": (
                    "<script>x</script>.json",
                    json.dumps(export(("2026-06-05", 1))),
                )
            },
            data={"option.role": "ongoing", "import_now": "true"},
            follow_redirects=False,
        )
        self.assertEqual(
            response.headers["location"], "/connections/health?notice=import_requested"
        )
        page = self.client.get(response.headers["location"])
        self.assertNotIn("<script>x</script>", page.text)
        self.assertIn("&lt;script&gt;", page.text)
        self.assertIn("Import requested.", page.text)
        artifact = self.service.artifacts("health")[0]["id"]
        replay = self.client.post(
            f"/connections/health/artifacts/{artifact}/import",
            data={"replay": "true"},
            follow_redirects=False,
        )
        self.assertIn("import_requested", replay.headers["location"])
        again = self.client.post(
            f"/connections/health/artifacts/{artifact}/import", follow_redirects=False
        )
        self.assertIn("already_imported", again.headers["location"])

    def test_sync_then_saved_vs_applied_and_queued_requests_are_blocked(self):
        self.login()
        self.client.post("/connections/music/sync")
        music = self.client.get("/api/connections/music", headers=BEARER).json()
        self.assertEqual(music["status"]["last_attempt"]["ingestion"], "succeeded")
        self.assertEqual(music["configuration"], "applied")

        # Queue a request without running it, then edit that connection.
        self.service.executor = type("Hold", (), {"submit": lambda self, op: None})()
        queued = self.service.request_sync("music")
        config = json.loads(self.config_path.read_text())
        config["connections"][0]["settings"]["start_date"] = "2021-01-01T00:00:00Z"
        current = self.client.get("/api/config", headers=BEARER).json()
        saved = self.client.put(
            "/api/config",
            content=json.dumps(config),
            headers={**BEARER, "If-Match": current["file_revision"]},
        )
        self.assertEqual(saved.status_code, 200)
        music = self.client.get("/api/connections/music", headers=BEARER).json()
        self.assertEqual(music["configuration"], "saved_not_applied")
        health = self.client.get("/api/connections/health", headers=BEARER).json()
        self.assertEqual(health["configuration"], "never_run")
        with self.assertRaises(OperationError):
            self.execute(queued)
        self.assertEqual(self.store.attempts(queued)[0]["ingestion"], "blocked")

    def test_malformed_request_bodies_are_readable_400s(self):
        original = self.config_path.read_text()
        revision = self.client.get("/api/config", headers=BEARER).json()
        headers = {**BEARER, "If-Match": revision["file_revision"]}
        for method, url in (
            ("POST", "/api/analyses"),
            ("PUT", "/api/analyses/health"),
            ("POST", "/api/connections"),
            ("PUT", "/api/connections/health/settings"),
            ("PUT", "/api/connections/music/credentials/access_token"),
        ):
            for body in (b"{", b"\xff"):
                with self.subTest(url=url, body=body):
                    response = self.client.request(
                        method, url, content=body, headers=headers
                    )
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("JSON", response.json()["error"])
        response = self.client.put("/api/config", content=b"\xff", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("UTF-8", response.json()["error"])
        self.assertEqual(self.config_path.read_text(), original)

    def test_config_edits_detect_conflicts_and_reject_invalid_files(self):
        original = self.config_path.read_text()
        current = self.client.get("/api/config", headers=BEARER).json()
        stale = {**BEARER, "If-Match": "0" * 64}
        self.assertEqual(
            self.client.put("/api/config", content=original, headers=stale).status_code,
            409,
        )
        fresh = {**BEARER, "If-Match": current["file_revision"]}
        self.assertEqual(
            self.client.put("/api/config", content="{", headers=fresh).status_code, 400
        )
        self.assertEqual(self.config_path.read_text(), original)
        self.assertEqual(
            self.client.put(
                "/api/config", content=original, headers=BEARER
            ).status_code,
            400,
        )

        self.login()
        edited = original.replace('"example_user"', '"renamed_user"')
        self.config_path.write_text(original + "\n")  # someone else saved meanwhile
        response = self.client.post(
            "/config", data={"text": edited, "file_revision": current["file_revision"]}
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("changed since you loaded it", response.text)
        self.assertEqual(self.config_path.read_text(), original + "\n")

    def test_prefect_run_links_use_the_backend_run(self):
        from src.control.runner import run_connection

        miroir = load_miroir(self.config_path)
        run_connection(
            miroir,
            "music",
            store=self.store,
            origin="prefect",
            backend_run_id="abc-123",
            destination=dlt.destinations.duckdb(
                credentials=str(self.root / "w.duckdb")
            ),
            resolve_credentials=lambda c: {"access_token": "fake"},
            pipelines_dir=str(self.root / "state"),
        )
        last = self.client.get("/api/overview", headers=BEARER).json()["connections"][0]
        self.assertEqual(
            last["status"]["last_attempt"]["run_url"],
            "https://prefect.example/runs/flow-run/abc-123",
        )


class SubprocessExecutorTests(unittest.TestCase):
    def test_server_executor_runs_the_cli_entry_point(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = example()
            (root / "health").mkdir()
            (root / "health" / "e.json").write_text(
                json.dumps(export(("2026-06-05", 1)))
            )
            config["connections"][1]["settings"]["data_dir"] = str(root / "health")
            path = root / "miroir.json"
            path.write_text(json.dumps(config))
            metadata = f"sqlite:///{root / 'meta.sqlite'}"
            store = MetadataStore(metadata)
            self.addCleanup(store.engine.dispose)
            store.migrate()
            executor = SubprocessExecutor(
                [
                    "--config",
                    str(path),
                    "execute",
                    "--duckdb",
                    str(root / "w.duckdb"),
                    "--metadata",
                    metadata,
                ]
            )
            service = MiroirService(path, store, root / "artifacts", executor)
            operation = service.request_sync("health")
            self.assertEqual(executor.children[0].wait(timeout=120), 0)
            attempts = store.attempts(operation)
            self.assertEqual([a["ingestion"] for a in attempts], ["succeeded"])

    def test_serve_gives_the_executor_the_metadata_file_it_opened(self):
        import contextlib
        import io

        from src.cli.main import main

        served = []
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "miroir.json").write_text(json.dumps(example()))
            os.chdir(root)  # the child runs elsewhere (the repository)
            try:
                with (
                    patch.dict(os.environ, {"MIROIR_API_TOKEN": TOKEN}),
                    patch("uvicorn.run"),
                    patch(
                        "src.cli.compose.web_app", lambda s, t, **_: served.append(s)
                    ),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    code = main(
                        [
                            "--config",
                            "miroir.json",
                            "serve",
                            "--duckdb",
                            "w.duckdb",
                            "--metadata",
                            "sqlite:///.miroir/metadata.sqlite",
                        ]
                    )
            finally:
                os.chdir(cwd)
        self.assertEqual(code, 0)
        arguments = served[0].executor.arguments
        self.assertEqual(
            arguments[arguments.index("--metadata") + 1],
            f"sqlite:///{root / '.miroir' / 'metadata.sqlite'}",
        )

    def test_serve_refuses_the_admin_token_as_metrics_token(self):
        import contextlib
        import io

        from src.cli.main import main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "miroir.json").write_text(json.dumps(example()))
            errors = io.StringIO()
            with (
                patch.dict(
                    os.environ,
                    {"MIROIR_API_TOKEN": TOKEN, "MIROIR_METRICS_TOKEN": TOKEN},
                ),
                patch("uvicorn.run") as run,
                contextlib.redirect_stderr(errors),
            ):
                code = main(
                    [
                        "--config",
                        str(root / "miroir.json"),
                        "serve",
                        "--duckdb",
                        str(root / "w.duckdb"),
                        "--metadata",
                        f"sqlite:///{root / 'metadata.sqlite'}",
                    ]
                )
        self.assertEqual(code, 2)
        run.assert_not_called()
        self.assertIn("MIROIR_METRICS_TOKEN", errors.getvalue())
        self.assertIn("MIROIR_API_TOKEN", errors.getvalue())
        self.assertNotIn(TOKEN, errors.getvalue())
        with self.assertRaises(ValueError) as caught:
            create_app(Mock(), TOKEN, metrics_token=TOKEN)
        self.assertNotIn(TOKEN, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
