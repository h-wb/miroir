{{ config(enabled=var('miroir_namespace', none) is not none) }}
-- One row per card of the Nextcloud address books, with its name (contact_name:
-- nickname, else first and last name, else organization, else FN; null when it
-- has none). Address book data only: matching a card to a person of Messages
-- is int_messages__contact_names.
-- The cards are read as they are, whichever load wrote them. Each sync replaces
-- them with dlt's insert-from-staging (set on the flow's destination): the
-- new snapshot is loaded beside the tables and swapped into cards and both
-- child tables in one transaction, so a reader sees the whole previous
-- snapshot or the whole new one, and a load that fails leaves the previous one.
-- Reading only loads _dlt_loads lists as complete would hide the new snapshot
-- between the swap and that row. Empty when no Nextcloud connection is linked.
select
    _dlt_id as card_id,
    address_book,
    uid,
    {{ contact_name('given_name', 'family_name', 'nickname', 'organization', 'fn') }} as display_name
from (
    {{ optional_input('nextcloud_contacts', 'cards', {
        '_dlt_id': 'text', 'address_book': 'text', 'uid': 'text',
        'fn': 'text', 'given_name': 'text', 'family_name': 'text',
        'nickname': 'text', 'organization': 'text'
    }, ['_dlt_id']) }}
) c
