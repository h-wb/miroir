"""Nextcloud address books (CardDAV) definition and lazy execution hooks."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from src.integrations import checks
from src.integrations.contracts import (
    CredentialField,
    Fetch,
    IntegrationDefinition,
    ResourceDefinition,
)
from src.kernel.models import StrictModel


class NextcloudContactsSettings(StrictModel):
    url: str = Field(
        title="Nextcloud address",
        description="The server's base URL, http or https, with no path "
        "(e.g. https://nextcloud.example)",
    )
    username: str = Field(
        min_length=1,
        title="Username",
        description="The Nextcloud user whose address books are read",
    )

    @field_validator("url")
    @classmethod
    def server_root(cls, value: str) -> str:
        parts = urlsplit(value.strip())
        if (
            parts.scheme.lower() not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "expected the server's base URL, http or https, with no path"
            )
        return f"{parts.scheme.lower()}://{parts.netloc}"

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
        if value.strip() != value or "/" in value or not value.strip():
            raise ValueError("expected a Nextcloud username")
        return value


@contextmanager
def open_fetch(settings: Any, credentials: dict[str, str]) -> Iterator[Any]:
    from dlt.sources.helpers.requests import Client

    from src.integrations.nextcloud_contacts.source import nextcloud_contacts_source

    with Client(raise_for_status=False).session as session:
        yield nextcloud_contacts_source(
            url=settings.url,
            username=settings.username,
            app_password=credentials["app_password"],
            session=session,
        )


DEFINITION = IntegrationDefinition(
    name="nextcloud_contacts",
    title="Nextcloud contacts",
    settings_model=NextcloudContactsSettings,
    credentials=(
        CredentialField(
            "app_password",
            "App password",
            "Nextcloud → Personal settings → Security → Devices & sessions → "
            "Create new app password. Not the account's own password.",
        ),
    ),
    resources=(
        ResourceDefinition(
            "cards",
            "Cards",
            "Every card of every address book the user can see, with its raw text.",
            record_kind="snapshot",
            history="Each sync replaces the cards: a deleted contact disappears.",
        ),
    ),
    fetch=Fetch(
        "Connect your account",
        "Miroir reads your address books over CardDAV with an app password.",
        open_fetch,
    ),
    check=checks.nextcloud_contacts,
    # A build while a sync loads must still see the previous cards: the swap is
    # one transaction (docs/sources/nextcloud-contacts.md).
    replace_strategy="insert-from-staging",
)
