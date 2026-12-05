---
area: "[[Homelab]]"
categories:
  - "[[Decisions]]"
summary: "A connection's credentials are in Miroir's encrypted store or an env reference; the fnox reference, and the source tokens kept in Proton Pass for it, are removed."
topics:
  - "[[Warehouse]]"
created: 2026-12-05T18:30
---

# Credentials without fnox

Status: accepted, 2026-12-05. Revises the external backends of
[011](../miroir/decisions.md#011--connection-secrets-encrypted-in-the-workspace-pluggable-backends):
`fnox` is no longer one.

## Why

The `fnox` reference ran `fnox get` in the working directory, so it worked only
in a checkout with a Proton Pass session; the image has no fnox, so a `fnox`
reference could not resolve in the installation. It kept copies of the source tokens in Proton
Pass beside the values the installation stores, and it was the last thing in
the repo's base configuration that read a vault. Fnox now only reads the
installation's own Kubernetes Secrets, in the `cluster` layer
([handbook](https://github.com/h-wb/handbook/tree/main/Decisions)).

## The decision

- A credential reference is `{"provider": "miroir"}` or
  `{"provider": "env", "key": "NAME"}`
  ([Configuration](../miroir/configuration.md#credentials)).
- A configuration that still says `fnox` is refused with the way out: store the
  value with `miroir set-credential`, or use an env reference. Its error names
  the connection's position, never a key or a value.
- The repo has no `fnox.toml`. The four source tokens it referenced leave Proton
  Pass once no configuration uses them.

## Consequences

- Before this is deployed, the installation's `miroir.json`, and every checkout's
  copy of it, must hold no `fnox` reference; otherwise the server and the flow
  runs refuse it. That check reads real configuration, so it happens in the
  private workshop.
- A checkout that tried a real source through fnox uses an env reference or
  Miroir's store instead.
