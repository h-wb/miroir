---
area: "[[Homelab]]"
categories:
  - "[[Resources]]"
summary: How to build and install the native Miroir viewer, test its Swift package, and regenerate its contract fixtures.
topics:
  - "[[Warehouse]]"
created: 2026-11-30T14:00
---

# Miroir for iOS

Miroir is a native viewer for iOS 26 and later. Its tabs are Day, Conversations and Search. Face ID is on by default, with device passcode fallback. Conversation filters, the photos grid and QR connect are not in this version.

- `MiroirKit/` contains the Foundation-only [viewer API](../docs/miroir/timeline.md#the-api) client and the `MiroirFeatures` models. Both build and test on Linux. `MiroirKit/Tests/MiroirKitTests/Fixtures/` contains the generated API contract fixtures.
- `MiroirApp/` contains SwiftUI views and the Keychain, device authentication and protected cache adapters. This target needs Xcode on a Mac; see [the decision](../docs/decisions/2026-11-30-native-client.md).

## Install

From the repo root on a Mac with Xcode 26 (and its iOS SDK) and mise installed, run `ios/MiroirApp/build-ipa.sh`. It writes the unsigned archive to `ios/MiroirApp/build/Miroir.ipa`. Alternatively, download CI's `Miroir-ipa` artifact and extract `Miroir.ipa`. Open the `.ipa` in SideStore on the device; SideStore signs and installs it with your Apple ID.

To work in Xcode, run `mise exec xcodegen@2.49.0 -- xcodegen generate` from `ios/MiroirApp`, then open `Miroir.xcodeproj`. For a device build from Xcode, copy `Local.xcconfig.example` to `Local.xcconfig`, set your team and, if necessary, override the bundle identifier. The local file is ignored by Git.

On first launch, enter the server URL (for example, `https://miroir.example`) and a `timeline:read` credential made on that server's Credentials page. The phone must be able to reach the server over HTTPS. Do not enter the admin token.

## Design

Liquid Glass is for controls, not content: the Day image has floating controls and zooms into detail; the thread has a floating jump-to-day button; Search lives in the native search tab and shows thumbnails and highlighted snippets. On wider layouts Day puts the timeline beside the frame, Conversations puts the thread beside the list, and Search previews the selected result beside its list. Size follows the available space, not the device model. The frame position, open thread and search query stay in the models when the layout changes. The app supports Dynamic Type, VoiceOver and light and dark appearances. The Swift libraries still target iOS 18 and macOS 15.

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
