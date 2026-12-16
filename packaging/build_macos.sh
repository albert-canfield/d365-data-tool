#!/usr/bin/env bash
# Build "D365 Data Tools.app" and a drag-to-Applications DMG for the host architecture.
#
#   packaging/build_macos.sh
#
# Outputs: dist/D365 Data Tools.app and dist/D365DataTools-<version>-macos-<arch>.dmg
#
# Environment (all optional):
#   D365_BUILD_DIR / D365_DIST_DIR   work and output folders (default: build / dist)
#   D365_SKIP_SYNC=1                 use the current uv environment instead of a fresh one
#   D365_TARGET_ARCH                 arm64, x86_64 or universal2 (universal2 needs a
#                                    universal Python build; the default is the host arch)
#   MACOS_SIGN_IDENTITY              "Developer ID Application: ..." to sign the app and DMG
#   MACOS_NOTARY_PROFILE             notarytool keychain profile; notarises and staples the DMG
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

BUILD_DIR="${D365_BUILD_DIR:-build}"
DIST_DIR="${D365_DIST_DIR:-dist}"
APP_NAME="D365 Data Tools"
ARCH="${D365_TARGET_ARCH:-$(uname -m)}"
export D365_TARGET_ARCH="${D365_TARGET_ARCH:-}"

if [[ "${D365_SKIP_SYNC:-}" != "1" ]]; then
  # A separate environment keeps optional extras (pyarrow, pyodbc) out of the bundle.
  unset VIRTUAL_ENV
  export UV_PROJECT_ENVIRONMENT="$ROOT/$BUILD_DIR/venv-desktop"
  uv sync --frozen --no-dev --extra desktop --group build
fi

VERSION="$(uv run --no-sync python -c 'import d365tool; print(d365tool.__version__)')"
echo "Building $APP_NAME $VERSION ($ARCH)"

if [[ ! -f packaging/icons/d365.icns ]]; then
  uv run --no-sync python packaging/make_icons.py
fi

# The C# / VB.NET script host ships inside the app (needs the .NET SDK to build; the app then
# runs it with any installed .NET 8+ runtime). Without the SDK the app is built without it.
if [[ "${D365_SKIP_CSHARP_HOST:-}" != "1" ]]; then
  packaging/build_csharp_host.sh || echo "warning: C# script host not built (no .NET SDK?)" >&2
fi

uv run --no-sync pyinstaller --noconfirm --clean \
  --distpath "$DIST_DIR" --workpath "$BUILD_DIR/pyinstaller" packaging/d365.spec

APP="$DIST_DIR/$APP_NAME.app"
BIN="$APP/Contents/MacOS/$APP_NAME"
# PyInstaller also leaves the bare onedir folder next to the bundle; the .app is what ships.
rm -rf "${DIST_DIR:?}/$APP_NAME"

if [[ -n "${MACOS_SIGN_IDENTITY:-}" ]]; then
  echo "Signing with $MACOS_SIGN_IDENTITY"
  codesign --force --deep --timestamp --options runtime \
    --entitlements packaging/macos/entitlements.plist \
    --sign "$MACOS_SIGN_IDENTITY" "$APP"
  codesign --verify --deep --strict --verbose=2 "$APP"
fi

echo "Checking the frozen app"
SMOKE_HOME="$(mktemp -d)"
trap 'rm -rf "$SMOKE_HOME"' EXIT
D365TOOL_HOME="$SMOKE_HOME" "$BIN" cli version
D365TOOL_HOME="$SMOKE_HOME" "$BIN" cli --help >/dev/null
D365TOOL_HOME="$SMOKE_HOME" "$BIN" --smoke-test

DMG="$DIST_DIR/D365DataTools-$VERSION-macos-$ARCH.dmg"
STAGE="$BUILD_DIR/dmg"
rm -rf "$STAGE" "$DMG"
mkdir -p "$STAGE"
ditto "$APP" "$STAGE/$APP_NAME.app"
ln -s /Applications "$STAGE/Applications"
hdiutil create -volname "$APP_NAME" -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null
rm -rf "$STAGE"

if [[ -n "${MACOS_SIGN_IDENTITY:-}" ]]; then
  codesign --force --timestamp --sign "$MACOS_SIGN_IDENTITY" "$DMG"
fi
if [[ -n "${MACOS_NOTARY_PROFILE:-}" ]]; then
  echo "Notarising $DMG"
  xcrun notarytool submit "$DMG" --keychain-profile "$MACOS_NOTARY_PROFILE" --wait
  xcrun stapler staple "$DMG"
fi

echo "App: $APP ($(du -sh "$APP" | cut -f1))"
echo "DMG: $DMG ($(du -h "$DMG" | cut -f1))"
