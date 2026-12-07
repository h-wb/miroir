---
area: "[[Homelab]]"
categories:
  - "[[Decisions]]"
summary: "When the configuration names no image, the server plans its flow runs on the image it was published as, so rolling out a new image is one pin, in the cluster's repo, and an Apply."
topics:
  - "[[Warehouse]]"
created: 2026-12-07T16:30
---

# Flow runs run the server's image

Status: accepted, 2026-12-07. Replaces the image pin of
[016](../miroir/decisions.md#016--execution-settings-live-in-the-configuration-not-the-writers-environment),
which made `deployment.image` the only way to name it.

## Why

The server, the worker and the flow runs have to run the same version: an
import requested by one version and run by another is refused, and a schema
change needs all three together. The cluster's repo pinned the server and the
worker, and `deployment.image` in `miroir.json` pinned the flow runs, edited by
hand on the NAS after each rollout. Nothing checked that the two pins agreed,
and a rollout whose configuration still named the old image looked done.

## The decision

- The image build bakes in the reference it is published under,
  `MIROIR_BUILD_IMAGE=ghcr.io/h-wb/miroir:sha-<commit>`, beside
  `MIROIR_CODE_REVISION`.
- When neither `deployment.image` nor `deployment.job_variables.image` names an
  image, plan and apply give every deployment the planning program's
  `MIROIR_BUILD_IMAGE`. After the server rolls out, the plan shows each
  deployment's image as a change, and an Apply moves them.
- Without either, as in a checkout, plan and apply refuse and say to set
  `deployment.image`, rather than leaving flow runs on the work pool's default.
- `deployment.image` still wins, for a run on an image other than the server's.

## Turned down

- An installation setting such as the former `MIROIR_IMAGE`, removed by 029: a
  second source of desired state again. `MIROIR_BUILD_IMAGE` is set by the build,
  and no installation sets it.
- The work pool's default image, in the job template the worker writes at each
  start: one more pin in the cluster's repo, apart from the server's, and flow
  runs would change image when the worker restarts, without a plan showing it.
- Applying at the server's start: an Apply stays a person's step, which the
  plan shows before it happens.

## Consequences

- A rollout is the cluster repo's pin, then Apply. `miroir.json` names no image.
- A writer that is not a published image (a checkout, the development server)
  plans only with `deployment.image` set.
