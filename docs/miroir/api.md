---
area: "[[Homelab]]"
categories:
  - "[[Resources]]"
reviewed: 2026-11-24
summary: How to start Miroir's server, the logins it accepts, every route of its HTTP API, and the headers its pages carry.
topics:
  - "[[Warehouse]]"
created: 2026-11-24T23:30
---

# Interface and API

One FastAPI app serves the pages and the JSON API over the same services as the
CLI (decision 010): the web shell (`src/web/shell/`, the login, the headers,
`/static/` and the base page), into which `serve` mounts the control plane's
admin part (`src/web/app.py`) and the viewer (`src/viewer/`). Pages are rendered on the server with htmx
for small swaps.

```bash
export MIROIR_API_TOKEN="$(openssl rand -hex 24)"
export MIROIR_SECRET_KEY="$(uv run --locked miroir generate-key)"
uv run --locked miroir --config miroir.json serve --duckdb /tmp/miroir.duckdb
# http://127.0.0.1:8765; log in with the token. A missing miroir.json is created empty.
```

`--duckdb` is needed only without a `deployment` section, when requests run as
local subprocesses.

`serve` runs both parts in one process, as in development. In two processes
behind one hostname, `serve --without-viewer` serves the admin part alone and
never reads `MIROIR_TIMELINE_DATABASE*`, and `view` (port 8766 by default)
serves the viewer alone, read-only: what it needs and the routes it answers are
in [Timeline](timeline.md#running-it-alone), and the paths the gateway sends to
each in [Architecture](../architecture.md#processes). Both accept the same login. Behind a TLS-terminating proxy, set `FORWARDED_ALLOW_IPS` to
the proxy's addresses so receiving URLs use HTTPS and cookies are Secure.

The overview lists connections and analyses apart: connections own source
settings, credentials, delivery, loads and schedules; analyses own
interpretation, builds, outputs and dashboard links (decision 022). The
configuration page edits the whole file with the same revision check.

## Logins

Every login is a credential with permissions ([Credentials and permissions](../decisions/2026-11-29-credentials.md)). Each route
declares the one it needs; a test fails for a route that declares none and is
not public.

| Permission | Opens |
| --- | --- |
| `admin` | The admin pages and API: configuration, connections, analyses, `/credentials`. And all `timeline:read` opens |
| `timeline:read` | `/timeline`, `/api/timeline` and `/media` |
| `deliver:<connection>` | That connection's `receive`, `report`, `media/uploads` and `media/confirm` |
| `metrics:read` | `GET /metrics` |

| Credential | Permissions |
| --- | --- |
| `MIROIR_API_TOKEN`, as a bearer or the login page's password | `admin`. Not listed with the credentials; only rotating it revokes it |
| A `token` credential, made on `/credentials`, with the CLI or the API | Those chosen: `admin`, `timeline:read`, `metrics:read` |
| A browser session, made by `/login` | Those of what logged in, `admin` or `timeline:read`; thirty days; `/logout` revokes it |
| A connection's delivery token (`delivery` credential), made on its page | `deliver:<connection>`, one per connection |
| `MIROIR_METRICS_TOKEN`, as a bearer | `metrics:read` |
| None | `/login`, `/logout`, `/healthz`, `/static/`, `/auth/refresh` and `/api/auth/token` (both check their own) |

The permissions are one catalogue, `src/kernel/permissions.py`: a route
requires one of its entries, and a header link names the one it takes, so a
caller sees only the links they may follow. A login lands on the process's home
when the caller may open it, else on the first link they may (a `timeline:read`
login on `serve` lands on `/timeline`). Secrets say what they are: `miroir_tok_`,
`miroir_ses_`, `miroir_dlv_`, and `miroir_at_` for an access token; delivery
tokens made before have no prefix and still work.

`admin` does not open the delivery routes or `/metrics`. `serve` checks a
credential's secret against the metadata store on each request. `view` never
opens the store: it takes the admin token and the ten-minute access tokens
`serve` signs, with a key derived from `MIROIR_API_TOKEN`.

- A browser login sets `miroir_session` (the session's secret, read by `serve`)
  and `miroir_access` (an access token, read by both), HttpOnly,
  SameSite=Strict, Secure under HTTPS. `serve` renews `miroir_access` past half
  its life. When it has expired on `view`, a page goes to
  `/auth/refresh?next=<path>`, which renews it from the session and comes back;
  an htmx request gets `HX-Redirect` there; a JSON call gets 401
  `{"error": "expired"}`, and the viewer's scripts `POST /auth/refresh` once and
  retry.
- A native client exchanges its credential's secret at `POST /api/auth/token`
  (`Authorization: Bearer <secret>`, a credential with `admin` or
  `timeline:read`) for `{access_token, token_type, expires_in: 600,
  permissions}`, and sends that token to the viewer's routes.
- A revoked credential is refused by `serve` at once; `view` accepts its last
  access token until it expires, at most ten minutes later.

Without a valid login an API call, and any request that sent a bearer, gets
401 JSON (`expired` or `unauthorized`); otherwise a page redirects to `/login`
and an htmx request gets `HX-Redirect: /login`. A login without the permission
gets 403: `{"error": "forbidden"}` under `/api/`, a page otherwise.

## Routes

Edits of the configuration take `If-Match: <file_revision>` and answer 409 when
the file changed meanwhile.

| Method and path | Purpose |
| --- | --- |
| `GET /api/overview`, `GET /api/connections/{id}` | Status, history, files, delivery and collector state |
| `GET /api/integrations`, `GET /api/packages` | Connectors with settings schemas and credential fields; packages with inputs and parameters |
| `POST /api/connections` | Add a connection: `{integration, id, settings, credentials, resources?}`; returns the check result |
| `PUT /api/connections/{id}/settings` | Patch non-secret settings |
| `PUT /api/connections/{id}/resources` | `{"resources": [...]}`; null selects all; keeps data and cursors |
| `PUT /api/connections/{id}/credentials/{name}` | Replace a credential: `{"value": "..."}` (204) |
| `POST /api/connections/{id}/check`, `DELETE /api/connections/{id}` | Test or remove a connection |
| `POST /api/connections/{id}/prepare` | Prepare this connection's deployment and the Miroir's media deployment |
| `POST /api/connections/{id}/sync` | Request a sync (202, operation ID) |
| `POST /api/connections/{id}/artifacts?import=true&name=…&format=…&<option>=…` | Store the raw body as an artifact, optionally import it |
| `POST /api/connections/{id}/artifacts/{artifact}/import?replay=false` | Request an import (202) |
| `POST`, `DELETE /api/connections/{id}/delivery-token` | Create or replace (shown once), or revoke |
| `POST /api/connections/{id}/receive` | A sender's file ([the receiving URL](runs.md#the-receiving-url)) |
| `POST /api/connections/{id}/report` | A collector's report of a run (204; [observability](../observability.md)) |
| `POST /api/connections/{id}/media/uploads`, `…/media/confirm` | Upload links and confirmations ([Media](media.md#storage-and-links)) |
| `GET /api/analyses`, `GET /api/analyses/{id}` | Status, inputs, outputs, build history |
| `POST /api/analyses`, `PUT /api/analyses/{id}`, `DELETE /api/analyses/{id}` | Add `{id, package, inputs, timezone}`; change inputs, time zone, parameters or dashboard links; remove the configuration, keeping tables and history |
| `POST /api/analyses/{id}/models` | Rebuild without loading (202); needs a successful input load; `?full_refresh=true` from scratch |
| `GET /api/config`, `PUT /api/config` | Read or replace the configuration |
| `GET /api/deployments/plan`, `POST /api/deployments/apply`, `POST /api/refresh` | Reconcile with Prefect (needs the `deployment` section) |
| `GET /api/timeline/…`, `POST /api/timeline/search` | [Timeline](timeline.md#the-api); the viewer's, answered by `view` when split |
| `GET /media/{connection}/{kind}/{key}` | A file or its thumbnail ([images](timeline.md#images-through-the-server)); the viewer's |
| `GET /metrics` | Prometheus metrics ([observability](../observability.md#metrics)) |
| `GET /api/credentials`, `POST /api/credentials`, `POST /api/credentials/{id}/revoke` | List credentials (no secrets); make a `token` credential `{name, permissions, expires_at?}`, its secret shown once; revoke one. `deliver:` is refused: delivery tokens are made on the connection |
| `POST /api/auth/token` | A credential's secret for a ten-minute access token (above) |
| `GET`, `POST /auth/refresh` | Renew `miroir_access` from the session: GET redirects to `next`, POST answers 204 |
| `GET /healthz` | Liveness |

## Headers and pages

Every response carries
`Content-Security-Policy: default-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`,
`Referrer-Policy: same-origin` (no address of a Miroir page reaches another
host) and `X-Content-Type-Options: nosniff`. The shell sets them, with the policy
of the part that answers the path: the viewer's paths (`/timeline` and below,
`/api/timeline/…`, `/media/…`) allow `img-src 'self' blob:`, for the images the
timeline makes from fetched frames; nothing else does. The policy refuses inline styles and
scripts, so templates load them from files served at `/static/` (without the
login, revalidated on each load): from `src/web/shell/static/`, `miroir.css`,
`miroir.js` and the vendored `htmx.min.js`, whose version and SHA-256 are in
[VENDORED.md](../../src/web/shell/static/VENDORED.md); from `src/viewer/static/`, at
`/static/viewer/`, the timeline's scripts and stylesheet. A template in `src/web/shell/templates/`,
`src/web/templates/` or `src/viewer/templates/` with a `style` attribute, a `<style>` element or an
`on…=` handler fails `tests/test_web_static.py`. The server's access log keeps each request's path and
drops its query string.
