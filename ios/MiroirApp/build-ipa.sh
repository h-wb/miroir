#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"

# From a neutral folder: mise then reads no project config, so this repo's
# tasks (which extend the owner's own templates) cannot stop it, in CI or not.
app="$PWD"
(cd "${TMPDIR:-/tmp}" && mise exec xcodegen@2.49.0 -- xcodegen generate --spec "$app/project.yml" --project "$app")
xcodebuild -project Miroir.xcodeproj -scheme Miroir -configuration Release \
  -destination 'generic/platform=iOS' -derivedDataPath build/DerivedData \
  CODE_SIGNING_ALLOWED=NO build

mkdir -p build/Payload
app=build/Payload/Miroir.app
if [[ -e "$app" ]]; then rm -r -- "$app"; fi
ditto build/DerivedData/Build/Products/Release-iphoneos/Miroir.app "$app"
if [[ -e build/Miroir.ipa ]]; then rm -- build/Miroir.ipa; fi
ditto -c -k --keepParent build/Payload build/Miroir.ipa
