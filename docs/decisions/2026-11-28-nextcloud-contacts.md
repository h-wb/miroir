---
area: "[[Homelab]]"
categories:
  - "[[Decisions]]"
summary: "Contact names for the messages and timeline packages come from the owner's Nextcloud address books, loaded raw over CardDAV by a new connector, instead of the names the collector matched on a Mac; the ambiguity rule moves to dbt."
topics:
  - "[[Warehouse]]"
created: 2026-11-28T12:00
---

# Contact names come from Nextcloud

Status: accepted, 2026-11-28. Revises the contact names of the
[038 follow-up](../miroir/decisions.md#038-follow-up--apple-messages-attachment-uploads-and-contact-names)
and where the messages package (041) and the timeline's `people` (040, phase
2a) read them.

## Why

The collector's names came from the address book databases of the Mac it runs
on. That needs a Mac, and a Mac whose address book is complete; the owner's one
address book is in Nextcloud, synced to every device. Reading it there gives the
same names to every device's messages, with no Mac in the loop.

## The decision

**A pulled connector, `nextcloud_contacts`**, loads the address books over
CardDAV ([Nextcloud contacts](../sources/nextcloud-contacts.md)): all the books
the configured user can see. One `PROPFIND` lists the books, then a Nextcloud
`GET ?export` fetches each one. `vobject` reads the cards independently so an
unreadable card keeps its raw text without stopping the rest of the export.
There is one row per card, keyed by (`address_book`, `uid`), with the original
export slice and the fields
extracted as written (`uid`, `fn`, the parts of `N`, `nickname`, the first part
of `ORG`, `rev`, every email and phone with its types). Nothing is normalised or
matched in Python (the *ELT* rule of the
[package split](2026-11-25-package-split.md#elt)). The base URL is connection
configuration: in the installation an in-cluster address the operator sets.
A missing or unreadable UID is replaced by a key hashed from the raw card.

**Replace, not merge.** Each sync is a snapshot of the address books, so a
deleted contact is gone at the next sync. Old names are not history worth
keeping, unlike messages, and a merge would keep a deleted card for ever.

**The replacement is atomic for readers.** dlt's default replace on Postgres,
`truncate-and-insert`, empties the tables when a load starts; the messages
package builds about every ten minutes while Messages arrive, so a build during
a sync would publish every contact without a name. The flow's Postgres
destination uses `replace_strategy="insert-from-staging"`: the
snapshot is loaded beside the tables and swapped into `cards` and its child
tables in one transaction. For the same reason the sync fails, rather than
drop a book's contacts, when its export request fails.

**Names come from Nextcloud only.** The `messages` and `timeline` packages get
an optional input role `contacts`, accepting a `nextcloud_contacts` connection.
`apple_messages.contacts` stays as a raw table (a persistent identity), but no
model reads it any more, and `stg_apple_messages__contacts` is removed. The
collector's `names` option stays; turning it off is the installation's choice.

**Contacts are their own source; one model meets Messages.** The staging
models of the address book know nothing of Messages:
`stg_nextcloud_contacts__cards` gives each card its name (the `contact_name`
macro: nickname, else given and family names, else organization, else `FN`) and
`stg_nextcloud_contacts__addresses` each email and phone as written. Matching
is one intermediate model, `int_messages__contact_names`: each address is a
handle under `messages_address`, as before, and the messages package and the
timeline's `people` read names from it only. A test keeps the layers apart
(`tests/test_nextcloud_contacts.py`, `LayersTests`).

**The ambiguity rule moves to dbt**, into that model: where cards that share a
handle name it differently, it gets no name, as the collector did before by
sending none. The models read the tables as they are: with the atomic swap they
always hold one whole snapshot, and waiting for dlt to list the load as
complete (as the timeline does for incremental sources, `timeline_completed`)
would hide the new snapshot between the swap and that row. They are empty when
the input is not linked.

`people` in the timeline keeps its meaning, a person who appears in Messages:
an address book entry that nobody in Messages has is not a row there. Before,
the collector sent only names that matched a handle, so this is the same set.
Output columns do not change.

## What an operator does

1. Create a Nextcloud app password for the user, then a `nextcloud_contacts`
   connection with the in-cluster `url`, the `username` and the app password,
   on a schedule (daily is plenty).
2. Link it as the `contacts` input of the `messages` analysis and of the
   `timeline` analysis.
3. Turn off the collector's Apple Messages `names` option.

Linking changes each analysis's build, which then shows as stale; the
connection's first sync builds both analyses, and a normal build is enough. No
full refresh is needed: the messages package rebuilds every table each time, and
the timeline rebuilds `people` at every build and resolves every name through it.
Until the link is made, both packages build with no names, a person shown as
their number or address as written.

## Rejected

- **Keeping the collector's names beside Nextcloud's**, one as a fallback for
  the other: two sources that disagree would need their own ambiguity rule, and
  the collector's names would keep a Mac in the loop.
- **Matching in the connector**, sending only names for known handles as the
  collector did: that is a business rule in a connector, and the connector does
  not know the handles. The connector loads the cards; dbt matches.
