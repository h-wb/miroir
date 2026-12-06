"""Exercise real dlt sources against synthetic inputs and a local warehouse.

HTTP is intercepted at the requests transport boundary. No live service credentials
or production destination are used. These tests validate adapter compatibility, not
an implemented miroir execution service or artifact inbox.
"""

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import dlt
import duckdb
import requests
from requests.hooks import dispatch_hook

from src.control.config import parse_miroir
from src.control.sources import open_fetch, open_import
from tests.test_miroir import example


class ReferenceSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.database = self.root / "warehouse.duckdb"

    def pipeline(self, connection, state_dir="state"):
        return dlt.pipeline(
            pipeline_name=connection.binding.pipeline_name,
            pipelines_dir=str(self.root / state_dir),
            destination=dlt.destinations.duckdb(credentials=str(self.database)),
            dataset_name=connection.binding.dataset_name,
        )

    def count(self, connection, table):
        with duckdb.connect(str(self.database)) as db:
            return db.execute(
                f'SELECT count(*) FROM "{connection.binding.dataset_name}"."{table}"'
            ).fetchone()[0]

    def test_api_accounts_merge_independently_and_restore_committed_state(self):
        config = example()
        config["connections"] = config["connections"][:1]
        second = copy.deepcopy(config["connections"][0])
        second["id"] = "other_music"
        second["settings"]["username"] = "other_user"
        config["connections"].append(second)
        connections = parse_miroir(json.dumps(config)).connections
        requests_seen = []

        def respond(session, request, **kwargs):
            parsed = urlsplit(request.url)
            self.assertEqual(parsed.hostname, "api.listenbrainz.org")
            username = parsed.path.split("/")[3]
            self.assertIn(username, ("example_user", "other_user"))
            self.assertEqual(
                request.headers["Authorization"], f"Bearer token-{username}"
            )
            requests_seen.append((username, parse_qs(parsed.query)))
            response = requests.Response()
            response.status_code = 200
            response.request = request
            response.url = request.url
            response.headers["Content-Type"] = "application/json"
            response._content = json.dumps(
                {
                    "payload": {
                        "listens": [
                            {
                                "listened_at": 1710000000,
                                "recording_msid": "same-source-id",
                                "track_metadata": {"track_name": username},
                            }
                        ]
                    }
                }
            ).encode()
            return response

        with patch.object(requests.Session, "send", respond):
            for connection in connections:
                credentials = {"access_token": f"token-{connection.settings.username}"}
                with open_fetch(connection, credentials) as source:
                    self.pipeline(connection).run(source)
                self.assertEqual(self.count(connection, "listens"), 1)
            # A fresh local working directory must restore the committed cursor from
            # the destination, then replay the boundary record without duplicating it.
            connection = connections[0]
            with open_fetch(
                connection, {"access_token": "token-example_user"}
            ) as source:
                self.pipeline(connection, "restarted-state").run(source)
        self.assertEqual(requests_seen[-1][1]["min_ts"], ["1709999999"])
        for connection in connections:
            self.assertEqual(self.count(connection, "listens"), 1)
            with duckdb.connect(str(self.database)) as db:
                name = db.execute(
                    f'SELECT track_metadata__track_name FROM "{connection.binding.dataset_name}".listens'
                ).fetchone()[0]
            self.assertEqual(name, connection.settings.username)

    def test_health_missing_source_is_unknown_and_reimport_merges(self):
        payload = {
            "data": {
                "metrics": [
                    {
                        "name": "steps",
                        "units": "count",
                        "data": [
                            {"date": "2026-06-03 12:00:00 -0400", "qty": 10},
                            {"date": "2026-06-04 12:00:00 -0400", "qty": 20},
                        ],
                    }
                ]
            }
        }
        path = self.root / "export.json"
        path.write_text(json.dumps(payload))
        config = example()
        config["connections"] = config["connections"][1:]
        connection = parse_miroir(json.dumps(config)).connections[0]
        cutoff = connection.settings.cutoff
        for role in ("historical", "ongoing", "ongoing"):
            options = {"role": role, "cutoff": cutoff}
            with open_import(
                connection, "health_auto_export_json", str(path), options
            ) as source:
                self.pipeline(connection).run(source)
        # One row each side of the cutoff; the repeated import merged.
        self.assertEqual(self.count(connection, "metrics"), 2)
        with duckdb.connect(str(self.database)) as db:
            sources = db.execute(
                f'SELECT DISTINCT source FROM "{connection.binding.dataset_name}".metrics'
            ).fetchall()
        self.assertEqual(sources, [("unknown",)])

    def test_github_skips_repos_branches_and_commits_deleted_mid_run(self):
        connection = parse_miroir(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": "tests",
                    "connections": [
                        {
                            "id": "code",
                            "integration": "github",
                            "settings": {"username": "octo-cat"},
                            "credentials": {
                                "access_token": {"provider": "env", "key": "UNUSED"}
                            },
                            "resources": ["commits"],
                        }
                    ],
                }
            )
        ).connections[0]
        live = "/repos/octo-cat/live"
        routes = {
            "/user": {"login": "octo-cat", "created_at": "2020-01-01T00:00:00Z"},
            "/user/repos": [
                {"full_name": "octo-cat/gone"},
                {"full_name": "octo-cat/live"},
            ],
            f"{live}/branches": [{"name": n} for n in ("main", "merged", "pruned")],
            f"{live}/commits?main": [{"sha": "a"}],
            f"{live}/commits?pruned": [{"sha": "b"}],
            f"{live}/commits/a": {
                "sha": "a",
                "html_url": "https://github.com/octo-cat/live/commit/a",
                "files": [{"patch": "the whole diff"}],
            },
        }
        failing: dict[str, int] = {}

        def respond(session, request, **kwargs):
            parsed = urlsplit(request.url)
            branch = parse_qs(parsed.query).get("sha")
            key = parsed.path + (f"?{branch[0]}" if branch else "")
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.headers["Content-Type"] = "application/json"
            response.status_code = failing.get(key, 200 if key in routes else 404)
            response._content = json.dumps(routes.get(key, {})).encode()
            # Session.send runs the response hooks, where dlt raises on errors.
            return dispatch_hook("response", request.hooks, response, **kwargs)

        with patch.object(requests.Session, "send", respond):
            with open_fetch(connection, {"access_token": "t"}) as source:
                self.pipeline(connection).run(source)
            with duckdb.connect(str(self.database)) as db:
                rows = db.execute(
                    f'SELECT * FROM "{connection.binding.dataset_name}".commits'
                )
                columns = [c[0] for c in rows.description]
                self.assertEqual(
                    [r[columns.index("sha")] for r in rows.fetchall()], ["a"]
                )
            self.assertFalse(any(c.startswith("files") for c in columns))
            # Anything other than "gone" still fails the run.
            failing[f"{live}/commits?main"] = 403
            with (
                self.assertRaisesRegex(Exception, "403"),
                open_fetch(connection, {"access_token": "t"}) as source,
            ):
                self.pipeline(connection, "second").run(source)

    def api_connections(self):
        secret = {"provider": "env", "key": "UNUSED"}
        music = example()["connections"][0]
        code = {
            "id": "code",
            "integration": "github",
            "settings": {"username": "octo-cat"},
            "credentials": {"access_token": secret},
            "resources": ["repos"],
        }
        rides = {
            "id": "rides",
            "integration": "bikeshare",
            "settings": {},
            "credentials": {"member_id": secret, "authorization_token": secret},
        }
        return parse_miroir(
            json.dumps(
                {
                    "schema_version": 1,
                    "id": "tests",
                    "connections": [music, code, rides],
                }
            )
        ).connections

    def test_bikeshare_first_run_reads_every_page(self):
        connection = self.api_connections()[2]
        # Newest first, as the API serves them: more than two first-run pages.
        trips = [
            {"rentalId": n, "sd": 1_700_000_000_000 + n * 60_000}
            for n in range(1100, 0, -1)
        ]

        offsets = []

        def respond(session, request, **kwargs):
            query = parse_qs(urlsplit(request.url).query)
            offset, size = int(query["pageOffset"][0]), int(query["pageSize"][0])
            offsets.append(offset)
            response = requests.Response()
            response.status_code = 200
            response.request = request
            response.url = request.url
            response.headers["Content-Type"] = "application/json"
            page = trips[offset : offset + size]
            response._content = json.dumps({"rentals": {"closed": page}}).encode()
            return response

        credentials = {"member_id": "m", "authorization_token": "t"}
        with patch.object(requests.Session, "send", respond):
            with open_fetch(connection, credentials) as source:
                self.pipeline(connection).run(source)
            self.assertEqual(self.count(connection, "trips"), 1100)
            # Later runs still stop after the first page wholly before the cursor.
            trips[:0] = [
                {"rentalId": n, "sd": 1_700_000_000_000 + n * 60_000}
                for n in range(1110, 1100, -1)
            ]
            offsets.clear()
            with open_fetch(connection, credentials) as source:
                self.pipeline(connection).run(source)
        self.assertEqual(self.count(connection, "trips"), 1110)
        self.assertEqual(offsets, [0, 50])

    def test_api_fetches_retry_server_errors_and_time_out(self):
        bodies = {
            "/1/user/example_user/listens": {
                "payload": {
                    "listens": [{"listened_at": 1710000000, "recording_msid": "m"}]
                }
            },
            "/user": {"login": "octo-cat", "created_at": "2020-01-01T00:00:00Z"},
            "/user/repos": [{"id": 1, "full_name": "octo-cat/r"}],
            "/mobile/v1/tor/rental/closed": {
                "rentals": {"closed": [{"rentalId": 1, "sd": 1}]}
            },
        }
        failed, timeouts = set(), set()

        def respond(session, request, **kwargs):
            path = urlsplit(request.url).path
            body = bodies[path]  # dlt's own telemetry (path "/") fails here
            timeouts.add(kwargs.get("timeout"))
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.headers["Content-Type"] = "application/json"
            # Every endpoint is unavailable once before it answers.
            response.status_code = 200 if path in failed else 503
            response._content = json.dumps(body).encode()
            failed.add(path)
            return dispatch_hook("response", request.hooks, response, **kwargs)

        credentials = {
            "listenbrainz": {"access_token": "t"},
            "github": {"access_token": "t"},
            "bikeshare": {"member_id": "m", "authorization_token": "t"},
        }
        with (
            patch.object(requests.Session, "send", respond),
            patch.dict(os.environ, {"RUNTIME__REQUEST_BACKOFF_FACTOR": "0"}),
        ):
            for connection, table in zip(
                self.api_connections(), ("listens", "repos", "trips"), strict=True
            ):
                name = connection.integration.name
                with open_fetch(connection, credentials[name]) as source:
                    self.pipeline(connection).run(source)
                self.assertEqual(self.count(connection, table), 1, name)
        self.assertEqual(failed, set(bodies))
        self.assertEqual(timeouts, {60})

    def test_listenbrainz_full_page_within_one_second_fails_instead_of_looping(self):
        from src.integrations.listenbrainz.source import PAGE_SIZE

        connection = self.api_connections()[0]
        listens = [
            {"listened_at": 1710000000, "recording_msid": str(n)}
            for n in range(PAGE_SIZE)
        ]
        min_ts = []

        def respond(session, request, **kwargs):
            min_ts.append(parse_qs(urlsplit(request.url).query)["min_ts"][0])
            if len(min_ts) > 3:
                raise RuntimeError("requested the same page again")
            response = requests.Response()
            response.status_code = 200
            response.request = request
            response.url = request.url
            response.headers["Content-Type"] = "application/json"
            response._content = json.dumps({"payload": {"listens": listens}}).encode()
            return response

        with (
            patch.object(requests.Session, "send", respond),
            patch("src.integrations.listenbrainz.source.PAGE_PAUSE_S", 0),
            self.assertRaisesRegex(Exception, "did not advance"),
            open_fetch(connection, {"access_token": "t"}) as source,
        ):
            self.pipeline(connection).run(source)
        self.assertEqual(min_ts, ["1577836799", "1709999999"])

    def listenbrainz_answers(self, *pages):
        """Answer each request with the next page; past the last, a bot check."""
        answers = list(pages)
        requests_made = []

        def respond(session, request, **kwargs):
            if urlsplit(request.url).hostname != "api.listenbrainz.org":
                raise requests.ConnectionError("only ListenBrainz answers")
            requests_made.append(request.url)
            response = requests.Response()
            response.status_code = 200
            response.request = request
            response.url = request.url
            if answers and (body := answers.pop(0)) is not None:
                response.headers["Content-Type"] = "application/json"
                response._content = json.dumps(body).encode()
            else:
                response.headers["Content-Type"] = "text/html"
                response._content = b"<html>Are you a bot?</html>"
            return response

        return respond, requests_made

    def test_listenbrainz_tries_a_bot_check_page_again(self):
        connection = self.api_connections()[0]
        listen = {"listened_at": 1710000000, "recording_msid": "a"}
        respond, requests_made = self.listenbrainz_answers(
            None, {"payload": {"listens": [listen]}}
        )
        with (
            patch.object(requests.Session, "send", respond),
            patch.dict(os.environ, {"RUNTIME__REQUEST_BACKOFF_FACTOR": "0"}),
            open_fetch(connection, {"access_token": "t"}) as source,
        ):
            self.pipeline(connection).run(source)
        self.assertEqual(len(requests_made), 2)
        self.assertEqual(requests_made[0], requests_made[1])
        self.assertEqual(self.count(connection, "listens"), 1)

    def test_listenbrainz_fails_classified_when_the_bot_check_stays(self):
        from src.control.runner import failure_kind

        connection = self.api_connections()[0]
        respond, requests_made = self.listenbrainz_answers()
        environment = {
            "RUNTIME__REQUEST_BACKOFF_FACTOR": "0",
            "RUNTIME__REQUEST_MAX_ATTEMPTS": "3",
        }
        with (
            patch.object(requests.Session, "send", respond),
            patch.dict(os.environ, environment),
            self.assertRaises(Exception) as raised,
            open_fetch(connection, {"access_token": "t"}) as source,
        ):
            self.pipeline(connection).run(source)
        self.assertEqual(len(requests_made), 3)
        self.assertEqual(failure_kind(raised.exception), "unexpected_response")
        self.assertNotIn("bot", str(raised.exception))

    def test_source_requires_explicit_credentials(self):
        connection = parse_miroir(json.dumps(example())).connections[0]
        with self.assertRaises(ValueError), open_fetch(connection, {}):
            pass
        with (
            self.assertRaises(ValueError),
            open_fetch(connection, {"access_token": ""}),
        ):
            pass


if __name__ == "__main__":
    unittest.main()
