"""The permissions a credential can hold, as one catalogue ([Credentials and
permissions](../../docs/decisions/2026-11-29-credentials.md)).

Every part reads this: the shell checks a route's permission against it, the
control plane checks what a credential may be granted, and the pages and the CLI
list what can be chosen. A route names a `Permission` object, never a string, so
a permission that is not here cannot be required. A new permission is one entry
here and the routes that require it.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from string import Formatter

from src.kernel.errors import OperationError


@dataclass(frozen=True)
class Permission:
    # Its name, as stored and signed: "timeline:read". A scoped permission names
    # its scope in braces, filled from the path of the route that requires it:
    # "deliver:{connection_id}" is "deliver:screen" on a route under
    # /api/connections/screen/.
    name: str
    # Shown where a permission is chosen.
    label: str
    # Names of what it also opens.
    includes: tuple[str, ...] = ()
    # Whether a `token` credential may be made with it, on the credentials
    # page, with the CLI or the API; when not, `refusal` says where instead.
    grantable: bool = True
    refusal: str = ""
    # Whether it opens pages: a credential that holds it can log a browser in
    # and get access tokens, and a session keeps it.
    opens_pages: bool = False

    @property
    def scope(self) -> tuple[str, ...]:
        return tuple(field for _, field, _, _ in Formatter().parse(self.name) if field)

    def of(self, scope: Mapping[str, str]) -> str:
        """Its name for one scope: `deliver:screen`."""
        return self.name.format(**{field: scope[field] for field in self.scope})

    def matches(self, name: str) -> bool:
        if not self.scope:
            return name == self.name
        prefix = self.name.split("{", 1)[0]
        return name.startswith(prefix) and len(name) > len(prefix)


ADMIN = Permission(
    "admin",
    "Administer: configuration, connections, analyses, credentials",
    includes=("timeline:read",),
    opens_pages=True,
)
TIMELINE_READ = Permission(
    "timeline:read", "Read the timeline and its media", opens_pages=True
)
METRICS_READ = Permission("metrics:read", "Read metrics")
DELIVER = Permission(
    "deliver:{connection_id}",
    "Deliver files to one connection",
    grantable=False,
    refusal="Create delivery credentials from a connection's page",
)

CATALOGUE: tuple[Permission, ...] = (ADMIN, TIMELINE_READ, METRICS_READ, DELIVER)


def definition(name: str) -> Permission | None:
    """The catalogue's entry for a held name, scoped or not."""
    return next((p for p in CATALOGUE if p.matches(name)), None)


def allows(held: Iterable[str], wanted: str) -> bool:
    """Whether these held permissions open `wanted`, through what they include."""
    seen: set[str] = set()
    pending = list(held)
    while pending:
        name = pending.pop()
        if name == wanted:
            return True
        if name in seen:
            continue
        seen.add(name)
        found = definition(name)
        if found is not None:
            pending.extend(found.includes)
    return False


def opening_pages(held: Iterable[str]) -> tuple[str, ...]:
    """Of these, the permissions that open pages: what a session keeps."""
    return tuple(
        name
        for name in held
        if (found := definition(name)) is not None and found.opens_pages
    )


def grantable() -> tuple[Permission, ...]:
    """What a `token` credential may be made with, in the catalogue's order."""
    return tuple(p for p in CATALOGUE if p.grantable)


def check_grant(names: Iterable[str]) -> tuple[str, ...]:
    """The names a `token` credential may hold, once each, or an
    OperationError that says why not."""
    chosen = tuple(dict.fromkeys(names))
    if not chosen:
        raise OperationError("Choose at least one permission")
    for name in chosen:
        found = definition(name)
        if found is None:
            raise OperationError(f"Unknown permission: {name}")
        if not found.grantable:
            raise OperationError(found.refusal or f"{name} cannot be granted")
    return chosen


@dataclass(frozen=True)
class CredentialRecord:
    """A stored credential as a check finds it: what the shell needs of it."""

    id: str
    kind: str
    permissions: tuple[str, ...]
