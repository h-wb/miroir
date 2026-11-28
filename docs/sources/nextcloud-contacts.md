---
area: "[[Homelab]]"
categories:
  - "[[Resources]]"
reviewed: 2026-11-28
summary: How the Nextcloud contacts connector loads every card of the owner's address books over CardDAV, its tables, its settings and app password, and how the messages and timeline packages take contact names from it.
topics:
  - "[[Warehouse]]"
created: 2026-11-28T12:00
---

# Nextcloud contacts

Every card of every address book the configured Nextcloud user can see, as
Nextcloud holds it. The address book is shared by every device, so names no
longer need a Mac
([Contact names come from Nextcloud](../decisions/2026-11-28-nextcloud-contacts.md)).

- **Integration**: `nextcloud_contacts`, fetched on a connection's schedule.
  The connections configured today are listed in the interface and by
  `miroir connections`.
- **Code**: [`src/integrations/nextcloud_contacts/`](../../src/integrations/nextcloud_contacts/)
- **Raw tables**: `cards`, `cards__emails`, `cards__phones`
- **Packages**: the `contacts` input of `messages` and `timeline`, for contact
  names. It has no package of its own.

## Extraction

Two kinds of HTTP request, with Basic authentication:

1. A `PROPFIND` of depth 1 on `{url}/remote.php/dav/addressbooks/users/{username}/`
   lists the address books: every child whose `resourcetype` is `addressbook`.
   That includes the books Nextcloud makes itself when they are there (recently
   contacted, the instance's system address book): every book the user sees
   counts.
2. One `GET {book url}?export` per book returns all its cards as `text/vcard`
   via Nextcloud's `VCFExportPlugin`.

The PROPFIND answer is read with the standard library's XML parser and any document
type declaration is refused, so no entity is ever expanded. Requests go through
dlt's HTTP client, as the other pulled connectors' do: its timeout (60 s) and
its retries of server errors. The password goes to `url` only:

- Redirects are never followed (`allow_redirects=False`); a 3xx answer fails
  the sync and says its status, so Basic authentication reaches no other origin
  or scheme. A book listed on another server is refused.
- An answer is read in chunks and refused past 50 MB (`MAX_ANSWER`), or at once
  when its `Content-Length` says more.
- An HTTP error fails the sync and names the status. Skipping a failed book
  would delete its contacts from the snapshot.

The connector slices the export at `BEGIN:VCARD` and `END:VCARD` lines and
reads each card with `vobject.readComponents`. A malformed card cannot stop
the parser from reading the next one. The raw text is the original export
slice, including its line endings and folds, not a reserialization.

Values are extracted as written: nothing is normalised, matched or dropped in
Python. Matching an address to a person, the name rule and ambiguity are dbt's
(below).

## Tables

One resource, `cards`, with write disposition `replace`: each sync is a snapshot
of the address books, so a deleted contact disappears at the next sync. Its
primary key is (`address_book`, `uid`).

The flow's Postgres destination sets dlt's `replace_strategy` to
`insert-from-staging`: a sync writes the new snapshot to the
dataset's `_staging` dataset, then replaces `cards` and both child tables from
it in one transaction. A reader, such as a messages build while a sync loads,
sees the whole previous snapshot or the whole new one, never empty tables. A
load that fails before the swap leaves the previous snapshot. dlt's default on
Postgres, `truncate-and-insert`, would empty the tables at the start of the
load.

| Table | Columns |
| --- | --- |
| `cards` | `address_book` (the book's path name, such as `contacts`), `uid`, `fn`, `given_name` and `family_name` (the second and first parts of `N`), `nickname`, `organization` (the first part of `ORG`), `rev`, and `vcard`, the card's raw text |
| `cards__emails` | One row per `EMAIL` of a card: `value`, `types` (its `TYPE` values joined by commas, as written), `_dlt_parent_id` (the card's `_dlt_id`), `_dlt_list_idx` |
| `cards__phones` | The same for each `TEL` |

Every contact field is text: a `REV` that looks like a time stays as written.
Unreadable cards keep their raw `vcard` and have null extracted fields. Any
card without a usable `UID`, including unreadable cards, gets a `sha256:` key
from its raw text. The sync logs both counts.

## Settings and credentials

- `url`: the Nextcloud base URL, `http` or `https`, with no path beyond the
  server root (`https://nextcloud.example`). In the installation it is the
  in-cluster address, set by the operator; it is not in this repo.
- `username`: the Nextcloud user whose address books are read.
- Credential `app_password`: a Nextcloud app password (Personal settings →
  Security → Devices & sessions → Create new app password), not the account's
  own password. It can be revoked there on its own.

The connection's check signs in once (the `PROPFIND` on the address book home)
and says plainly when Nextcloud refuses the username or the app password, or
has no address books for that user.

## Names in the packages

The address book is a source of its own. Its models know nothing of Messages,
and one model is where contacts meet Messages:

```mermaid
flowchart LR
  raw[cards, cards__emails, cards__phones] --> cards[stg_nextcloud_contacts__cards]
  raw --> addresses[stg_nextcloud_contacts__addresses]
  cards --> names[int_messages__contact_names]
  addresses --> names
  names --> messages[messages package: conversations, messages, reactions, participants]
  names --> people[timeline: people]
```

- `stg_nextcloud_contacts__cards`: one row per card, `card_id`, `address_book`,
  `uid` and its `display_name`: its nickname, else its first and last
  name, else its organization, else its `FN` (the `contact_name` macro in
  `dbt/macros/contacts.sql`), null when it has none.
- `stg_nextcloud_contacts__addresses`: one row per email and phone of a card,
  as written: `card_id`, `kind` (`email` or `phone`), `value`, `types`.
- `int_messages__contact_names`: one row per person of Messages the address
  book names, `handle` and `display_name`. Each address is a handle under
  `messages_address`, the rule Messages' handles are matched by: an email in
  lower case, a number by its digits with a leading 1 dropped from eleven.
  Where cards that share a handle name it differently, it gets no name
  (decision 038's ambiguity rule, which the collector applied before); cards
  that agree are one name.

All three are views, read as the tables are. They do not wait for `_dlt_loads`
to list the load as complete: the swap above makes the tables one whole
snapshot at every moment, and that row is written after the swap.

The messages package's `conversations`, `messages`, `reactions` and
`participants`, and the timeline's `people`, take names from
`int_messages__contact_names` only. Without a linked `contacts` input it is
empty, and a person is their number or address as written.
