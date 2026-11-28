"""A synthetic Nextcloud CardDAV server at the requests transport boundary.

`with FakeNextcloud(...).patch():` routes every requests session to it. It answers the
PROPFIND on the address book home and each book's REPORT, from the recorded
synthetic answers in tests/fixtures/nextcloud_contacts or from cards given as
vCard text. Every name, address and number is invented.
"""

import io
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape

import requests
from requests.hooks import dispatch_hook

FIXTURES = Path(__file__).parent / "fixtures" / "nextcloud_contacts"
BASE_URL = "https://nextcloud.example"
USERNAME = "example_user"
PASSWORD = "synthetic-app-password"
HOME = f"/remote.php/dav/addressbooks/users/{USERNAME}/"


def connection(connection_id="contacts", **settings):
    return {
        "id": connection_id,
        "integration": "nextcloud_contacts",
        "settings": {"url": BASE_URL, "username": USERNAME, **settings},
        "credentials": {"app_password": {"provider": "env", "key": "UNUSED"}},
    }


def vcard(uid, *lines, version="3.0"):
    """One card's text: its UID, then the given content lines."""
    return "\n".join(
        ("BEGIN:VCARD", f"VERSION:{version}", f"UID:{uid}", *lines, "END:VCARD", "")
    )


def multistatus(*responses):
    return (
        '<?xml version="1.0"?>\n<d:multistatus xmlns:d="DAV:" '
        'xmlns:card="urn:ietf:params:xml:ns:carddav">'
        + "".join(responses)
        + "</d:multistatus>"
    )


def _propstat(prop):
    return (
        f"<d:propstat><d:prop>{prop}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
    )


def books_answer(names):
    home = (
        f"<d:response><d:href>{HOME}</d:href>"
        + _propstat("<d:resourcetype><d:collection/></d:resourcetype>")
        + "</d:response>"
    )
    return multistatus(
        home,
        *(
            f"<d:response><d:href>{HOME}{quote(name)}/</d:href>"
            + _propstat(
                "<d:resourcetype><d:collection/><card:addressbook/></d:resourcetype>"
            )
            + "</d:response>"
            for name in names
        ),
    )


def cards_answer(name, cards):
    return multistatus(
        *(
            f"<d:response><d:href>{HOME}{quote(name)}/card-{n}.vcf</d:href>"
            + _propstat(
                f'<d:getetag>"etag-{n}"</d:getetag>'
                f"<card:address-data>{escape(text)}</card:address-data>"
            )
            + "</d:response>"
            for n, text in enumerate(cards)
        )
    )


class FakeNextcloud:
    """Answers by path; `requests` records (method, path, Depth) of each call."""

    def __init__(self, books=None, *, password=PASSWORD):
        if books is None:  # the recorded answers
            self.answers = {
                ("PROPFIND", HOME): (FIXTURES / "propfind.xml").read_bytes(),
                ("REPORT", HOME + "contacts/"): (
                    FIXTURES / "report_contacts.xml"
                ).read_bytes(),
                ("REPORT", HOME + "work book/"): (
                    FIXTURES / "report_work.xml"
                ).read_bytes(),
            }
        else:
            self.answers = {("PROPFIND", HOME): books_answer(books).encode()}
            for name, cards in books.items():
                self.answers[("REPORT", f"{HOME}{name}/")] = cards_answer(
                    name, cards
                ).encode()
        # The password this server accepts.
        self.authorization = (
            requests.Request("GET", BASE_URL, auth=(USERNAME, password))
            .prepare()
            .headers["Authorization"]
        )
        self.requests = []
        # What each request asked of requests: (allow_redirects, stream).
        self.options = []
        # (method, path) -> (status, headers, body), answered whatever the
        # password: a redirect, an error, an answer too large.
        self.special = {}

    def answer(self, method, path, status, body=b"", headers=None):
        self.special[(method, path)] = (status, headers or {}, body)

    def patch(self):
        """Every requests session talks to this server while it is active."""
        return patch.object(
            requests.Session,
            "send",
            lambda session, request, **kwargs: self.send(request, **kwargs),
        )

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        path = unquote(parts.path)
        self.requests.append((request.method, path, request.headers.get("Depth")))
        self.options.append((kwargs.get("allow_redirects"), kwargs.get("stream")))
        response = requests.Response()
        response.request = request
        response.url = request.url
        body = self.answers.get((request.method, path))
        special = self.special.get((request.method, path))
        if special is not None:
            response.status_code, headers, response._content = special
            response.headers.update(headers)
        elif f"{parts.scheme}://{parts.netloc}" != BASE_URL or body is None:
            response.status_code = 404
            response._content = b""
        elif request.headers.get("Authorization") != self.authorization:
            response.status_code = 401
            response._content = b"<?xml version='1.0'?><error/>"
        else:
            response.status_code = 207
            response.headers["Content-Type"] = "application/xml; charset=utf-8"
            response._content = body
        # As a transport answers: the body is read from `raw`, streamed or not.
        response.raw = io.BytesIO(response._content)
        response._content = False
        return dispatch_hook("response", request.hooks, response, **kwargs)


def credentials(connection):
    """What the runner resolves: the app password for a Nextcloud connection."""
    if connection.integration.name == "nextcloud_contacts":
        return {"app_password": PASSWORD}
    return {}


def sync(miroir, connection_id, books, *, store, **execution):
    """Sync a Nextcloud connection from a server holding these books (name to
    card texts), as its schedule does, building the analyses that link it."""
    from src.control.runner import run_connection

    with FakeNextcloud(books).patch():
        return run_connection(
            miroir,
            connection_id,
            store=store,
            origin="local",
            **{**execution, "resolve_credentials": credentials},
        )
