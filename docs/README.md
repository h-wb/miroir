---
area: "[[Homelab]]"
categories:
  - "[[Resources]]"
reviewed: 2026-11-24
summary: The index of this repo's pages and of its connectors, with what each reads, its collector source, tables and packages, and how secrets reach a checkout.
topics:
  - "[[Warehouse]]"
  - "[[Device collector]]"
created: 2026-09-24T22:01
---

# Documentation

Miroir keeps every source I use in one Postgres, so it outlives each service's
own retention and can be joined across sources. Why, and how it fits with the
other systems: the handbook's
[Warehouse](https://github.com/h-wb/handbook/blob/main/Systems/Warehouse.md) and
[Device collector](https://github.com/h-wb/handbook/blob/main/Systems/Device%20collector.md).
What is deployed and how to operate it:
[home-ops](https://github.com/h-wb/home-ops/blob/main/kubernetes/apps/main/automation/miroir/README.md).

## Pages

| Page | What it holds |
| --- | --- |
| [Miroir](miroir/README.md) | What it is, the words, the rules, the commands, development; the reference pages beside it |
| [Flows](miroir/flows.md) | How data moves in and out, one diagram per flow |
| [Architecture](architecture.md) | Which part of the code does what, who may import whom, where a new thing goes |
| [Decisions](miroir/decisions.md) | Why it is built this way, numbered |
| [The package split](decisions/2026-11-25-package-split.md) | The parts the code is split into, their contracts and the order of the move (2026-11-25) |
| [Contact names come from Nextcloud](decisions/2026-11-28-nextcloud-contacts.md) | The address books loaded raw over CardDAV for contact names, in place of the collector's (2026-11-28) |
| [Credentials and permissions](decisions/2026-11-29-credentials.md) | One kind of credential with named permissions, sessions that end, and short-lived access tokens `view` checks without the store (2026-11-29) |
| [A native client starts as MiroirKit](decisions/2026-11-30-native-client.md) | A Swift client tested against fixtures from the viewer API (2026-11-30) |
| [Credentials without fnox](decisions/2026-12-05-no-fnox-credentials.md) | Credentials are in Miroir's store or an env reference; the fnox reference and its Proton Pass copies go (2026-12-05) |
| [Refresh runs on its own](decisions/2026-12-05-scheduled-refresh.md) | An hourly Prefect deployment runs `refresh`, which also cancels runs that never started (2026-12-05) |
| [Fetches retry in one place](decisions/2026-12-06-fetch-retries.md) | Every fetch opens its session in one module, where a connector names the answers that mean "later" (2026-12-06) |
| [Flow runs run the server's image](decisions/2026-12-07-flow-run-image.md) | Without `deployment.image`, the server plans its flow runs on the image it was published as (2026-12-07) |
| [Writing an integration](miroir/integrations.md) | How a connector is written and tested |
| [Observability](observability.md) | How Miroir tells a quiet source from a broken one; metrics and alert rules |
| [Operations](operations.md) | Adding a device source or an analysis, commands from a checkout, symptoms and failures seen |
| [Releases](releases.md) | How the collector is versioned and released |
| [The collector](../collector/README.md) | Install, configure, run and test `miroir-collector` |
| [MiroirKit](../ios/README.md) | Test the Swift client and regenerate its API fixtures |
| [Sources](sources/) | One page per source, below |

## Sources

One row per connector in `src/integrations/registry.py`; a collector source is a
module in `collector/miroir_collector/sources/`. Any number of connections can
use a connector. The connections configured in an installation (their names,
schedules, datasets and dashboards) are in its `miroir.json`, which the
interface edits: read them there, or with `miroir connections`.

| Source | Reads | Connector | Collector source | Raw tables | Packages |
| --- | --- | --- | --- | --- | --- |
| [ListenBrainz](sources/listenbrainz.md) | Every listen, from the API | [`listenbrainz`](../src/integrations/listenbrainz/) | | `listens` | `music`, `crossovers` |
| [GitHub](sources/github.md) | Repos, commits, pull requests, issues, comments, releases, stars, events, contributions, from the API | [`github`](../src/integrations/github/) | | `repos`, `commits`, `pull_requests`, … | `github` |
| [Bike Share](sources/bikeshare.md) | Every rental, from the mobile app's API | [`bikeshare`](../src/integrations/bikeshare/) | | `trips` | `biking`, `crossovers` |
| [Apple Health](sources/apple-health.md) | Health Auto Export JSON files | [`apple_health`](../src/integrations/apple_health/) | | `metrics`, `workouts`, `state_of_mind`, `medications`, `other_records`, `other_collections` | `health`, `crossovers` |
| [Browser history](sources/browser-history.md) | Zen or Firefox history: collector batches or a Places snapshot | [`browser_history`](../src/integrations/browser_history/) | `zen_history` | `zen_*` | `browser`, `timeline` |
| [ScreenMemory](sources/screenmemory.md) | Screen text, front app, screenshots as media | [`screenmemory`](../src/integrations/screenmemory/) | `screenmemory` | `frames`, `app_usage` | `timeline` |
| [Apple Messages](sources/apple-messages.md) | Messages, chats, contacts, attachments as media | [`apple_messages`](../src/integrations/apple_messages/) | `apple_messages` | `messages`, `chats`, `handles`, `attachments`, … | `messages` |
| [Nextcloud contacts](sources/nextcloud-contacts.md) | Every card of the address books, over CardDAV | [`nextcloud_contacts`](../src/integrations/nextcloud_contacts/) | | `cards`, `cards__emails`, `cards__phones` | `messages`, `timeline` (contact names) |

Each source's handbook page says what it is and why it is kept. No connector
reads location history.

A source page covers: status, where the data comes from, extraction (resources,
keys, cursors) or what the collector sends and withholds, tables, models and
dashboards, credentials and settings, history, quirks.

### Adding a source

1. A connector package in `src/integrations/<name>/`, listed in `registry.py`:
   [Writing an integration](miroir/integrations.md). A device-only source also
   gets a collector source ([the collector](../collector/README.md#adding-a-source)).
2. dbt: the raw tables in `dbt/models/staging/_sources.yml`, `stg_<source>__*`
   views, models in `dbt/models/<group>/`, and a package in
   `src/analyses/catalog.py`.
3. A page in `sources/` and a row above, and the handbook's system page for it.
4. In the installation: create the connection in the interface, then sync it once.

## Secrets and local configuration

- Local is the default: `mise.toml` holds nothing that reaches the
  installation, and there is no base `fnox.toml`. The `cluster` layer does: `mise.cluster.toml` (the
  operator tasks and `[secrets.fnox] profile = "cluster"`) and
  `fnox.cluster.toml` (the installation's Secrets through fnox's `kubernetes`
  provider, using a kubeconfig or the general Paseo pod's token). Run an
  operator task as `mise run cluster -- <task>`, in the Paseo pods, where
  in-cluster names resolve. There is no login task; each task gets only the
  keys its `secrets = [...]` grant lists.
- A connection's credentials are in Miroir's encrypted store or an env
  reference ([Configuration](miroir/configuration.md#credentials)); no vault
  keeps a copy ([Credentials without fnox](decisions/2026-12-05-no-fnox-credentials.md)).
- Shared non-secret settings are in [`mise.toml`](../mise.toml); machine
  overrides go in the gitignored `mise.local.toml`. The repo selects no mise
  environment, so a machine keeps its own layers; `mise run cluster` adds
  `cluster` to them for one command.
