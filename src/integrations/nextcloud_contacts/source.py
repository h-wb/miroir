"""Nextcloud address books as raw cards, through CardDAV."""

import logging
from collections.abc import Iterator, Sequence
from typing import Any

import dlt
from dlt.extract import DltResource
from dlt.extract.hints import TResourceNestedHints

from src.integrations.nextcloud_contacts import carddav, vcard

log = logging.getLogger(__name__)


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
        **_text("address_book", "href", nullable=False),
        **_text("etag", *vcard.FIELDS, "vcard"),
    }


def _nested() -> dict[str | Sequence[str], TResourceNestedHints]:
    return {
        "emails": {"columns": _text("value", "types")},
        "phones": {"columns": _text("value", "types")},
    }


def card_row(book: str, card: carddav.Card) -> tuple[dict[str, Any], bool]:
    """A card's row, and whether its text was read. One that cannot be is kept
    with its raw text and no fields."""
    try:
        fields = vcard.read(card.vcard) if card.vcard is not None else None
    except vcard.VCardError:
        fields = None
    row = {
        "address_book": book,
        "href": card.href,
        "etag": card.etag,
        **dict.fromkeys(vcard.FIELDS),
        "emails": [],
        "phones": [],
        **(fields or {}),
        "vcard": card.vcard,
    }
    return row, fields is not None


@dlt.source(name="nextcloud_contacts")
def nextcloud_contacts_source(
    url: str, username: str, app_password: str, session: Any
) -> DltResource:
    """Every card of every address book the user can see, as one snapshot."""

    # replace: each run is the whole address book, so a deleted card is gone.
    @dlt.resource(
        name="cards",
        write_disposition="replace",
        primary_key=("address_book", "href"),
        columns=_columns(),
        nested_hints=_nested(),
    )
    def cards() -> Iterator[dict[str, Any]]:
        total = unreadable = 0
        books = carddav.list_books(session, url, username, app_password)
        for book in books:
            for card in carddav.list_cards(session, book, username, app_password):
                row, read = card_row(book.name, card)
                total += 1
                unreadable += not read
                yield row
        if unreadable:
            log.warning(
                "Nextcloud contacts: %d of %d cards could not be read; "
                "they are loaded with their raw text only",
                unreadable,
                total,
            )
        log.info("Nextcloud contacts: %d cards in %d address books", total, len(books))

    return cards
