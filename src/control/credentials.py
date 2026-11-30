"""Logins kept in the metadata store: tokens, sessions and delivery tokens
([Credentials and permissions](../../docs/decisions/2026-11-29-credentials.md)).

What a permission is comes from the kernel's catalogue (`src.kernel.permissions`);
this keeps who holds which. It is the shell's `CredentialStore` on `serve`, and
what the credentials page, the API and the CLI manage. It never needs the whole
configuration: the installation's id is read once, from the file alone, so a
configuration that does not load still lets the administrator log in to fix it.
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.control.config import ConfigurationError, load_miroir_id
from src.control.operations import MetadataStore
from src.kernel.errors import OperationError
from src.kernel.permissions import CredentialRecord, check_grant

# Secrets say what they are, so a log or a secret scanner can tell them apart.
# Delivery tokens made before these prefixes have none and are still accepted.
TOKEN_PREFIX = "miroir_tok_"
SESSION_PREFIX = "miroir_ses_"
DELIVERY_PREFIX = "miroir_dlv_"
SESSION_DAYS = 30


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def expiry_in_days(days: int | None) -> datetime | None:
    if days is None:
        return None
    if days < 1:
        raise OperationError("Credential expiry must be a positive number of days")
    try:
        return datetime.now(timezone.utc) + timedelta(days=days)
    except OverflowError:
        raise OperationError("Credential expiry is too far in the future") from None


class Credentials:
    def __init__(self, store: MetadataStore, config_path: Path) -> None:
        self.store = store
        self.config_path = config_path
        self._miroir_id: str | None = None

    def miroir_id(self) -> str:
        """The installation's id, read once: it never changes."""
        if self._miroir_id is None:
            self._miroir_id = load_miroir_id(self.config_path)
        return self._miroir_id

    def _known_id(self) -> str | None:
        try:
            return self.miroir_id()
        except ConfigurationError:
            return None

    @staticmethod
    def _record(row: dict | None) -> CredentialRecord | None:
        if row is None:
            return None
        return CredentialRecord(row["id"], row["kind"], tuple(row["permissions"]))

    # ---- The shell's CredentialStore -------------------------------------------

    def check(self, secret: str, kinds: tuple[str, ...]) -> CredentialRecord | None:
        miroir_id = self._known_id()
        if miroir_id is None:
            return None
        return self._record(
            self.store.check_credential(miroir_id, digest(secret), kinds)
        )

    def active(self, credential_id: str) -> CredentialRecord | None:
        miroir_id = self._known_id()
        if miroir_id is None:
            return None
        return self._record(self.store.active_credential(miroir_id, credential_id))

    def create_session(self, permissions: tuple[str, ...]) -> tuple[str, str] | None:
        miroir_id = self._known_id()
        if miroir_id is None:
            return None
        row, secret = self._create(
            miroir_id,
            "Browser session",
            "session",
            permissions,
            datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS),
            SESSION_PREFIX,
        )
        return row["id"], secret

    def revoke(self, credential_id: str) -> None:
        if not self.store.revoke_credential(self.miroir_id(), credential_id):
            raise OperationError("Unknown credential")

    def touch(self, credential_id: str) -> None:
        miroir_id = self._known_id()
        if miroir_id is not None:
            self.store.touch_credential(miroir_id, credential_id)

    # ---- Management: the page, the API and the CLI -------------------------------

    def records(self) -> list[dict]:
        """Every credential, sessions included; never a secret or a digest."""
        return self.store.list_credentials(self.miroir_id())

    def create(
        self,
        name: str,
        permissions: list[str],
        expires_at: datetime | None = None,
    ) -> dict:
        """A `token` credential, its secret in the answer, once."""
        name = name.strip()
        if not name or len(name) > 128 or not name.isprintable():
            raise OperationError(
                "Credential name must be 1 to 128 printable characters"
            )
        chosen = check_grant(permissions)
        if expires_at is not None:
            if expires_at.utcoffset() is None:
                raise OperationError("Credential expiry must include a timezone")
            expires_at = expires_at.astimezone(timezone.utc)
        row, secret = self._create(
            self.miroir_id(), name, "token", chosen, expires_at, TOKEN_PREFIX
        )
        return {**row, "secret": secret}

    def _create(
        self,
        miroir_id: str,
        name: str,
        kind: str,
        permissions: tuple[str, ...],
        expires_at: datetime | None,
        prefix: str,
    ) -> tuple[dict, str]:
        secret = new_secret(prefix)
        row = self.store.create_credential(
            miroir_id,
            name=name,
            kind=kind,
            permissions=list(permissions),
            expires_at=expires_at,
            secret_hash=digest(secret),
        )
        return row, secret
