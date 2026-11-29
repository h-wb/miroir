"""The Nextcloud contacts connector on recorded synthetic CardDAV answers.

HTTP is answered at the requests transport boundary (tests/carddav.py) from
tests/fixtures/nextcloud_contacts: two address books, folded lines,
parameters, escapes, an unreadable card and a card without a UID. Every name, address and number is invented. The packages' use of the
cards, and a build while a sync loads, are tested with the models
(tests/test_messages_models.py).
"""

import io
import json
import os
import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import dlt
import duckdb

from src.analyses.catalog import PACKAGES
from src.control.analysis import analysis_plan
from src.control.config import ConfigurationError, parse_miroir
from src.control.sources import open_fetch
from src.flows.miroir import postgres_destination
from src.integrations.checks import CheckFailed
from src.integrations.errors import IntegrationError
from src.integrations.nextcloud_contacts import carddav
from src.integrations.registry import INTEGRATIONS
from tests.carddav import (
    BASE_URL,
    FIXTURES,
    HOME,
    PASSWORD,
    USERNAME,
    FakeNextcloud,
    connection,
)
from tests.carddav import vcard as card

DEFINITION = INTEGRATIONS["nextcloud_contacts"]
SAM = "2b6a4c1e-0001-4000-8000-000000000001"
ROBIN = "urn:uuid:2b6a4c1e-0002-4000-8000-000000000002"


def raw_uid(raw):
    return "sha256:" + sha256(raw).hexdigest()


def parse(*connections, analyses=None):
    raw = {"schema_version": 1, "id": "nextcloud", "connections": list(connections)}
    if analyses is not None:
        raw["analyses"] = analyses
    return parse_miroir(json.dumps(raw))


class SettingsTests(unittest.TestCase):
    def test_the_url_is_a_server_root_over_http_or_https(self):
        for url, expected in (
            ("https://nextcloud.example", "https://nextcloud.example"),
            ("https://nextcloud.example/", "https://nextcloud.example"),
            ("HTTP://nextcloud.example:8080", "http://nextcloud.example:8080"),
            # An address inside the cluster, as an operator sets it.
            ("http://nextcloud.default.svc:8080", "http://nextcloud.default.svc:8080"),
        ):
            with self.subTest(url=url):
                (resolved,) = parse(connection(url=url)).connections
                self.assertEqual(resolved.settings.url, expected)
        for url in (
            "ftp://nextcloud.example",
            "nextcloud.example",
            "https://nextcloud.example/nextcloud",
            "https://nextcloud.example/remote.php/dav",
            "https://user:secret@nextcloud.example",
            "https://nextcloud.example/?x=1",
            "https://nextcloud.example/#top",
            "https://",
        ):
            with self.subTest(url=url), self.assertRaises(ConfigurationError):
                parse(connection(url=url))

    def test_the_username_is_one_name(self):
        for username in ("", " example_user", "a/b"):
            with self.subTest(username=username), self.assertRaises(ConfigurationError):
                parse(connection(username=username))

    def test_a_pulled_connector_with_an_app_password_and_no_package_of_its_own(self):
        self.assertEqual(DEFINITION.credential_names, ("app_password",))
        self.assertEqual(DEFINITION.capabilities, ("fetch", "resource_selection"))
        self.assertEqual([r.name for r in DEFINITION.resources], ["cards"])
        self.assertIsNone(DEFINITION.analysis)
        self.assertFalse(DEFINITION.media)
        self.assertEqual(parse(connection()).analyses, ())

    def test_messages_and_timeline_take_names_from_an_optional_contacts_input(self):
        for package_id in ("messages", "timeline"):
            with self.subTest(package=package_id):
                spec = PACKAGES[package_id].inputs["contacts"]
                self.assertEqual(spec.integrations, ("nextcloud_contacts",))
                self.assertEqual(spec.dbt_source, "nextcloud_contacts")
                self.assertFalse(spec.required)
        self.assertTrue(PACKAGES["messages"].inputs["messages"].required)
        messages = {"id": "m", "integration": "apple_messages", "settings": {}}
        analysis = {"id": "p", "package": "messages", "timezone": "UTC"}
        unlinked = parse(
            messages,
            connection("c"),
            analyses=[{**analysis, "inputs": {"messages": "m"}}],
        )
        variables = analysis_plan(unlinked.analyses[0]).variables
        self.assertEqual(variables["miroir_unlinked_sources"], ["nextcloud_contacts"])
        self.assertEqual(variables["miroir_inputs"], ["messages"])
        linked = parse(
            messages,
            connection("c"),
            analyses=[{**analysis, "inputs": {"messages": "m", "contacts": "c"}}],
        )
        plan = analysis_plan(linked.analyses[0])
        self.assertEqual(plan.variables["miroir_unlinked_sources"], [])
        self.assertEqual(
            plan.variables["miroir_sources"]["nextcloud_contacts"],
            linked.connections[1].binding.dataset_name,
        )
        self.assertTrue(linked.analyses[0].links("c"))


