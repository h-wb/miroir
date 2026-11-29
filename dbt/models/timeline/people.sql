{{ config(
    enabled=var('miroir_namespace', none) is not none,
    materialized='incremental',
    incremental_strategy='timeline_replace',
    grants=timeline_grants(),
    indexes=[{'columns': ['handle'], 'unique': True}],
    post_hook="{{ timeline_exact_acl(true) }}",
) }}
-- One row per person other than me who appears in Messages: listed in a chat
-- or sender of a message. handle is the person (messages_address), the key
-- messages.sender_handle, conversations.participants and a reaction's sender
-- use. name is the address book's, from the Nextcloud input
-- (int_messages__contact_names: its matching and its ambiguity rule),
-- null without one; an address book entry nobody in Messages has is not a
-- person here. written is the handle as Messages writes it (the first in order
-- where it is written several ways); display_name is the name, else the handle
-- as written. A message's sender is shown as the name, else as that message
-- writes the handle (messages.sender_written), as decision 041 does.
--
-- Names are resolved here and nowhere else: a contact renamed later shows on
-- every old message at the next build, and no message row is rewritten. Rebuilt
-- every build: the address book and chat handles are small snapshots read whole
-- (completed loads only), and senders are walked along an index of messages, one
-- probe per distinct sender.
with completed as not materialized (
    {{ timeline_completed('apple_messages') }}
),
names as (
    select handle, display_name as name
    from {{ ref('int_messages__contact_names') }}
),
listed as (
    select {{ messages_address('h.handle') }} as handle, h.handle as written
    from (
        {{ optional_input('apple_messages', 'chat_handles', {
            'chat_guid': 'text', 'handle': 'text', '_dlt_load_id': 'text'
        }, ['chat_guid', 'handle']) }}
    ) h
    where h.handle <> '' and {{ timeline_completed_row('h') }}
),
-- Distinct (sender, as written) pairs, one index probe each.
senders as (
    with recursive walk (handle, written) as (
        (select sender_handle, sender_written from {{ ref('messages') }}
         where sender_handle is not null order by 1, 2 limit 1)
        union all
        select n.sender_handle, n.sender_written
        from walk w
        cross join lateral (
            select m.sender_handle, m.sender_written from {{ ref('messages') }} m
            where m.sender_handle is not null
                and (m.sender_handle, m.sender_written) > (w.handle, w.written)
            order by 1, 2 limit 1
        ) n
    )
    select handle, written from walk
),
seen as (
    select handle, min(written) as written
    from (select * from listed union all select * from senders) s
    group by 1
)
select
    s.handle,
    n.name,
    s.written,
    coalesce(n.name, s.written) as display_name
from seen s
left join names n on n.handle = s.handle
