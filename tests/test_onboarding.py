"""First-data setup, editable settings, and delivery/source separation."""

import copy
import json
import re
from dataclasses import replace
from unittest.mock import Mock, patch

from src.integrations.registry import INTEGRATIONS
from src.kernel.errors import OperationError
from tests.test_artifacts import export
from tests.test_web import BEARER, WebFixture


class OnboardingTests(WebFixture):
    def setUp(self):
        super().setUp()
        self.login()

    def add_form(self, method, connection_id="new_health", extra=None):
        return self.client.post(
            "/connections/new",
            data={
                "integration": "apple_health",
                "id": connection_id,
                "method": method,
                "setting.cutoff": "2026-06-04",
                **(extra or {}),
            },
            follow_redirects=False,
        )

    def test_resource_choices_create_edit_validate_and_detect_conflicts(self):
        from cryptography.fernet import Fernet

        from src.control.secrets import SecretBox, SecretStore

        self.service.secrets = SecretStore(
            self.store, SecretBox.from_keys(Fernet.generate_key().decode())
        )
        form = self.client.get("/connections/new?integration=github")
        self.assertIn("Data to mirror", form.text)
        self.assertIn('value="commits" checked', form.text)
        self.assertIn("Initial sync can be slow", form.text)
        original = self.config_path.read_bytes()
        data = {
            "integration": "github",
            "id": "code",
            "method": "api",
            "setting.username": "octo-cat",
            "credential.access_token": "fake",
            "resources_present": "true",
        }
        empty = self.client.post("/connections/new", data=data)
        self.assertEqual(empty.status_code, 400)
        self.assertNotIn('value="commits" checked', empty.text)
        self.assertEqual(self.config_path.read_bytes(), original)
        self.assertEqual(self.store.secret_metadata("personal", "code"), {})
        with patch.object(self.service, "check_connection", return_value={}):
            created = self.client.post(
                "/connections/new",
                data={**data, "resources": ["commits", "stars"]},
                follow_redirects=False,
            )
        self.assertEqual(created.status_code, 303)
        raw, _ = self.service._raw_config()
        target = next(c for c in raw["connections"] if c["id"] == "code")
        target["schedule"] = {"cron": "0 0 * * *", "timezone": "UTC"}
        target["binding"] = {"pipeline_name": "github", "dataset_name": "github_data"}
        self.config_path.write_text(json.dumps(raw))
        original, revision = self.service._raw_config()
        old_revision = self.service._connection(self.service.miroir(), "code").revision
        settings = self.client.get("/connections/code/settings")
        self.assertIn('value="commits" checked', settings.text)
        self.assertNotIn('value="repos" checked', settings.text)
        self.assertIn("Analyses may still read previously stored data", settings.text)
        saved = self.client.post(
            "/connections/code/resources",
            data={"file_revision": revision, "resources": ["stars"]},
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 303)
        expected = copy.deepcopy(original)
        next(c for c in expected["connections"] if c["id"] == "code")["resources"] = [
            "stars"
        ]
        self.assertEqual(json.loads(self.config_path.read_text()), expected)
        self.assertNotEqual(
            self.service._connection(self.service.miroir(), "code").revision,
            old_revision,
        )
        stale = self.client.post(
            "/connections/code/resources",
            data={"file_revision": revision, "resources": ["repos"]},
        )
        self.assertEqual(stale.status_code, 409)
        revision = self.service.connection_settings("code")["file_revision"]
        for selection in ([], ["unknown"], ["repos", "repos"], "repos", False):
            response = self.client.put(
                "/api/connections/code/resources",
                headers={**BEARER, "If-Match": revision},
                json={"resources": selection},
            )
            self.assertEqual(response.status_code, 400, selection)
            self.assertEqual(json.loads(self.config_path.read_text()), expected)
        self.assertEqual(
            self.client.put(
                "/api/connections/code/resources",
                headers=BEARER,
                json={"resources": ["repos"]},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.put(
                "/api/connections/health/resources",
                headers={**BEARER, "If-Match": revision},
                json={"resources": ["metrics"]},
            ).status_code,
            400,
        )
        reset = self.client.put(
            "/api/connections/code/resources",
            headers={**BEARER, "If-Match": revision},
            json={"resources": None},
        )
        self.assertEqual(reset.status_code, 200)
        settings = self.client.get("/connections/code/settings")
        self.assertIn('value="repos" checked', settings.text)
        self.assertEqual(
            len(self.service.connection_settings("code")["selected_resources"]), 11
        )
        self.assertEqual(self.executed, [])
        self.assertNotIn(
            "Data to mirror", self.client.get("/connections/health/settings").text
        )

    def test_api_creation_accepts_resource_selection_and_omission_means_all(self):
        from cryptography.fernet import Fernet

        from src.control.secrets import SecretBox, SecretStore

        self.service.secrets = SecretStore(
            self.store, SecretBox.from_keys(Fernet.generate_key().decode())
        )
        with patch.object(self.service, "check_connection", return_value={}):
            before = self.config_path.read_bytes()
            for invalid in (False, "stars", [1], {"name": "stars"}):
                response = self.client.post(
                    "/api/connections",
                    headers=BEARER,
                    json={
                        "integration": "github",
                        "id": "invalid",
                        "settings": {"username": "octo-cat"},
                        "credentials": {"access_token": "fake"},
                        "resources": invalid,
                    },
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.config_path.read_bytes(), before)
                self.assertEqual(self.store.secret_metadata("personal", "invalid"), {})
            for connection_id, extra in (
                ("selected", {"resources": ["stars"]}),
                ("all_data", {}),
            ):
                created = self.client.post(
                    "/api/connections",
                    headers=BEARER,
                    json={
                        "integration": "github",
                        "id": connection_id,
                        "settings": {"username": "octo-cat"},
                        "credentials": {"access_token": "fake"},
                        **extra,
                    },
                )
                self.assertEqual(created.status_code, 201)
        self.assertEqual(
            self.service.connection_settings("selected")["selected_resources"],
            ["stars"],
        )
        self.assertEqual(
            len(self.service.connection_settings("all_data")["selected_resources"]), 11
        )

    def test_delivery_choice_filters_fields_and_validates_before_saving(self):
        choice = self.client.get("/connections/new?integration=apple_health")
        self.assertIn("How do you want to send data?", choice.text)
        self.assertIn("method=webhook", choice.text)
        self.assertIn("method=upload", choice.text)
        self.assertIn("Advanced delivery methods", choice.text)
        for method in ("upload", "webhook"):
            form = self.client.get(
                f"/connections/new?integration=apple_health&method={method}"
            )
            self.assertIn('name="setting.cutoff" required', form.text)
            self.assertNotIn('name="setting.data_dir"', form.text)
            self.assertNotIn('name="credential.', form.text)
        folder = self.client.get(
            "/connections/new?integration=apple_health&method=folder"
        )
        self.assertIn('name="folder.path" value="" required', folder.text)
        original = self.config_path.read_text()
        for method, extra in (
            ("folder", {}),
            ("webhook", {"folder.path": "/unwanted"}),
            ("wrong", {}),
        ):
            response = self.add_form(method, extra=extra)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.config_path.read_text(), original)
        self.assertEqual(
            self.client.get(
                "/connections/new?integration=listenbrainz&method=webhook"
            ).status_code,
            400,
        )

    def test_webhook_onboarding_receives_first_data_and_keeps_token_one_time(self):
        response = self.add_form("webhook")
        self.assertEqual(
            response.headers["location"], "/connections/new_health/setup?method=webhook"
        )
        setup = self.client.get(response.headers["location"])
        self.assertIn("Enable automatic delivery", setup.text)
        self.assertFalse(self.service.connection("new_health")["delivery"]["enabled"])
        enabled = self.client.post(
            "/connections/new_health/setup", data={"method": "webhook"}
        )
        self.assertEqual(enabled.status_code, 200)
        self.assertEqual(enabled.headers["cache-control"], "no-store")
        self.assertNotIn('http-equiv="refresh"', enabled.text)
        token = re.search(r'value="Bearer ([^"]+)"', enabled.text)[1]
        waiting = self.client.get("/connections/new_health/setup?method=webhook")
        self.assertNotIn(token, waiting.text)
        self.assertIn("Waiting for your first automatic export", waiting.text)
        self.assertIn('http-equiv="refresh"', waiting.text)
        # Retrying setup and viewing settings cannot silently replace a working token.
        self.client.post("/connections/new_health/setup", data={"method": "webhook"})
        self.assertEqual(
            self.service.credentials.check(token, ("delivery",)).permissions,
            ("deliver:new_health",),
        )
        settings = self.client.get("/connections/new_health/settings")
        self.assertIn("Delivery token active", settings.text)
        self.assertNotIn(token, settings.text)
        response = self.client.post(
            "/api/connections/new_health/receive",
            headers={"Authorization": f"Bearer {token}"},
            content=json.dumps(export(("2026-06-05", 1))),
        )
        self.assertEqual(response.status_code, 201)
        complete = self.client.get("/connections/new_health/setup?method=webhook")
        self.assertIn(
            "An automatic export was received and imported successfully", complete.text
        )
        self.assertNotIn('http-equiv="refresh"', complete.text)
        activity = self.client.get("/connections/new_health")
        self.assertIn("via webhook", activity.text)
        self.assertNotIn("Replace delivery token", activity.text)
        self.assertNotIn("Remove connection", activity.text)
        self.assertIn("Upload an export", activity.text)

    def test_manual_upload_does_not_claim_the_sender_has_connected(self):
        created = self.add_form("upload")
        setup = self.client.get(created.headers["location"])
        self.assertIn("Upload your first export", setup.text)
        self.assertNotIn("Enable automatic delivery", setup.text)
        response = self.client.post(
            "/connections/new_health/upload",
            files={"file": ("export.json", json.dumps(export(("2026-06-05", 1))))},
            data={"option.role": "ongoing", "import_now": "true"},
        )
        self.assertEqual(response.status_code, 200)
        self.client.post("/connections/new_health/setup", data={"method": "webhook"})
        waiting = self.client.get("/connections/new_health/setup?method=webhook")
        self.assertIn("Waiting for your first automatic export", waiting.text)
        self.assertNotIn("imported successfully", waiting.text)

    def test_setup_shows_success_when_the_import_also_builds_its_analysis(self):
        self.transform = lambda plan: None  # imports start child builds, as deployed
        created = self.add_form("upload")
        self.client.post(
            "/connections/new_health/upload",
            files={"file": ("export.json", json.dumps(export(("2026-06-05", 1))))},
            data={"option.role": "ongoing", "import_now": "true"},
        )
        latest = self.service.connection("new_health")["operations"][0]
        self.assertEqual(latest["kind"], "models")
        setup = self.client.get(created.headers["location"])
        self.assertIn("Your data was imported successfully", setup.text)
        self.assertNotIn('http-equiv="refresh"', setup.text)
        enabled = self.client.post(
            "/connections/new_health/setup", data={"method": "webhook"}
        )
        token = re.search(r'value="Bearer ([^"]+)"', enabled.text)[1]
        self.client.post(
            "/api/connections/new_health/receive",
            headers={"Authorization": f"Bearer {token}"},
            content=json.dumps(export(("2026-06-06", 2))),
        )
        complete = self.client.get("/connections/new_health/setup?method=webhook")
        self.assertIn(
            "An automatic export was received and imported successfully", complete.text
        )

    def test_boolean_settings_are_saved_as_booleans_and_shown_when_false(self):
        from cryptography.fernet import Fernet

        from src.control.secrets import SecretBox, SecretStore

        key = Fernet.generate_key().decode()
        self.service.secrets = SecretStore(self.store, SecretBox.from_keys(key))

        def saved():
            raw = json.loads(self.config_path.read_text())
            return next(c for c in raw["connections"] if c["id"] == "bikes")["settings"]

        form = self.client.get("/connections/new?integration=bikeshare")
        self.assertIn('<option value="true" selected>', form.text)
        created = self.client.post(
            "/connections/new",
            data={
                "integration": "bikeshare",
                "id": "bikes",
                "method": "api",
                "setting.verify_tls": "false",
                "credential.member_id": "1",
                "credential.authorization_token": "token",
            },
            follow_redirects=False,
        )
        self.assertEqual(created.status_code, 303)
        self.assertEqual(saved(), {"verify_tls": False})
        page = self.client.get("/connections/bikes/settings")
        self.assertIn('<option value="false" selected>', page.text)
        # Saving the page unchanged keeps false; switching it on stores a boolean.
        for value, expected in (("false", False), ("true", True)):
            revision = self.service.connection_settings("bikes")["file_revision"]
            response = self.client.post(
                "/connections/bikes/settings",
                data={"file_revision": revision, "setting.verify_tls": value},
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 303)
            self.assertEqual(saved(), {"verify_tls": expected})
        page = self.client.get("/connections/bikes/settings")
        self.assertIn('<option value="true" selected>', page.text)
        # No bundled integration has numeric settings yet; they follow the schema too.
        from src.web.connections import _typed

        self.assertEqual(_typed({"type": "integer"}, "0"), 0)
        self.assertEqual(_typed({"anyOf": [{"type": "number"}, {}]}, "1.5"), 1.5)
        self.assertEqual(_typed({"type": "integer"}, "True"), "True")

    def test_setup_failure_is_retryable_and_scopes_execution_to_one_connection(self):
        self.add_form("webhook")
        backend = Mock()
        backend.plan.side_effect = OperationError(
            "Execution is unavailable; try again."
        )
        self.service.orchestrator = backend
        response = self.client.post(
            "/connections/new_health/setup", data={"method": "webhook"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Your connection is saved", response.text)
        self.assertFalse(self.service.connection("new_health")["delivery"]["enabled"])
        self.assertEqual(len(self.service.miroir().connections), 3)
        own = {
            "action": "create",
            "connection_id": "new_health",
            "deployment": "personal-new_health",
        }
        backend.plan.side_effect = None
        backend.plan.return_value = [
            own,
            {
                "action": "update",
                "connection_id": "music",
                "deployment": "personal-music",
            },
            {"action": "delete", "deployment": "personal-removed"},
        ]
        response = self.client.post(
            "/connections/new_health/setup", data={"method": "webhook"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(backend.apply.call_args.args[1], [own])
        self.assertTrue(self.service.connection("new_health")["delivery"]["enabled"])

    def test_settings_edits_detect_conflicts_and_preserve_other_configuration(self):
        raw = json.loads(self.config_path.read_text())
        raw["connections"][1]["schedule"] = {"cron": "0 0 * * *", "timezone": "UTC"}
        raw["connections"][1]["binding"] = {
            "pipeline_name": "health_pipeline",
            "dataset_name": "health_dataset",
        }
        self.config_path.write_text(json.dumps(raw))
        original, _ = self.service._raw_config()
        view = self.service.connection_settings("health")
        response = self.client.post(
            "/connections/health/settings",
            data={
                "file_revision": view["file_revision"],
                "setting.cutoff": "2026-06-05",
            },
        )
        self.assertEqual(response.status_code, 200)
        raw = json.loads(self.config_path.read_text())
        expected = copy.deepcopy(original)
        expected["connections"][1]["settings"]["cutoff"] = "2026-06-05"
        self.assertEqual(raw, expected)
        stale = self.client.post(
            "/connections/health/settings",
            data={
                "file_revision": view["file_revision"],
                "setting.cutoff": "2026-06-06",
            },
        )
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(json.loads(self.config_path.read_text()), expected)
        revision = self.service.connection_settings("health")["file_revision"]
        invalid = self.client.put(
            "/api/connections/health/settings",
            headers={**BEARER, "If-Match": revision},
            json={"cutoff": "bad-date"},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(json.loads(self.config_path.read_text()), expected)
        # Folder settings can be added and removed without affecting other delivery.
        self.service.update_folder("health", str(self.root), revision)
        self.assertTrue(self.service.connection("health")["can_sync"])
        revision = self.service.connection_settings("health")["file_revision"]
        self.service.update_folder("health", None, revision)
        self.assertFalse(self.service.connection("health")["can_sync"])
        self.assertTrue(self.service.connection("health")["accepts_files"])

    def test_another_file_integration_uses_the_same_setup_and_settings_views(self):
        health = INTEGRATIONS["apple_health"]
        definition = replace(
            health,
            name="other_files",
            title="Other files",
            formats=(
                replace(
                    health.formats[0],
                    id="example_json",
                    label="Example JSON",
                    sender="Automatic delivery",
                    sender_instructions="Send JSON from your preferred client.",
                ),
            ),
        )
        registry = {**INTEGRATIONS, "other_files": definition}
        with (
            patch("src.integrations.registry.INTEGRATIONS", registry),
            patch("src.control.config.INTEGRATIONS", registry),
        ):
            self.service.create_connection(
                "other_files",
                "other",
                {"cutoff": "2026-06-04"},
                {},
                delivery_method="webhook",
            )
            enabled = self.client.post(
                "/connections/other/setup", data={"method": "webhook"}
            )
            self.assertEqual(enabled.status_code, 200)
            self.assertIn("Send JSON from your preferred client.", enabled.text)
            self.assertNotIn("Health Auto Export", enabled.text)
            activity = self.client.get("/connections/other")
            self.assertIn("Choose a Example JSON file", activity.text)
            self.assertNotIn("Health Auto Export", activity.text)
            self.assertEqual(
                self.client.get("/connections/other/settings").status_code, 200
            )


class FolderSettingsTests(WebFixture):
    def setUp(self):
        super().setUp()
        self.login()

    def save_folder(self, path):
        revision = self.service.connection_settings("health")["file_revision"]
        return self.client.post(
            "/connections/health/folder",
            data={"file_revision": revision, "folder.path": path},
            follow_redirects=False,
        )

    def test_shared_edit_aborts_on_errors_and_detects_changes_at_save(self):
        from src.control.config import ConfigurationConflict

        before = self.config_path.read_bytes()
        revision = self.service.connection_settings("health")["file_revision"]
        with (
            self.assertRaisesRegex(OperationError, "abort"),
            self.service._edit_connection("health", revision) as (target, _),
        ):
            target["settings"]["cutoff"] = "2026-01-01"
            raise OperationError("abort")
        self.assertEqual(self.config_path.read_bytes(), before)
        concurrent = before + b"\n"
        with (
            self.assertRaises(ConfigurationConflict),
            self.service._edit_connection("health", revision) as (target, _),
        ):
            target["settings"]["cutoff"] = "2026-01-01"
            self.config_path.write_bytes(concurrent)
        self.assertEqual(self.config_path.read_bytes(), concurrent)

    def test_folder_is_delivery_configuration_not_a_source_setting(self):
        page = self.client.get("/connections/health")
        # Format options render as choices on the upload form.
        self.assertIn('name="option.role"', page.text)
        self.assertEqual(self.save_folder(str(self.root)).status_code, 303)
        raw = json.loads(self.config_path.read_text())
        health = next(c for c in raw["connections"] if c["id"] == "health")
        self.assertEqual(health["folder"], {"path": str(self.root)})
        self.assertNotIn("data_dir", health["settings"])
        view = self.service.connection_settings("health")
        self.assertEqual(view["folder_values"]["pattern"], "*.json")
        self.assertTrue(self.service.connection("health")["can_sync"])
        self.assertEqual(self.save_folder("relative").status_code, 400)
        self.assertEqual(self.save_folder("").status_code, 303)
        raw = json.loads(self.config_path.read_text())
        health = next(c for c in raw["connections"] if c["id"] == "health")
        self.assertNotIn("folder", health)
