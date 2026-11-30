---
area: "[[Homelab]]"
categories:
  - "[[Resources]]"
summary: How to test MiroirKit, the Swift client of the viewer API, and regenerate its contract fixtures.
topics:
  - "[[Warehouse]]"
created: 2026-11-30T14:00
---

# MiroirKit

MiroirKit is a Foundation-only Swift package for the [viewer API](../docs/miroir/timeline.md#the-api). It exchanges a `timeline:read` credential for a short-lived access token and reads timeline, conversation, search and media data. This directory does not contain the iOS app or any UI; see [the decision](../docs/decisions/2026-11-30-native-client.md).

`MiroirKit/Sources/MiroirKit/` holds the client and models. `MiroirKit/Tests/MiroirKitTests/` holds XCTest tests and the generated `Fixtures/` directory.

## Run the tests

From the repo root, on Linux with Swift installed or on a Mac:

```bash
swift test --package-path ios/MiroirKit
```

In the workshop pod, use the wrapper that supplies the Linux headers and libraries:

```bash
~/.local/share/swift-deps/swift test --build-system native --package-path ios/MiroirKit
```

## Update the API fixtures

The Python contract test calls the real API using synthetic data and compares its answers against the JSON files the Swift tests decode. When an API answer changes, regenerate rather than editing the fixtures by hand:

```bash
MIROIR_UPDATE_CONTRACT=1 uv run --locked python -m unittest tests.test_ios_contract
```

Set `MIROIR_TEST_POSTGRES_BIN` as described in [AGENTS.md](../AGENTS.md) if the Postgres binaries are not on your path. Review the JSON diff and run the Swift tests before committing a contract change.