class LayersTests(unittest.TestCase):
    def test_contacts_are_staged_alone_and_meet_messages_in_one_model(self):
        # The address book is its own source: its staging and its macro know
        # nothing of Messages. One intermediate model matches contacts to the
        # people of Messages, and the packages read names from it only.
        dbt = Path(__file__).resolve().parents[1] / "dbt"
        staged = sorted(
            (dbt / "models" / "staging").glob("stg_nextcloud_contacts__*.sql")
        )
        self.assertEqual(
            [p.name for p in staged],
            [
                "stg_nextcloud_contacts__addresses.sql",
                "stg_nextcloud_contacts__cards.sql",
            ],
        )
        for path in [*staged, dbt / "macros" / "contacts.sql"]:
            text = path.read_text()
            with self.subTest(path=path.name):
                self.assertNotIn(
                    "messages_", text.replace("int_messages__contact_names", "")
                )
                self.assertNotIn("apple_messages", text)
        readers = {
            path.relative_to(dbt / "models").as_posix()
            for path in (dbt / "models").rglob("*.sql")
            if "ref('stg_nextcloud_contacts__" in path.read_text()
            or "'nextcloud_contacts'" in path.read_text()
        }
        self.assertEqual(
            readers,
            {
                "intermediate/int_messages__contact_names.sql",
                "staging/stg_nextcloud_contacts__addresses.sql",
                "staging/stg_nextcloud_contacts__cards.sql",
            },
        )
        named = {
            path.relative_to(dbt / "models").as_posix()
            for path in (dbt / "models").rglob("*.sql")
            if "ref('int_messages__contact_names')" in path.read_text()
        }
        self.assertEqual(
            named,
            {
                "messages/messages_conversations.sql",
                "messages/messages_messages.sql",
                "messages/messages_participants.sql",
                "messages/messages_reactions.sql",
                "timeline/people.sql",
            },
        )
        # The collector's names are a raw table no model reads.
        self.assertFalse(
            [
                path.name
                for path in (dbt / "models").rglob("*.sql")
                if "'contacts'" in path.read_text()
            ]
        )


