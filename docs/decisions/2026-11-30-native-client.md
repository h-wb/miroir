---
area: "[[Homelab]]"
categories:
  - "[[Decisions]]"
summary: "A native iOS client for the viewer starts as MiroirKit, a Swift package with no UI in ios/ of this repo: the typed client of the timeline API, tested on Linux, kept in step with the server by fixtures the Python tests write; its first app (Day, Conversations, Search) keeps its logic in a Linux-tested library and is installed unsigned with SideStore."
topics:
  - "[[Warehouse]]"
created: 2026-11-30T12:00
---

# A native client starts as MiroirKit

Status: accepted, 2026-11-30. Builds on
[Credentials and permissions](2026-11-29-credentials.md).

## Why

The viewer's pages work in a phone's browser, but a native app can scrub a day of
screenshots smoothly, keep thumbnails it has already loaded, and lock itself
behind Face ID. Every answer it needs already exists: `/api/timeline/…` and
`/media/…` ([Timeline](../miroir/timeline.md#the-api)). A credential that
reads the timeline and nothing else exists too, since credentials and
permissions. What is missing is a client that speaks that API exactly, and a
way to know when the server and the client stop agreeing.

## The decision

**In this repo, under `ios/`.** The API and its client change together: a
pull request that changes an answer fixes the client in the same pull request,
as it fixes the pages. `ios/` is outside `src/` and imports nothing from it.
Nothing of it is released yet; [releases](../releases.md) still covers the
collector alone.

**MiroirKit first, the app after.** `ios/MiroirKit` is a Swift package with no
UI: the API's answers as types, and a client that logs in, pages and searches.
It uses only Foundation, so it builds and its tests run on Linux, in CI and in a
workshop pod. The app, which needs a Mac and Xcode, comes later and imports it.

**The answers are fixtures the server writes.** The API's answers are plain
JSON with no schema file. A Python test (`tests/test_ios_contract.py`) asks
the real API, over the synthetic data the timeline tests already build, for one
answer of each kind, and compares each with the file MiroirKit's tests decode.
A change to an answer fails the Python suite until the fixtures are written
again (`MIROIR_UPDATE_CONTRACT=1`), and the Swift tests then show what the
client has to follow. The fixtures are synthetic, as every fixture in this repo
is.

**It logs in with a credential.** The app holds the secret of a `token`
credential with `timeline:read`, in the Keychain. MiroirKit exchanges it at
`POST /api/auth/token` for a ten-minute access token, sends that to the
viewer's routes, renews it before it expires and once after a 401
`{"error": "expired"}`. A 401 from the exchange means the credential was
revoked. The admin token is never put on a phone.

**It follows redirects itself.** `/media/…` may redirect to a short signed link
on the object store's host. MiroirKit follows at most three redirects and sends
`Authorization` only to the server's own host, so the access token never
reaches the object store.

**Searches stay out of addresses.** Search is a POST with a JSON body, as the
server requires; no word is ever put in a URL.

**The app's duties, written down now.** Whatever its screens, the app locks
with Face ID, hides its content in the app switcher, keeps its cache with
complete file protection and out of backups, and puts nothing in Spotlight.

## Amendment, 2026-11-30: the app's first version

**Three tabs.** Day, Conversations and Search, as the web viewer has them,
behind a connect screen, the Face ID lock and the privacy cover. The
conversation list has no filters yet: the API takes only `limit` and `after`,
and the web page's contacts and source filters belong to its own route.

**Logic on Linux, screens on a Mac.** What the screens do (scrubbing, paging,
search, the image cache, the lock) is a second library of the package,
`MiroirFeatures`, whose models are tested on Linux like MiroirKit. The app
target, `ios/MiroirApp`, holds only SwiftUI views and the Apple-only adapters
(Keychain, LocalAuthentication, file protection). It is described by an
XcodeGen `project.yml`; the generated Xcode project is not committed.

**An iOS 26 app, in Liquid Glass, for any width.** The app target requires
iOS 26, for Liquid Glass: glass is for the controls that float over content
(the time and app chips over a screenshot, the scrubber's panel, the tab bar),
never for the content itself. Its layout follows the width it is given, by
size class, never by device model: stacked when narrow, two columns when wide
(an unfolded foldable, landscape, an iPad). What a view shows when it changes
width (the frame, the open thread, the query) lives in `MiroirFeatures`'
models, so folding or rotating keeps it. The libraries stay on iOS 18.

**Unsigned, installed with SideStore.** Nothing in the repo signs: the app is
built as an unsigned `.ipa`, by `ios/MiroirApp/build-ipa.sh` on a Mac or by a
macOS CI job that attaches it to each pull request, and SideStore signs it with
the owner's Apple ID when it installs it. No developer account, team id or
server address is in the repo; the server and the credential are entered at
first launch. The `.ipa` holds only the public code.

## Not decided here

How the app is distributed beyond SideStore (TestFlight needs a paid developer
account); an iOS collector, which iOS limits to what an app may read (photos,
places, health, calendars, motion); a viewer reachable from outside the local
network.
