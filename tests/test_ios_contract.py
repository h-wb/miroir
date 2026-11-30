import base64
import json
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from tests.test_timeline_api import BEARER, TimelineApiFixture, path
from tests.test_timeline_conversations import (
    BEARER as CONVERSATIONS_BEARER,
)
from tests.test_timeline_conversations import (
    ConversationsFixture,
)

FIXTURES = (
    Path(__file__).resolve().parents[1] / "ios/MiroirKit/Tests/MiroirKitTests/Fixtures"
)
UPDATE = "MIROIR_UPDATE_CONTRACT=1 uv run --locked python -m unittest tests.test_ios_contract"


CURSORS = ("next", "before", "after")


def utc_cursors(answer):
    """Write each cursor's time in UTC. A cursor carries the time it pages from
    in the database session's zone, the host's, so the same page reads
    +01:00 on one machine and +00:00 on another. It is opaque to clients:
    only its bytes would differ."""
    if isinstance(answer, list):
        for item in answer:
            utc_cursors(item)
    elif isinstance(answer, dict):
        for key, value in answer.items():
            if key in CURSORS and isinstance(value, str):
                at, *rest = json.loads(base64.urlsafe_b64decode(value + "==="))
                if not isinstance(at, str):
                    continue  # a screen search pages by numbers, no time
                at = datetime.fromisoformat(at).astimezone(timezone.utc).isoformat()
                encoded = json.dumps([at, *rest], separators=(",", ":"))
                answer[key] = base64.urlsafe_b64encode(encoded.encode()).decode()
                answer[key] = answer[key].rstrip("=")
            else:
                utc_cursors(value)


class ContractAnswers:
    def record(self, name, response, status=200, normalize=None):
        self.assertEqual(response.status_code, status, response.text)
        answer = response.json()
        if normalize:
            normalize(answer)
        utc_cursors(answer)
        filename = f"{name}.json"
        self.assertNotIn(filename, self.answers)
        self.answers[filename] = (
            json.dumps(answer, sort_keys=True, indent=2) + "\n"
        ).encode()


class TimelineAnswers(ContractAnswers, TimelineApiFixture):
    def collect(self):
        with self.client() as client:
            client.base_url = "https://miroir.example"
            for name, endpoint in {
                "health": "health",
                "days": "days?from=2026-11-19&to=2026-11-21",
                "screen": "screen/2026-11-20",
                "frame": f"frames/{quote(path(0))}",
                "events": "events?from=2026-11-19&to=2026-11-21&source=screen,browser&limit=6",
            }.items():
                self.record(
                    name, client.get(f"/api/timeline/{endpoint}", headers=BEARER)
                )
            for kind in ("screen", "browser"):
                self.record(
                    f"search_{kind}",
                    client.post(
                        "/api/timeline/search",
                        headers=BEARER,
                        json={"kind": kind, "q": "invoice", "limit": 2},
                    ),
                )
            self.record("error", client.get("/api/timeline/days", headers=BEARER), 400)

            credential = client.post(
                "/api/credentials",
                headers=BEARER,
                json={"name": "Contract phone", "permissions": ["timeline:read"]},
            )
            self.assertEqual(credential.status_code, 201, credential.text)

            def normalize(answer):
                self.assertTrue(answer["access_token"].startswith("miroir_at_"))
                answer["access_token"] = "synthetic-access-token"

            self.record(
                "auth_token",
                client.post(
                    "/api/auth/token",
                    headers={"Authorization": f"Bearer {credential.json()['secret']}"},
                ),
                normalize=normalize,
            )


class ConversationAnswers(ContractAnswers, ConversationsFixture):
    def collect(self):
        headers = CONVERSATIONS_BEARER
        thread = f"conversations/{self.alex}"
        # Each build hashes conversation IDs with a fresh private key.
        stable_ids = {
            identifier: f"{index:032x}"
            for index, (_, identifier) in enumerate(sorted(self.ids.items()), 1)
        }

        def normalize_ids(answer):
            if isinstance(answer, list):
                for item in answer:
                    normalize_ids(item)
            elif isinstance(answer, dict):
                for key, value in answer.items():
                    if key in ("conversation_id", "conversation", "group"):
                        answer[key] = stable_ids[value]
                    else:
                        normalize_ids(value)

        def normalize_list(answer):
            normalize_ids(answer)
            cursor = answer["next"]
            if cursor is not None:
                at, identifier = json.loads(base64.urlsafe_b64decode(cursor + "==="))
                normalized = json.dumps(
                    [at, stable_ids[identifier]], separators=(",", ":")
                )
                answer["next"] = (
                    base64.urlsafe_b64encode(normalized.encode()).decode().rstrip("=")
                )

        with self.client() as client:
            client.base_url = "https://miroir.example"
            for name, endpoint in {
                "message_events": "events?from=2026-01-09&to=2026-01-10&source=messages&limit=6",
                "conversations": "conversations?limit=3",
                "conversation": thread,
                "messages_latest": f"{thread}/messages?limit=5",
                "messages_around": f"{thread}/messages?around=a11&limit=7",
            }.items():
                self.record(
                    name,
                    client.get(f"/api/timeline/{endpoint}", headers=headers),
                    normalize=normalize_list
                    if name == "conversations"
                    else normalize_ids,
                )
            self.record(
                "search_messages",
                client.post(
                    "/api/timeline/search",
                    headers=headers,
                    json={"kind": "messages", "q": "invoice", "limit": 2},
                ),
                normalize=normalize_ids,
            )


class IOSContractTests(unittest.TestCase):
    def generate(self):
        answers = {}
        for fixture_type in (TimelineAnswers, ConversationAnswers):
            fixture_type.built = False
            fixture = fixture_type()
            fixture.answers = answers
            try:
                fixture_type.setUpClass()
                try:
                    fixture.setUp()
                    fixture.collect()
                finally:
                    fixture.doCleanups()
            finally:
                fixture_type.doClassCleanups()
        return answers

    def test_contract(self):
        answers = self.generate()
        self.assertEqual(
            answers, self.generate(), "Independent builds generated different fixtures"
        )
        existing = {path.name: path for path in FIXTURES.glob("*.json")}
        stale = existing.keys() - answers.keys()
        if os.environ.get("MIROIR_UPDATE_CONTRACT") == "1":
            FIXTURES.mkdir(parents=True, exist_ok=True)
            for name, contents in answers.items():
                (FIXTURES / name).write_bytes(contents)
            for name in sorted(stale):
                existing[name].unlink()
        else:
            self.assertFalse(
                stale, f"Stale fixtures: {sorted(stale)}; regenerate: {UPDATE}"
            )
            for name, contents in answers.items():
                with self.subTest(name=name):
                    self.assertIn(
                        name, existing, f"Missing {name}; regenerate: {UPDATE}"
                    )
                    self.assertEqual(
                        existing[name].read_bytes(), contents, f"Regenerate: {UPDATE}"
                    )