class DestinationTests(unittest.TestCase):
    def test_the_flow_destination_resolves_the_same_environment_credentials(self):
        from dlt.common.destination import Destination
        from dlt.destinations.impl.postgres.configuration import (
            PostgresClientConfiguration,
        )

        credentials = {
            "host": "127.0.0.1",
            "port": "12345",
            "database": "warehouse",
            "username": "loader",
            "password": "synthetic",
        }
        with patch.dict(
            os.environ,
            {
                f"DESTINATION__POSTGRES__CREDENTIALS__{key.upper()}": value
                for key, value in credentials.items()
            },
            clear=True,
        ):
            previous = Destination.from_reference("postgres").configuration(
                PostgresClientConfiguration()._bind_dataset_name("synthetic")
            )
            actual = postgres_destination().configuration(
                PostgresClientConfiguration()._bind_dataset_name("synthetic")
            )
        self.assertEqual(actual.replace_strategy, "insert-from-staging")
        for key, expected in credentials.items():
            self.assertEqual(str(getattr(previous.credentials, key)), expected)
            self.assertEqual(
                getattr(actual.credentials, key), getattr(previous.credentials, key)
            )


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.connection,) = parse(connection()).connections

    def fetch(self, server):
        pipeline = dlt.pipeline(
            pipeline_name=self.connection.binding.pipeline_name,
            pipelines_dir=str(self.root / "state"),
            destination=dlt.destinations.duckdb(
                credentials=str(self.root / "warehouse.duckdb")
            ),
            dataset_name=self.connection.binding.dataset_name,
        )
        with (
            server.patch(),
            open_fetch(self.connection, {"app_password": PASSWORD}) as source,
        ):
            pipeline.run(source)

    def rows(self, sql):
        dataset = self.connection.binding.dataset_name
        with duckdb.connect(str(self.root / "warehouse.duckdb")) as db:
            db.execute(f"set schema = '{dataset}'")
            return db.execute(sql).fetchall()

    def test_every_card_of_every_book_loads_as_written(self):
        server = FakeNextcloud()
        with self.assertLogs(
            "src.integrations.nextcloud_contacts.source", "WARNING"
        ) as logs:
            self.fetch(server)
        self.assertEqual(
            [r for r in server.requests if r[0] != "POST"],  # not dlt's telemetry
            [
                ("PROPFIND", HOME, "1"),
                ("GET", HOME + "contacts/?export", None),
                ("GET", HOME + "work book/?export", None),
            ],
        )
        broken, sam = (FIXTURES / "contacts.vcf").read_bytes().split(b"END:VCARD\n")[:2]
        robin, kai = (FIXTURES / "work.vcf").read_bytes().split(b"END:VCARD\n")[:2]
        broken, sam, robin, kai = (
            raw + b"END:VCARD\n" for raw in (broken, sam, robin, kai)
        )
        self.assertCountEqual(
            self.rows(
                "select address_book, uid, fn, given_name, family_name, "
                "nickname, organization, rev, vcard from cards"
            ),
            [
                ("contacts", raw_uid(broken), *(None,) * 6, broken.decode()),
                (
                    "contacts",
                    SAM,
                    "Sam Sample-Example",
                    "Sam",
                    "Sample;Exam",
                    "Sammy, the second",
                    "Example & Co, Ltd.",
                    "2026-01-02T03:04:05Z",
                    sam.decode(),
                ),
                (
                    "work book",
                    ROBIN,
                    "Robin Q. Sample",
                    "Robin",
                    "Sample",
                    None,
                    None,
                    None,
                    robin.decode(),
                ),
                (
                    "work book",
                    raw_uid(kai),
                    None,
                    "Kai",
                    "",
                    None,
                    "Example Studio",
                    None,
                    kai.decode(),
                ),
            ],
        )
        self.assertCountEqual(
            self.rows(
                "select c.uid, e.value, e.types from cards__emails e "
                "join cards c on c._dlt_id = e._dlt_parent_id"
            ),
            [
                (SAM, "Sam@Example.com", "INTERNET,HOME"),
                (SAM, "sam.work@example.com", "work,pref"),
                (ROBIN, "robin@example.org", "work"),
            ],
        )
        self.assertCountEqual(
            self.rows(
                "select c.uid, p.value, p.types from cards__phones p "
                "join cards c on c._dlt_id = p._dlt_parent_id"
            ),
            [
                (SAM, "+1 555 555 0101", "cell,voice"),
                (SAM, "(555) 555-0102", "WORK,VOICE"),
                (raw_uid(kai), "5555550104", "CELL"),
                (ROBIN, "tel:+1-555-555-0103", "cell"),
            ],
        )
        self.assertEqual(
            logs.output,
            [
                (
                    "WARNING:src.integrations.nextcloud_contacts.source:Nextcloud "
                    "contacts: 1 of 4 cards could not be read; they are loaded "
                    "with their raw text only"
                ),
                (
                    "WARNING:src.integrations.nextcloud_contacts.source:Nextcloud "
                    "contacts: 2 of 4 cards used a raw-text UID"
                ),
            ],
        )

    def test_each_sync_replaces_the_cards_so_a_deleted_contact_is_gone(self):
        first = card("one", "FN:One", "EMAIL:one@example.com", "TEL:5555550110")
        second = card("two", "FN:Two", "EMAIL:two@example.com")
        self.fetch(FakeNextcloud({"contacts": [first, second]}))
        self.assertEqual(self.rows("select count(*) from cards__emails"), [(2,)])
        self.fetch(FakeNextcloud({"contacts": [second]}))
        self.assertEqual(self.rows("select fn from cards"), [("Two",)])
        self.assertEqual(
            self.rows("select value from cards__emails"), [("two@example.com",)]
        )
        self.assertEqual(self.rows("select count(*) from cards__phones"), [(0,)])

    def test_card_slices_keep_crlf_and_recover_after_a_missing_end_marker(self):
        broken = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Broken\r\n"
        good = card("next", "FN:Next").replace("\n", "\r\n")
        self.fetch(FakeNextcloud({"contacts": [broken + good]}))
        self.assertCountEqual(
            self.rows("select uid, fn, vcard from cards"),
            [(raw_uid(broken.encode()), None, broken), ("next", "Next", good)],
        )

    def test_a_refused_password_fails_the_sync_and_says_so(self):
        with self.assertRaisesRegex(Exception, "refused the username or the app"):
            self.fetch(FakeNextcloud(password="another-password"))

    def test_a_failed_export_leaves_the_previous_snapshot(self):
        kept = card("kept", "FN:Kept", "EMAIL:kept@example.com")
        self.fetch(FakeNextcloud({"contacts": [kept]}))
        server = FakeNextcloud({"contacts": [kept]})
        server.answer("GET", HOME + "contacts/?export", 410)
        with self.assertRaisesRegex(Exception, "410"):
            self.fetch(server)
        self.assertEqual(self.rows("select fn from cards"), [("Kept",)])

    def test_a_redirect_is_an_error_and_is_never_followed(self):
        for method, path in (("PROPFIND", HOME), ("GET", HOME + "contacts/?export")):
            server = FakeNextcloud({"contacts": [card("one", "FN:One")]})
            server.answer(
                method,
                path,
                301,
                headers={"Location": "http://elsewhere.example/dav/"},
            )
            with (
                self.subTest(method=method),
                self.assertRaisesRegex(Exception, "HTTP 301, a redirect"),
            ):
                self.fetch(server)
            carddav_calls = [
                o for r, o in zip(server.requests, server.options) if r[0] != "POST"
            ]
            self.assertTrue(carddav_calls)
            # Each request asks requests not to follow, and streams its body.
            self.assertEqual(set(carddav_calls), {(False, True)})

    def test_an_answer_past_the_limit_fails_the_sync(self):
        server = FakeNextcloud(
            {"contacts": [card("one", "FN:One", "NOTE:" + "x" * 500)]}
        )
        with (
            patch.object(carddav, "MAX_ANSWER", 400),
            self.assertRaisesRegex(Exception, "answered more than"),
        ):
            self.fetch(server)
        # Both kinds of request are also refused from Content-Length alone.
        for method, path, status in (
            ("PROPFIND", HOME, 207),
            ("GET", HOME + "contacts/?export", 200),
        ):
            large = FakeNextcloud()
            large.answer(
                method,
                path,
                status,
                b"",
                {"Content-Length": str(2 * carddav.MAX_ANSWER)},
            )
            with (
                self.subTest(method=method),
                self.assertRaisesRegex(Exception, "more than 50 MB"),
            ):
                self.fetch(large)


