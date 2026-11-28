"""A small vCard reader (RFC 6350, and the 3.0 and 2.1 forms Nextcloud keeps).

It unfolds lines, reads each property's group, name, parameters and value, and
resolves the standard escapes. Values are taken as written: nothing is
normalised, matched or dropped beyond what is listed in `FIELDS` (the raw text
stays beside them). Quoted-printable values of vCard 2.1 are not decoded.
"""

import re
from dataclasses import dataclass, field
from typing import Any

# The fields a card's row carries, beside its raw text.
FIELDS = (
    "uid",
    "fn",
    "given_name",
    "family_name",
    "nickname",
    "organization",
    "rev",
)
_NAME = re.compile(r"(?:[A-Za-z0-9-]+\.)?([A-Za-z0-9-]+)")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_ESCAPES = {"n": "\n", "N": "\n", "\\": "\\", ",": ",", ";": ";", ":": ":"}
_CARET = {"n": "\n", "^": "^", "'": '"'}


class VCardError(ValueError):
    """The text is not one vCard this reader understands."""


@dataclass(frozen=True)
class Property:
    name: str  # upper case, without its group
    value: str  # as written: escapes not resolved
    params: dict[str, list[str]] = field(default_factory=dict)  # upper-case names


def unfold(text: str) -> list[str]:
    """Content lines: a line starting with a space or a tab continues the last.
    Each line's parts are joined once, so unfolding is linear in the text."""
    lines: list[list[str]] = []
    for line in _LINE_BREAK.split(text):
        if line[:1] in (" ", "\t"):
            if not lines:
                raise VCardError("a continuation line comes first")
            lines[-1].append(line[1:])
        elif line:
            lines.append([line])
    return ["".join(parts) for parts in lines]


def _split(text: str, separator: str) -> list[str]:
    """Split outside double quotes; the quotes stay."""
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        if char == separator and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if quoted:
        raise VCardError("an unclosed quote")
    parts.append("".join(current))
    return parts


def _parameter_value(text: str) -> str:
    """A parameter value without its quotes, with RFC 6868's ^n, ^^ and ^'."""
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    return re.sub(r"\^([n^'])", lambda m: _CARET[m.group(1)], text)


def _value_start(line: str) -> int:
    """Where the value starts: after the first colon outside a quoted parameter."""
    quoted = False
    for index, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == ":" and not quoted:
            return index
    raise VCardError("a line without a value")


def content_line(line: str) -> Property:
    colon = _value_start(line)
    head, value = line[:colon], line[colon + 1 :]
    name, *raw_params = _split(head, ";")
    matched = _NAME.fullmatch(name)
    if matched is None:
        raise VCardError("a property name that is not one")
    params: dict[str, list[str]] = {}
    for raw in raw_params:
        key, equals, values = raw.partition("=")
        if not equals:
            # vCard 2.1 writes a type alone: TEL;CELL:...
            key, values = "TYPE", raw
        params.setdefault(key.upper(), []).extend(
            _parameter_value(v) for v in _split(values, ",") if v
        )
    return Property(matched.group(1).upper(), value, params)


def unescape(value: str) -> str:
    """A text value with \\n, \\\\, \\, \\; and \\: resolved; any other
    backslash is kept."""
    out, chars = [], iter(value)
    for char in chars:
        if char == "\\":
            following = next(chars, "")
            out.append(_ESCAPES.get(following, "\\" + following))
        else:
            out.append(char)
    return "".join(out)


def components(value: str) -> list[str]:
    """A structured value (N, ORG) split on unescaped semicolons, each resolved."""
    parts, current, chars = [], [], iter(value)
    for char in chars:
        if char == "\\":
            current.append(char + next(chars, ""))
        elif char == ";":
            parts.append(unescape("".join(current)))
            current = []
        else:
            current.append(char)
    parts.append(unescape("".join(current)))
    return parts


def properties(text: str) -> list[Property]:
    """The properties of one card, between its BEGIN and END lines."""
    found = [content_line(line) for line in unfold(text)]
    if (
        len(found) < 2
        or (found[0].name, found[0].value.upper()) != ("BEGIN", "VCARD")
        or (found[-1].name, found[-1].value.upper()) != ("END", "VCARD")
    ):
        raise VCardError("not between BEGIN:VCARD and END:VCARD")
    inner = found[1:-1]
    if any(p.name in ("BEGIN", "END") for p in inner):
        raise VCardError("more than one card")
    return inner


def _first(found: list[Property], name: str) -> Property | None:
    return next((p for p in found if p.name == name), None)


def _addresses(found: list[Property], name: str) -> list[dict[str, Any]]:
    return [
        {
            "value": unescape(p.value),
            "types": ",".join(p.params["TYPE"]) if p.params.get("TYPE") else None,
        }
        for p in found
        if p.name == name
    ]


def read(text: str) -> dict[str, Any]:
    """The fields of one card as written; raises VCardError when it is not one.

    `given_name` and `family_name` are the second and first parts of `N`,
    `organization` the first part of `ORG`; the others are the first of their
    property. `emails` and `phones` list every EMAIL and TEL, each with its
    value and its TYPE values joined by commas, as written.
    """
    found = properties(text)
    fields: dict[str, Any] = dict.fromkeys(FIELDS)
    for name, key in (
        ("UID", "uid"),
        ("FN", "fn"),
        ("NICKNAME", "nickname"),
        ("REV", "rev"),
    ):
        prop = _first(found, name)
        if prop is not None:
            fields[key] = unescape(prop.value)
    names = _first(found, "N")
    if names is not None:
        parts = components(names.value)
        fields["family_name"] = parts[0]
        fields["given_name"] = parts[1] if len(parts) > 1 else None
    organization = _first(found, "ORG")
    if organization is not None:
        fields["organization"] = components(organization.value)[0]
    fields["emails"] = _addresses(found, "EMAIL")
    fields["phones"] = _addresses(found, "TEL")
    return fields
