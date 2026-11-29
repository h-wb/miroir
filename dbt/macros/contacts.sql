{# The rules of address book data (docs/decisions/2026-11-28-nextcloud-contacts.md),
   for the contacts staging models. Nothing here knows of Messages: matching a
   contact to a person of Messages is int_messages__contact_names. #}

{# A card's name: its nickname, else its first and last name, else its
   organization, else its formatted name (FN); null when it has none. #}
{% macro contact_name(given_name, family_name, nickname, organization, formatted_name) -%}
    coalesce(
        nullif(btrim({{ nickname }}), ''),
        nullif(btrim(concat_ws(' ', btrim({{ given_name }}), btrim({{ family_name }}))), ''),
        nullif(btrim({{ organization }}), ''),
        nullif(btrim({{ formatted_name }}), '')
    )
{%- endmacro %}