class CheckTests(unittest.TestCase):
    def check(self, server, **settings):
        (resolved,) = parse(connection(**settings)).connections
        with server.patch():
            return DEFINITION.check(resolved.settings, {"app_password": PASSWORD})

    def test_the_check_signs_in_once(self):
        server = FakeNextcloud()
        self.assertEqual(
            self.check(server),
            f"App password accepted for {USERNAME}: 2 address books",
        )
        self.assertEqual(server.requests, [("PROPFIND", HOME, "1")])

    def test_a_refused_password_is_said_plainly(self):
        with self.assertRaises(CheckFailed) as caught:
            self.check(FakeNextcloud(password="another-password"))
        self.assertTrue(caught.exception.rejected)
        self.assertEqual(
            str(caught.exception),
            "Nextcloud refused the username or the app password (HTTP 401)",
        )
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_an_unknown_user_or_server_is_not_a_refused_password(self):
        for settings in ({"username": "nobody"}, {"url": "https://other.example"}):
            with self.subTest(**settings), self.assertRaises(CheckFailed) as caught:
                self.check(FakeNextcloud(), **settings)
            self.assertFalse(caught.exception.rejected)
            self.assertIn("no address books", str(caught.exception))


class CardDAVTests(unittest.TestCase):
    def test_a_redirect_or_an_error_status_is_never_read(self):
        for status, expected in (
            (301, "HTTP 301, a redirect"),
            (308, "HTTP 308"),
            (206, "HTTP 206"),
            (401, "HTTP 401"),
            (403, "HTTP 403"),
            (404, "HTTP 404"),
        ):
            response = requests_response(status)
            with (
                self.subTest(status=status),
                self.assertRaisesRegex(IntegrationError, expected),
            ):
                carddav.answer(response)
            self.assertTrue(response.raw.closed)

    def test_a_document_type_declaration_is_refused(self):
        bomb = (
            b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaa">'
            b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
            b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>&b;</d:href>'
            b"</d:response></d:multistatus>"
        )
        external = (
            b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
            b'<d:multistatus xmlns:d="DAV:"><d:response><d:href>&x;</d:href>'
            b"</d:response></d:multistatus>"
        )
        for body in (bomb, external):
            with self.assertRaisesRegex(IntegrationError, "document type"):
                carddav.parse(body)
        for body in (b"not xml", b'<d:error xmlns:d="DAV:"/>'):
            with self.assertRaises(IntegrationError):
                carddav.parse(body)

    def test_a_book_on_another_server_is_refused(self):
        body = (
            b'<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
            b"<d:response><d:href>https://elsewhere.example/book/</d:href>"
            b"<d:propstat><d:prop><d:resourcetype><c:addressbook/></d:resourcetype>"
            b"</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
            b"</d:response></d:multistatus>"
        )
        with self.assertRaisesRegex(IntegrationError, "another server"):
            carddav.address_books(BASE_URL, body)


def requests_response(status, body=b""):
    import requests

    response = requests.Response()
    response.status_code = status
    response.raw = io.BytesIO(body)
    return response
