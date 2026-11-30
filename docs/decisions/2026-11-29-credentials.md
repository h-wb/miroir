---
area: "[[Homelab]]"
categories:
  - "[[Decisions]]"
summary: "One kind of credential with named permissions replaces the admin-only login, the never-ending session cookie, the delivery tokens' own table and the metrics token's own check; serve checks credentials against the store and signs ten-minute access tokens that view verifies without it."
topics:
  - "[[Warehouse]]"
created: 2026-11-29T12:00
---

# Credentials and permissions

Status: accepted, 2026-11-29. Revises where the receive tokens of
[017](../miroir/decisions.md#017--file-delivery-is-independent-of-parsing-connection-scoped-receive-tokens)
are stored, and the logins of [Interface and API](../miroir/api.md#logins).

## Why

Four logins grew one at a time, each checked in its own place:

- `MIROIR_API_TOKEN`, from the environment, opens everything; the shell's
  middleware checks it.
- The session cookie is an HMAC of that token. It never expires, and logging
  out only deletes it from the browser: rotating the admin token is the only
  way to end it.
- A connection's delivery token (017) lives in its own table, and each
  delivery route checks it in its handler.
- `MIROIR_METRICS_TOKEN`, from the environment, is checked inside `/metrics`.

A phone that reads the timeline needs a credential that opens the timeline and
nothing else, and that can be revoked without rotating the admin token. Such a
credential has to live in the metadata store, and the
[package split](2026-11-25-package-split.md#runtime) keeps `view` off it.

## The decision

**One kind of credential.** It is the control plane's
(`src/control/credentials.py`), apart from the service. A credential has an id, a name, its permissions, a
kind (`token`, `session` or `delivery`), when it was created, an optional
expiry, when it was last used and when it was revoked. Its secret is random,
says what it is (`miroir_tok_`, `miroir_ses_`, `miroir_dlv_`; an access token
`miroir_at_`), so a log or a secret scanner can tell them apart, is shown once, and stored only as a SHA-256 digest, as 017's tokens are. They are
the table `credentials` of the metadata store, schema version 9.

**Four permissions, in one catalogue.** They are the kernel's
(`src/kernel/permissions.py`), so the shell, the control plane, the pages and
the CLI read the same list: each entry has its name, a label, what it includes,
whether a `token` credential may hold it and whether it opens pages. The shell
knows none of them by name.

| Permission | Opens |
| --- | --- |
| `admin` | The admin pages and API: configuration, connections, analyses, credentials. And all `timeline:read` opens |
| `timeline:read` | `/timeline`, `/api/timeline` and `/media` |
| `deliver:<connection>` | That connection's `receive`, `report`, `media/uploads` and `media/confirm` |
| `metrics:read` | `GET /metrics` |

`admin` does not include `deliver:` or `metrics:read`, as the admin token and
session are refused on those routes today: machine routes take machine
credentials, so an administrator's secret is never pasted into a scraper or a
phone automation.

**Every route names its permission.** The shell finds who is asking once per
request; a route declares the permission it needs, as an entry of the catalogue
(`requires(TIMELINE_READ)`), never a string, so a misspelt one cannot be
required. A scoped permission takes its scope from the path:
`requires(DELIVER)` on `/api/connections/{connection_id}/…` asks for
`deliver:<that connection>`. Whether a connection accepts files is the delivery
routes' own check, after the permission. A handler that needs to know who is
asking takes `Caller`. A header link names the permission it takes, so a caller
sees only the links they may follow, and a login lands on the process's home
when the caller may open it, else on the first link they may: a `timeline:read`
login on `serve` lands on `/timeline`. Without a valid credential
the answer is 401, as now; with one that lacks the permission, 403
(`{"error": "forbidden"}` under `/api/`, a page otherwise). The routes that
need no login are listed by name: `/login`, `/healthz`, `/static/`, and
`/api/auth/token`, which reads its own bearer. A test fails for a route that
neither declares a permission nor is on that list.

**Short-lived access tokens, so `view` never opens the store.** `serve` checks
credentials against the store. Both processes verify the access tokens `serve`
signs: a credential's id, its permissions and an expiry ten minutes on, signed
with HMAC-SHA256. The key is derived from `MIROIR_API_TOKEN`, as the session
cookie is today, so there is no new secret and the deployment does not change:
both processes hold that token already.

- `POST /api/auth/token`, on `serve`, with `Authorization: Bearer <secret>` of a
  credential that has `admin` or `timeline:read`, answers `{access_token,
  token_type: "Bearer", expires_in: 600, permissions}`. A native client calls
  it before the token expires, or after a 401 `{"error": "expired"}`.
- Routes on `serve` also take a credential's secret as a bearer, checked against
  the store on each request, so the collector, scrapers and scripts change
  nothing. On `view` a bearer is an access token or the admin token.

**Revoking waits for at most one access token.** A revoked credential gets no
new access token and `serve` refuses it at once; `view` takes its last access
token until it expires, at most ten minutes later. That is the price of keeping
`view` off the store. The two other ways were weighed and set aside: `view`
reading a credentials table undoes part of the package split, and the gateway
asking `serve` on each request ties the design to the installation's gateway.

**A browser login is a session credential.** `/login` on `serve` takes the
admin token, or the secret of a `token` credential with `admin` or
`timeline:read`. It records a `session` credential with the same permissions
(`admin` for the admin token), valid thirty days, and sets two cookies, both
HttpOnly, SameSite=Strict and Secure under HTTPS:

- `miroir_session`, the session's secret, which only `serve` reads;
- `miroir_access`, an access token, which both read. `serve` renews it on any
  request once it is past half its life.

On `view`, an expired `miroir_access` sends a page to
`/auth/refresh?next=<path>`, on `serve`, which renews it from the session and
redirects back (`next` must be a local path). An htmx request gets
`HX-Redirect` to the same address. A JSON call gets 401
`{"error": "expired"}`, after which the viewer's scripts `POST /auth/refresh`
once and retry. `/logout` revokes the session and deletes both cookies. The
origin checks on posts that carry cookies stay as they are. Expired sessions
are deleted at the next login.

**`view` alone.** Reached directly, with no `serve` beside it, `view`'s
`/login` takes the admin token only and sets a `miroir_access` valid twelve
hours, never renewed: without the store it can record no session. Its
`/auth/refresh` sends to `/login`. Behind the gateway, `/login` and `/auth/`
are `serve`'s.

**The admin token stays** the first and the emergency login. As a bearer it
opens what `admin` opens, on both processes, without the store. It is not
listed with the credentials, and only rotating it revokes it.

**Delivery tokens become credentials.** 017 holds as it is: one per
connection, made or replaced on the connection's page, revoked when the
connection is removed. Version 9 copies each row of `delivery_tokens` into
`credentials`, kind `delivery`, permission `deliver:<connection>`, with the same
digest, and drops `delivery_tokens`. Tokens already handed out keep working,
unprefixed. A `token`
credential cannot hold `deliver:`, so the connection's page stays the one place
a delivery credential is made, and the only one to revoke.

**`MIROIR_METRICS_TOKEN` stays** a built-in credential with `metrics:read`
alone. A `token` credential with `metrics:read` is accepted too, so the variable
can be retired later.

**Managing them.** An admin page, `/credentials`, lists every credential,
sessions included: name, kind, permissions, created, last used, expiry,
revoked. It makes a `token` credential, showing its secret once, and revokes any
of them. The CLI (`miroir credentials list`, `create`, `revoke`) and the API
(`GET /api/credentials`, `POST /api/credentials`,
`POST /api/credentials/{id}/revoke`) do the same. Last use is written at most
once a minute for each credential.

## Release

Metadata schema version 9: server, worker and flow-run image are released
together. Browser sessions end at the deploy, since the old cookie is no
session: log in again. Collectors and their delivery tokens keep working. No
new secret and no new gateway route.

## Not decided here

Passkeys or any login other than a secret; more than one person; permissions
finer than these four, such as starting one connection's sync; the iOS client
itself.
