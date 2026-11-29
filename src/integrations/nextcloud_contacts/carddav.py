"""List CardDAV address books, then GET Nextcloud's vCard export of each book.

XML is read by the standard library's expat with any document type declaration
refused: no entity can be declared, so none is expanded, internal or external
(what defusedxml's `forbid_dtd` does, without adding it as a dependency).
"""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, NoReturn
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat

from src.integrations.errors import IntegrationError

DAV = "{DAV:}"
CARDDAV = "{urn:ietf:params:xml:ns:carddav}"
SERVICE = "Nextcloud"

PROPFIND = b"""<?xml version="1.0" encoding="utf-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop><d:resourcetype/></d:prop>
</d:propfind>
"""
HEADERS = {"Depth": "1", "Content-Type": "application/xml; charset=utf-8"}
# The largest answer read; an address book's export holds every card's text,
# photos included.
MAX_ANSWER = 50 * 1024 * 1024


@dataclass(frozen=True)
class AddressBook:
    name: str  # the last part of its path, as Nextcloud names it
    url: str


def home_url(base_url: str, username: str) -> str:
    return f"{base_url}/remote.php/dav/addressbooks/users/{quote(username, safe='')}/"


class _Refused(Exception):
    pass


def _refuse(*args: Any) -> NoReturn:
    raise _Refused


def parse(content: bytes) -> Element:
    """A multistatus answer as an element tree, names as `{namespace}local`."""
    builder = TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.ExternalEntityRefHandler = _refuse

    def name(raw: str) -> str:
        return "{" + raw if "}" in raw else raw

    parser.StartElementHandler = lambda tag, attrs: builder.start(name(tag), attrs)
    parser.EndElementHandler = lambda tag: builder.end(name(tag))
    parser.CharacterDataHandler = builder.data
    try:
        parser.Parse(content, True)
        root = builder.close()
    except _Refused:
        raise IntegrationError(
            f"{SERVICE} answered with a document type declaration, which is refused",
            "unexpected_response",
        ) from None
    except (expat.ExpatError, AssertionError):
        raise IntegrationError(
            f"{SERVICE} answered with something that is not XML", "unexpected_response"
        ) from None
    if root.tag != f"{DAV}multistatus":
        raise IntegrationError(
            f"{SERVICE} did not answer with a multistatus", "unexpected_response"
        )
    return root


def _read(response: Any) -> bytes:
    """The body, read in chunks and refused past MAX_ANSWER."""
    too_large = IntegrationError(
        f"{SERVICE} answered more than {MAX_ANSWER // (1024 * 1024)} MB; "
        "the sync stops rather than read it",
        "unexpected_response",
    )
    length = str(response.headers.get("Content-Length") or "")
    if length.isdigit() and int(length) > MAX_ANSWER:
        raise too_large
    chunks, size = [], 0
    for chunk in response.iter_content(chunk_size=1024 * 1024):
        size += len(chunk)
        if size > MAX_ANSWER:
            raise too_large
        chunks.append(chunk)
    return b"".join(chunks)


def answer(response: Any) -> bytes:
    """The body of a successful answer; a refusal, a redirect or an error raises.

    Redirects are never followed (requests are sent with allow_redirects off),
    so the password goes to no other origin or scheme."""
    try:
        return _answer(response)
    finally:
        response.close()


def _answer(response: Any) -> bytes:
    if 300 <= response.status_code < 400:
        raise IntegrationError(
            f"{SERVICE} answered HTTP {response.status_code}, a redirect, which is "
            "not followed: check the address",
            "unexpected_response",
        )
    if response.status_code == 401:
        raise IntegrationError(
            f"{SERVICE} refused the username or the app password (HTTP 401)",
            "credentials_rejected",
        )
    if response.status_code == 403:
        raise IntegrationError(
            f"{SERVICE} refused access to these address books (HTTP 403)",
            "credentials_rejected",
        )
    if response.status_code == 404:
        raise IntegrationError(
            f"{SERVICE} has no address books for this username or path (HTTP 404)",
            "unexpected_response",
        )
    if 200 <= response.status_code < 300:
        if response.status_code == 206:
            raise IntegrationError(
                f"{SERVICE} answered HTTP 206 with a partial body",
                "unexpected_response",
            )
        return _read(response)
    if response.status_code >= 400:
        # Keep the HTTP exception for retry and failure classification.
        response.raise_for_status()
    raise IntegrationError(
        f"{SERVICE} answered HTTP {response.status_code}", "unexpected_response"
    )


def _ok(response: Element) -> Iterator[Element]:
    """The props of a response's propstats that hold (status 200)."""
    for propstat in response.iter(f"{DAV}propstat"):
        status = propstat.findtext(f"{DAV}status") or ""
        prop = propstat.find(f"{DAV}prop")
        if " 200 " in f"{status} " and prop is not None:
            yield prop


def _within(base_url: str, url: str) -> str:
    # The password goes only to the configured server.
    if urlsplit(url)[:2] != urlsplit(base_url)[:2]:
        raise IntegrationError(
            f"{SERVICE} pointed to another server", "unexpected_response"
        )
    return url


def address_books(base_url: str, content: bytes) -> list[AddressBook]:
    """The address books a PROPFIND on the home lists (resourcetype addressbook)."""
    books = []
    for response in parse(content).iter(f"{DAV}response"):
        href = (response.findtext(f"{DAV}href") or "").strip()
        if not href or not any(
            prop.find(f"{DAV}resourcetype/{CARDDAV}addressbook") is not None
            for prop in _ok(response)
        ):
            continue
        name = unquote(urlsplit(href).path).rstrip("/").rsplit("/", 1)[-1]
        books.append(AddressBook(name, _within(base_url, urljoin(base_url, href))))
    return books


def list_books(
    session: Any,
    base_url: str,
    username: str,
    password: str,
    timeout: float | None = None,
) -> list[AddressBook]:
    """A fetch leaves the timeout to dlt's session; a check gives its own."""
    response = session.request(
        "PROPFIND",
        home_url(base_url, username),
        data=PROPFIND,
        headers=HEADERS,
        auth=(username, password),
        allow_redirects=False,
        stream=True,
        **({"timeout": timeout} if timeout else {}),
    )
    return address_books(base_url, answer(response))


def export_book(session: Any, book: AddressBook, username: str, password: str) -> str:
    url = urlunsplit(urlsplit(book.url)._replace(query="export", fragment=""))
    response = session.request(
        "GET",
        url,
        auth=(username, password),
        allow_redirects=False,
        stream=True,
    )
    try:
        return answer(response).decode("utf-8")
    except UnicodeDecodeError:
        raise IntegrationError(
            f"{SERVICE} did not answer with a UTF-8 vCard export", "unexpected_response"
        ) from None
