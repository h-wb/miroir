"""Nextcloud address books as raw cards, through CardDAV."""

import logging
import re
from collections.abc import Iterator, Sequence
from hashlib import sha256
from typing import Any

import dlt
import vobject
from dlt.extract import DltResource
from dlt.extract.hints import TResourceNestedHints
from vobject.base import VObjectError
from vobject.vcard import VCard3_0

from src.integrations.errors import IntegrationError
from src.integrations.nextcloud_contacts import carddav

log = logging.getLogger(__name__)
FIELDS = ("fn", "given_name", "family_name", "nickname", "organization", "rev")
_BOUNDARY = re.compile(r"^(BEGIN|END):VCARD\r?(?:\n|$)", re.IGNORECASE | re.MULTILINE)


def card_texts(export: str) -> Iterator[str]:
    """Slice the export without changing its line endings or unfolding lines."""
    start = None
    end = 0
    for marker in _BOUNDARY.finditer(export):
        if marker[1].upper() == "BEGIN":
            if start is not None:
                yield export[start : marker.start()]  # a card missing its END
            elif export[end : marker.start()].strip():
                raise IntegrationError(
                    "Unexpected data in Nextcloud vCard export", "unexpected_response"
                )
            start = marker.start()
        elif start is not None:
            end = marker.end()
            yield export[start:end]
            start = None
    if start is not None:
        yield export[start:]
    elif export[end:].strip():
        raise IntegrationError(
            "Unexpected data in Nextcloud vCard export", "unexpected_response"
        )


# Every scalar column is text as written: dlt would otherwise read a REV that
# looks like a timestamp as one, and leave out a column no card fills. A dict
# per column: dlt writes into the hints it is given.
def _text(*names: str, nullable: bool = True) -> dict[str, Any]:
    return {
        name: {"name": name, "data_type": "text", "nullable": nullable}
        for name in names
    }


def _columns() -> dict[str, Any]:
    return {
        **_text("address_book", "uid", nullable=False),
        **_text(*FIELDS, "vcard"),
    }


def _nested() -> dict[str | Sequence[str], TResourceNestedHints]:
    return {
        "emails": {"columns": _text("value", "types")},
        "phones": {"columns": _text("value", "types")},
    }


def _text_value(value: Any) -> str:
    return ",".join(value) if isinstance(value, list) else str(value)


def _fields(raw: str) -> dict[str, Any]:
    # vobject only registers vCard 3.0. Apply its shared text/name/ORG
    # behavior explicitly for other versions, leaving the raw slice untouched.
    (card,) = vobject.readComponents(raw, transform=False)
    if card.behavior is None:
        card.setBehavior(VCard3_0)
    card.transformChildrenToNative()

    def first(name: str) -> Any:
        line = getattr(card, name, None)
        return line.value if line is not None else None

    def addresses(name: str) -> list[dict[str, str | None]]:
        return [
            {
                "value": _text_value(line.value),
                "types": ",".join(line.params.get("TYPE", line.singletonparams))
                or None,
            }
            for line in card.contents.get(name, ())
        ]

    names, org = first("n"), first("org")
    return {
        **{
            name: _text_value(value) if (value := first(name)) is not None else None
            for name in ("uid", "fn", "nickname", "rev")
        },
        "given_name": _text_value(names.given) if names is not None else None,
        "family_name": _text_value(names.family) if names is not None else None,
        "organization": _text_value(org[0]) if org else None,
        "emails": addresses("email"),
        "phones": addresses("tel"),
    }


@dlt.source(name="nextcloud_contacts")
def nextcloud_contacts_source(
    url: str, username: str, app_password: str, session: Any
) -> DltResource:
    """Every card of every address book the user can see, as one snapshot."""

    # replace: each run is the whole address book, so a deleted card is gone.
    @dlt.resource(
        name="cards",
        write_disposition="replace",
        primary_key=("address_book", "uid"),
        columns=_columns(),
        nested_hints=_nested(),
    )
    def cards() -> Iterator[dict[str, Any]]:
        total = unreadable = missing_uid = 0
        books = carddav.list_books(session, url, username, app_password)
        for book in books:
            for raw in card_texts(
                carddav.export_book(session, book, username, app_password)
            ):
                try:
                    fields = _fields(raw)
                except (VObjectError, ValueError, LookupError):
                    unreadable += 1
                    fields = dict.fromkeys(FIELDS)
                total += 1
                if not fields.get("uid"):
                    missing_uid += 1
                    fields["uid"] = "sha256:" + sha256(raw.encode("utf-8")).hexdigest()
                yield {"address_book": book.name, **fields, "vcard": raw}
        if unreadable:
            log.warning(
                "Nextcloud contacts: %d of %d cards could not be read; "
                "they are loaded with their raw text only",
                unreadable,
                total,
            )
        if missing_uid:
            log.warning(
                "Nextcloud contacts: %d of %d cards used a raw-text UID",
                missing_uid,
                total,
            )
        log.info("Nextcloud contacts: %d cards in %d address books", total, len(books))

    return cards
