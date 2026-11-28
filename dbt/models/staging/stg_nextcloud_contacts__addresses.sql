{{ config(enabled=var('miroir_namespace', none) is not none) }}
-- One row per email and phone of a card (stg_nextcloud_contacts__cards), as
-- written: kind ('email' or 'phone'), value, and its TYPE values. Empty values
-- are left out. Read as the cards are: one whole snapshot at every moment.
with addresses as (
    select _dlt_parent_id, 'email' as kind, value, types from (
        {{ optional_input('nextcloud_contacts', 'cards__emails', {
            '_dlt_parent_id': 'text', 'value': 'text', 'types': 'text'
        }, ['_dlt_parent_id']) }}
    ) e
    union all
    select _dlt_parent_id, 'phone' as kind, value, types from (
        {{ optional_input('nextcloud_contacts', 'cards__phones', {
            '_dlt_parent_id': 'text', 'value': 'text', 'types': 'text'
        }, ['_dlt_parent_id']) }}
    ) p
)
select _dlt_parent_id as card_id, kind, value, types
from addresses
where btrim(value) <> ''
