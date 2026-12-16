#!/usr/bin/env bash
# Build the SSIS script compatibility host (hosts/csharp) into src/d365tool/hosts/csharp_host,
# where the tool finds it and the desktop builds bundle it.
#
#   packaging/build_csharp_host.sh
#
# Needs the .NET SDK (8 or later). The output is framework-dependent and platform-neutral:
# one build runs on macOS, Windows and Linux with a .NET 8+ runtime installed.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="$ROOT/src/d365tool/hosts/csharp_host"

DOTNET="${DOTNET:-}"
if [[ -z "$DOTNET" ]]; then
  if command -v dotnet >/dev/null 2>&1; then
    DOTNET="$(command -v dotnet)"
  elif [[ -x "$HOME/.dotnet/dotnet" ]]; then
    DOTNET="$HOME/.dotnet/dotnet"
  else
    echo "The .NET SDK is needed to build the script host: https://dotnet.microsoft.com/download" >&2
    exit 1
  fi
fi

rm -rf "$OUT"
"$DOTNET" publish "$ROOT/hosts/csharp/D365ScriptHost.csproj" -c Release -o "$OUT" \
  -p:UseAppHost=false -nologo -v quiet
rm -f "$OUT"/*.pdb
echo "Script host: $OUT ($(du -sh "$OUT" | cut -f1))"
