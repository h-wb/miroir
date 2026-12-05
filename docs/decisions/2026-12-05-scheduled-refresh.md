---
area: "[[Homelab]]"
categories:
  - "[[Decisions]]"
summary: "Each Miroir runs `refresh` every hour as a Prefect deployment of its own flow, and `refresh` cancels a run that is still waiting six hours after it was due."
topics:
  - "[[Warehouse]]"
created: 2026-12-05T21:30
---

# Refresh runs on its own

Status: accepted, 2026-12-05. Keeps the rule of
[012](../miroir/decisions.md#012--keep-prefect-run-each-flow-in-its-own-kubernetes-job-from-a-versioned-image)
that Miroir builds no scheduler of its own, and extends what
[013](../miroir/decisions.md#013--prefect-is-the-orchestrator-the-workspace-only-reconciles-with-it)
reconciles with Prefect.

## Why

`refresh` closes requests that will never report back, but only someone running
it closed them. Requests stayed `requested` for days. A flow run that Prefect
had set to Pending with no pod behind it was never closed either: `refresh`
left waiting runs to Prefect, and the deployment's concurrency limit queued
every later request of that connection behind it.

## The decision

- `deployments plan` and `apply` keep one more deployment per Miroir,
  `refresh-miroir/<miroir>--refresh`. It runs the flow `refresh_miroir`
  (`src/adapters/refresh.py`, beside the adapter it calls) at
  minute 30 of every hour (UTC), with the connections' pool, image and job
  variables and a concurrency limit of 1. The flow calls the same `refresh` as
  the CLI and `POST /api/refresh`.
- `refresh` also cancels, in Prefect, a run still Scheduled or Pending six
  hours after it was due, and records its request as `cancelled`. A run that
  never got a pod in six hours will not get one. The runs queued behind it then
  start.
- Preparing a connection applies the refresh deployment too, as it does the
  media deployment.

## Turned down

- A timer in the server: Miroir would build the scheduler 012 says it does not,
  and every server process would run one.
- A Kubernetes CronJob in home-ops: it would repeat the flow-run Job's mounts
  and Secrets, and its runs would be missing from Prefect's history.

## Consequences

- An installation gets the deployment from its next Apply deployments, after the
  image that has the flow is pinned everywhere.
- Six hours is also the longest a run may wait for a concurrency slot. A backlog
  of derive runs longer than that is cancelled and has to be requested again.
- `miroir:refresh` and `POST /api/refresh` stay, to close things without waiting.
