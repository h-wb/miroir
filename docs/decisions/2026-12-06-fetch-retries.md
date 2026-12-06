---
area: "[[Homelab]]"
categories:
  - "[[Decisions]]"
summary: "Every fetch opens its HTTP session in `src/integrations/http.py`, where a connector names the answers its service gives when it means later; the session asks again, and fails the fetch classified if the answer stays."
topics:
  - "[[Warehouse]]"
created: 2026-12-06T21:00
---

# Fetches retry in one place

Status: accepted, 2026-12-06. Keeps the retry rule of
[028](../miroir/decisions.md#028--github-uses-native-rest-resources-dependencies-and-incremental-lag)
for GitHub, and moves it where every connector declares its own.

## Why

Each connector opened its own dlt `Client`, and only GitHub told it about an
answer of its service that means "later". ListenBrainz answers a client it
suspects with an HTML page and status 200. The session took it as a success,
dlt failed to read it as JSON, and the run failed with a parse error that said
nothing about why. The next run, minutes later, went through.

## The decision

- `open_session(service, *later)` in `src/integrations/http.py` opens the
  session of every fetch. It keeps what dlt's `Client` does: 429, 5xx and
  dropped connections are asked again, with growing waits, `Retry-After`, and
  dlt's runtime settings for attempts and waits.
- A `Later` names one answer that means "later": how to recognise it, and the
  `IntegrationError` kind the fetch fails with if the last attempt gets it too.
  There are two: `RATE_LIMITED` (GitHub's 403 with an exhausted limit) and
  `NOT_JSON` (a 200 that is not JSON, from an API that only answers JSON).
  ListenBrainz uses `NOT_JSON`; Bike Share and Nextcloud need neither.
- When the answer stays, the session raises the `IntegrationError` itself, so
  the run records `rate_limited` or `unexpected_response` with a message that
  names the service and holds nothing of the body.
- Only `src/integrations/http.py` imports dlt's HTTP client
  (`tests/test_boundaries.py`), so a new connector cannot open a session that
  skips it.

## Turned down

- Retrying the whole run: a run is a load, and a full refresh of ListenBrainz
  is minutes of paging. The next scheduled run already is the run's retry.
- Retrying inside the ListenBrainz paginator: dlt reads the page as JSON before
  the paginator sees it, and every other connector would have kept its own way.
- Reading the body to tell a page from data: the content type says it without
  reading, and a 204 or an error status is never taken for a page.

## Consequences

- A new kind of "later" answer is one `Later` value in `http.py`, used by the
  connectors whose service gives it.
- The connection checks still use a plain session: a check answers a person
  waiting, and fails at once with a classified message.
