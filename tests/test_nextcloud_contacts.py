"""The Nextcloud contacts connector on recorded synthetic CardDAV answers.

HTTP is answered at the requests transport boundary (tests/carddav.py) from
tests/fixtures/nextcloud_contacts: two address books, folded lines,
parameters, escapes, a card that cannot be read and a response for the book
itself. Every name, address and number is invented. The packages' use of the
cards, and a build while a sync loads, are tested with the models
(tests/test_messages_models.py).
"""

import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import dlt
import duckdb

from src.analyses.catalog import PACKAGES
from src.control.analysis import analysis_plan
from src.control.config import ConfigurationError, parse_miroir
from src.control.sources import destination_for, open_fetch
from src.integrations.checks import CheckFailed
from src.integrations.errors import IntegrationError
from src.integrations.nextcloud_contacts import carddav, vcard
from src.integrations.registry import INTEGRATIONS
from tests.carddav import (
    BASE_URL,
    HOME,
    PASSWORD,
    USERNAME,
    FakeNextcloud,
    connection,
)
from tests.carddav import vcard as card

DEFINITION = INTEGRATIONS["nextcloud_contacts"]
SAM = "/remote.php/dav/addressbooks/users/example_user/contacts/sam-sample.vcf"
BROKEN = "/remote.php/dav/addressbooks/users/example_user/contacts/broken.vcf"
ROBIN = "/remote.php/dav/addressbooks/users/example_user/work%20book/robin.vcf"
KAI = "/remote.php/dav/addressbooks/users/example_user/work%20book/kai.vcf"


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
    def test_the_connector_loads_with_insert_from_staging_and_others_as_before(self):
        credentials = {
            "host": "127.0.0.1",
            "database": "warehouse",
            "username": "loader",
            "password": "",
        }
        given = dlt.destinations.postgres(credentials=credentials)
        (contacts,) = parse(connection()).connections
        made = destination_for(contacts, given)
        self.assertIsNot(made, given)
        self.assertEqual(made.config_params["replace_strategy"], "insert-from-staging")
        self.assertEqual(made.config_params["credentials"], credentials)
        self.assertEqual(made.destination_type, given.destination_type)
        # A destination by name, as the flow passes it.
        self.assertEqual(
            destination_for(contacts, "postgres").config_params,
            {"replace_strategy": "insert-from-staging"},
        )
        (listens,) = parse(
            {
                "id": "music",
                "integration": "listenbrainz",
                "settings": {"username": "u", "start_date": "2020-01-01T00:00:00Z"},
                "credentials": {"access_token": {"provider": "env", "key": "UNUSED"}},
            }
        ).connections
        self.assertIs(destination_for(listens, given), given)
        self.assertEqual(
            [i.name for i in INTEGRATIONS.values() if i.replace_strategy],
            ["nextcloud_contacts"],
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
            # As the runner loads it: with the connector's replace strategy.
            destination=destination_for(
                self.connection,
                dlt.destinations.duckdb(
                    credentials=str(self.root / "warehouse.duckdb")
                ),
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
        # A PROPFIND on the home, then a REPORT on each address book it lists.
        self.assertEqual(
            [r for r in server.requests if r[0] != "POST"],  # not dlt's telemetry
            [
                ("PROPFIND", HOME, "1"),
                ("REPORT", HOME + "contacts/", "1"),
                ("REPORT", HOME + "work book/", "1"),
            ],
        )
        self.assertEqual(
            self.rows(
                "select address_book, href, etag, uid, fn, given_name, family_name, "
                "nickname, organization, rev from cards order by address_book, href"
            ),
            [
                (
                    "contacts",
                    BROKEN,
                    '"1111111111111111"',
                    *(None,) * 7,
                ),
                (
                    "contacts",
                    SAM,
                    '"0f6a1c2b3d4e5f60"',
                    "2b6a4c1e-0001-4000-8000-000000000001",
                    # A folded line, unfolded; escapes resolved; XML entities read.
                    "Sam Sample-Example",
                    "Sam",
                    "Sample;Exam",
                    "Sammy, the second",
                    "Example & Co, Ltd.",
                    # Text as written, not a timestamp.
                    "2026-01-02T03:04:05Z",
                ),
                (
                    "work book",
                    KAI,
                    '"3333333333333333"',
                    None,
                    None,
                    "Kai",
                    "",
                    None,
                    "Example Studio",
                    None,
                ),
                (
                    "work book",
                    ROBIN,
                    '"2222222222222222"',
                    "urn:uuid:2b6a4c1e-0002-4000-8000-000000000002",
                    "Robin Q. Sample",
                    "Robin",
                    "Sample",
                    None,
                    None,
                    None,
                ),
            ],
        )
        self.assertEqual(
            self.rows(
                "select c.href, e.value, e.types from cards__emails e "
                "join cards c on c._dlt_id = e._dlt_parent_id "
                "order by c.href, e._dlt_list_idx"
            ),
            [
                (SAM, "Sam@Example.com", "INTERNET,HOME"),
                (SAM, "sam.work@example.com", "work,pref"),
                (ROBIN, "robin@example.org", "work"),
            ],
        )
        self.assertEqual(
            self.rows(
                "select c.href, p.value, p.types from cards__phones p "
                "join cards c on c._dlt_id = p._dlt_parent_id "
                "order by c.href, p._dlt_list_idx"
            ),
            [
                (SAM, "+1 555 555 0101", "cell,voice"),
                (SAM, "(555) 555-0102", "WORK,VOICE"),
                (KAI, "5555550104", "CELL"),
                (ROBIN, "tel:+1-555-555-0103", "cell"),
            ],
        )
        # The raw text of every card is kept, the unreadable one too.
        raw = dict(self.rows("select href, vcard from cards"))
        self.assertEqual(
            raw[BROKEN], "BEGIN:VCARD\nVERSION:3.0\nFN Missing its colon\nEND:VCARD\n"
        )
        self.assertIn("FN:Sam Sample-Exam\n ple\n", raw[SAM])
        self.assertIn("ORG:Example & Co\\, Ltd.;Research\n", raw[SAM])
        self.assertEqual(
            logs.output,
            [
                (
                    "WARNING:src.integrations.nextcloud_contacts.source:Nextcloud "
                    "contacts: 1 of 4 cards could not be read; they are loaded "
                    "with their raw text only"
                )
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

    def test_a_refused_password_fails_the_sync_and_says_so(self):
        with self.assertRaisesRegex(Exception, "refused the username or the app"):
            self.fetch(FakeNextcloud(password="another-password"))

    def test_a_card_whose_data_is_not_answered_fails_and_drops_no_contact(self):
        kept = card("kept", "FN:Kept", "EMAIL:kept@example.com")
        self.fetch(FakeNextcloud({"contacts": [kept]}))
        server = FakeNextcloud({"contacts": [kept]})
        server.answer(
            "REPORT",
            HOME + "contacts/",
            207,
            failed_card("HTTP/1.1 500 Internal Server Error"),
        )
        with self.assertRaisesRegex(
            Exception, r"did not answer a card's data \(HTTP 500\)"
        ):
            self.fetch(server)
        # The previous snapshot stands: nothing was replaced.
        self.assertEqual(self.rows("select fn from cards"), [("Kept",)])

    def test_a_redirect_is_an_error_and_is_never_followed(self):
        for method, path in (("PROPFIND", HOME), ("REPORT", HOME + "contacts/")):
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
        # Refused from its Content-Length alone.
        large = FakeNextcloud()
        large.answer(
            "PROPFIND",
            HOME,
            207,
            b"<x/>",
            {"Content-Length": str(2 * carddav.MAX_ANSWER)},
        )
        with self.assertRaisesRegex(Exception, "more than 50 MB"):
            self.fetch(large)


def failed_card(status):
    """A REPORT answer with one card whose data has the given status."""
    return (
        '<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
        f"<d:response><d:href>{HOME}contacts/</d:href>"
        "<d:propstat><d:prop><d:getetag/></d:prop>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat></d:response>"
        f"<d:response><d:href>{HOME}contacts/lost.vcf</d:href>"
        '<d:propstat><d:prop><d:getetag>"e"</d:getetag></d:prop>'
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "<d:propstat><d:prop><card:address-data/></d:prop>"
        f"<d:status>{status}</d:status></d:propstat></d:response>"
        "</d:multistatus>"
    ).encode()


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
            "Nextcloud refused the username or the app password",
        )
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_an_unknown_user_or_server_is_not_a_refused_password(self):
        for settings in ({"username": "nobody"}, {"url": "https://other.example"}):
            with self.subTest(**settings), self.assertRaises(CheckFailed) as caught:
                self.check(FakeNextcloud(), **settings)
            self.assertFalse(caught.exception.rejected)
            self.assertIn("no address books", str(caught.exception))


class CardDAVTests(unittest.TestCase):
    def test_every_card_without_its_data_fails_naming_the_status(self):
        gone = (
            f'<d:multistatus xmlns:d="DAV:"><d:response><d:href>{HOME}c/gone.vcf'
            "</d:href><d:status>HTTP/1.1 404 Not Found</d:status></d:response>"
            "</d:multistatus>"
        ).encode()
        no_href = (
            b'<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
            b"<d:response><d:propstat><d:prop><card:address-data>BEGIN:VCARD"
            b"</card:address-data></d:prop><d:status>HTTP/1.1 200 OK</d:status>"
            b"</d:propstat></d:response></d:multistatus>"
        )
        for body, status in (
            (failed_card("HTTP/1.1 500 Internal Server Error"), "HTTP 500"),
            (failed_card("HTTP/1.1 403 Forbidden"), "HTTP 403"),
            (gone, "HTTP 404"),
            (no_href, "HTTP 200"),
        ):
            with (
                self.subTest(status=status),
                self.assertRaises(IntegrationError) as caught,
            ):
                carddav.cards(body)
            self.assertIn(f"({status})", str(caught.exception))
        # The book's own response, whatever its status, is not a card.
        self.assertEqual(
            carddav.cards(failed_card("HTTP/1.1 200 OK"))[0].href,
            HOME + "contacts/lost.vcf",
        )

    def test_a_redirect_or_an_error_status_is_never_read(self):
        for status, expected in (
            (301, "HTTP 301, a redirect"),
            (308, "HTTP 308"),
            (200, "HTTP 200"),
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
                carddav.cards(body)
        for body in (b"not xml", b'<d:error xmlns:d="DAV:"/>'):
            with self.assertRaises(IntegrationError):
                carddav.cards(body)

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


class VCardTests(unittest.TestCase):
    def test_unfolding_is_linear_in_the_text(self):
        folds = 200_000
        text = "BEGIN:VCARD\nNOTE:x" + "\n y" * folds + "\nEND:VCARD\n"
        started = time.monotonic()
        (note,) = vcard.properties(text)
        # Quadratic joining would copy about 20 GB here; linear takes well
        # under a second.
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(note.value, "x" + "y" * folds)

    def test_lines_unfold_and_values_keep_what_is_written(self):
        text = (
            "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Lee\r\n\tExample\r\n"
            'N:Example;Lee;;;\r\nEMAIL;PREF=1;TYPE="home,internet":LEE@EXAMPLE.ORG\r\n'
            "TEL;TYPE=cell;TYPE=voice:+1 (555) 555-0106\r\n"
            "NOTE:a\\nb\\\\c\\,d\\;e \\x\r\nEND:VCARD\r\n"
        )
        fields = vcard.read(text)
        self.assertEqual(fields["fn"], "LeeExample")
        self.assertEqual(
            (fields["given_name"], fields["family_name"]), ("Lee", "Example")
        )
        self.assertEqual(
            fields["emails"], [{"value": "LEE@EXAMPLE.ORG", "types": "home,internet"}]
        )
        self.assertEqual(
            fields["phones"], [{"value": "+1 (555) 555-0106", "types": "cell,voice"}]
        )
        self.assertEqual(vcard.unescape("a\\nb\\\\c\\,d\\;e \\x"), "a\nb\\c,d;e \\x")
        prop = vcard.content_line("X-A;LABEL=\"x: ^'y^' ^^ ^n\";Q=1,2:v:w")
        self.assertEqual(prop.value, "v:w")
        self.assertEqual(prop.params, {"LABEL": ['x: "y" ^ \n'], "Q": ["1", "2"]})

    def test_what_is_not_one_card_is_refused(self):
        for text in (
            "",
            "FN:No card",
            "BEGIN:VCARD\nFN:Unfinished\n",
            " BEGIN:VCARD\nEND:VCARD",
            "BEGIN:VCARD\nFN without a colon\nEND:VCARD",
            "BEGIN:VCARD\nF N:Space\nEND:VCARD",
            'BEGIN:VCARD\nX;P="open:value\nEND:VCARD',
            "BEGIN:VCARD\nBEGIN:VCARD\nEND:VCARD\nEND:VCARD",
        ):
            with self.subTest(text=text), self.assertRaises(vcard.VCardError):
                vcard.read(text)


if __name__ == "__main__":
    unittest.main()
