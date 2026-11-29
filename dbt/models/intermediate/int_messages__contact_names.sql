{{ config(materialized='view', enabled=var('miroir_namespace', none) is not none) }}
-- Where contacts meet Messages: one row per person of Messages (handle, under
-- messages_address) whom the address book names. Each email and phone of a
-- card (stg_nextcloud_contacts__addresses) is a handle under that rule, named
-- as its card is (stg_nextcloud_contacts__cards). A handle that cards name
-- differently gets no name and is left out (decision 038's ambiguity rule,
-- which the collector applied before); cards that agree are one name. The
-- messages package and the timeline's people take names from here only.
-- A view: a build reads the address book as it is at that moment.
with named as (
    select {{ messages_address('a.value') }} as handle, c.display_name
    from {{ ref('stg_nextcloud_contacts__addresses') }} a
    join {{ ref('stg_nextcloud_contacts__cards') }} c using (card_id)
    where c.display_name is not null
)
select handle, min(display_name) as display_name
from named
group by 1
having count(distinct display_name) = 1
