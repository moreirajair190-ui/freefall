#!/usr/bin/env bash
# Build freefall-claude-linux-<version>.mcpb: the Claude Desktop extension
# for Linux (x86_64). Builds only; never uploads or publishes.
#
#   clients/linux/packaging/build-mcpb.sh [VERSION]
#
# 1. The Linux client (release, X11; Wayland capture needs the pipewire
#    feature and the host's libpipewire, so it is left out here).
# 2. The brain on a standalone CPython (pinned and checked by SHA-256, the
#    same one the AppImage uses), its dependencies as wheels only.
# 3. The extension folder: manifest.json (version and platform filled in),
#    server/index.js, icon.png, LICENSE and runtime/.
# 4. check_mcpb.py starts the extension the way Claude Desktop does and
#    checks its tools and default switches (needs node and a display; with
#    none, it runs under xvfb-run when that is installed).
# 5. mcpb pack (pinned @anthropic-ai/mcpb) validates the manifest and packs.
#
# Output: .scratch/mcpb-linux/freefall-claude-linux-<version>.mcpb
set -euo pipefail

VERSION=${1:-0.5.0}
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$ ]]; then
  echo "bad version: $VERSION" >&2
  exit 2
fi
MCPB_VERSION=2.1.2
ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
SRC="$ROOT/clients/windows/packaging/mcpb"
OUT="$ROOT/.scratch/mcpb-linux"
CACHE="$OUT/cache"
EXT="$OUT/freefall-claude"
BUNDLE="$OUT/freefall-claude-linux-$VERSION.mcpb"

if [ "$(uname -s)-$(uname -m)" != "Linux-x86_64" ]; then
  echo "build-mcpb.sh runs on Linux x86_64 only" >&2
  exit 2
fi

# name|url|sha256 (the same pin as build-appimage.sh)
PYTHON="cpython-3.12.16+20261124-x86_64-unknown-linux-gnu-install_only.tar.gz|https://github.com/astral-sh/python-build-standalone/releases/download/20261124/cpython-3.12.16%2B20261124-x86_64-unknown-linux-gnu-install_only.tar.gz|6774c7f49ee21c1723f7ac91961a5bf9f3ee3ae6e4d82ff58bd358958b546461"

fetch() { # spec -> prints the verified local path
  local name url sum
  IFS='|' read -r name url sum <<<"$1"
  mkdir -p "$CACHE"
  if [ ! -f "$CACHE/$name" ]; then
    curl --fail --location --proto '=https' --silent --show-error -o "$CACHE/$name.part" "$url"
    mv "$CACHE/$name.part" "$CACHE/$name"
  fi
  if ! echo "$sum  $CACHE/$name" | sha256sum --check --status; then
    echo "checksum mismatch for $name; deleting it" >&2
    rm -f "$CACHE/$name"
    exit 1
  fi
  echo "$CACHE/$name"
}

echo "1/5 client (release)"
CARGO_HOME_DIR=${CARGO_HOME:-$HOME/.cargo}
export RUSTFLAGS="--remap-path-prefix=$HOME=/build-home --remap-path-prefix=$CARGO_HOME_DIR=/cargo --remap-path-prefix=$ROOT=/freefall"
export CARGO_TARGET_DIR="$OUT/target"
cargo build --locked --release --manifest-path "$ROOT/clients/Cargo.toml" -p freefall-linux

echo "2/5 extension folder and standalone CPython"
rm -rf "$EXT"
mkdir -p "$EXT/server" "$EXT/runtime/bin" "$EXT/runtime/brain"
sed -e "s/@VERSION@/$VERSION/" -e "s/@PLATFORM@/linux/" "$SRC/manifest.json" >"$EXT/manifest.json"
install -m 0644 "$SRC/server/index.js" "$EXT/server/index.js"
install -m 0644 "$SRC/icon.png" "$EXT/icon.png"
install -m 0644 "$ROOT/LICENSE" "$EXT/LICENSE"
install -m 0755 "$CARGO_TARGET_DIR/release/freefall-linux" "$EXT/runtime/bin/freefall-linux"
# The floating bar and the confirmation card (run on the system's Python with GTK 3).
install -D -m 0644 "$ROOT/clients/linux/packaging/overlay/freefall_overlay.py" "$EXT/runtime/overlay/freefall_overlay.py"
# The self-test's test app (same system Python as the bar).
install -D -m 0644 "$ROOT/clients/linux/packaging/fixture/freefall_fixture.py" "$EXT/runtime/fixture/freefall_fixture.py"
tar -xzf "$(fetch "$PYTHON")" -C "$EXT/runtime/brain" # extracts python/

echo "3/5 brain and its pinned dependencies (wheels only)"
"$EXT/runtime/brain/python/bin/python3" -I -m pip install --disable-pip-version-check --no-cache-dir --no-compile \
  --only-binary ':all:' --no-binary freefall "$ROOT"
find "$EXT/runtime/brain/python" -name '__pycache__' -type d -prune -exec rm -rf {} +
for f in "$EXT"/runtime/brain/python/lib/python3*/site-packages/*.dist-info/direct_url.json; do
  [ -e "$f" ] || continue
  dist=$(dirname "$f")
  rm -f "$f"
  sed -i "\#^$(basename "$dist")/direct_url.json,#d" "$dist/RECORD"
done
# Only what `python3 -m freefall.cli desktop` needs: no Tk, IDLE, tests,
# headers, pip or console scripts (their first line holds this machine's
# path). Debug symbols stripped (the standalone build keeps them: 180 MB).
PY="$EXT/runtime/brain/python"
rm -rf "$PY"/lib/python3*/test "$PY"/lib/python3*/idlelib "$PY"/lib/python3*/tkinter "$PY"/lib/python3*/turtledemo \
  "$PY"/lib/python3*/ensurepip "$PY"/lib/python3*/site-packages/pip "$PY"/lib/python3*/site-packages/pip-*.dist-info \
  "$PY"/lib/tcl* "$PY"/lib/tk* "$PY"/lib/libtcl* "$PY"/lib/itcl* "$PY"/lib/thread* "$PY"/lib/pkgconfig \
  "$PY"/include "$PY"/share "$PY"/lib/python3*/lib-dynload/_tkinter*.so
find "$PY/bin" -mindepth 1 ! -name 'python3' ! -name 'python3.*[0-9]' -exec rm -f {} +
strip --strip-unneeded "$PY"/bin/python3.* "$PY"/lib/libpython3*.so* 2>/dev/null || true
find "$PY/lib" -name '*.so' -exec strip --strip-unneeded {} + 2>/dev/null || true
SITE=$(echo "$EXT"/runtime/brain/python/lib/python3*/site-packages)
LEAKS=$(grep -rlF --binary-files=text -e "$ROOT" "$EXT/runtime/bin" "$SITE/freefall" "$SITE"/freefall-*.dist-info || true)
if [ -n "$LEAKS" ]; then
  echo "build machine paths found in:" >&2
  echo "$LEAKS" >&2
  exit 1
fi

echo "4/5 check the extension as Claude Desktop starts it"
CHECK=("$EXT/runtime/brain/python/bin/python3" -I -B "$SRC/check_mcpb.py" "$EXT")
if [ -z "${DISPLAY:-}" ] && command -v xvfb-run >/dev/null; then
  xvfb-run -a "${CHECK[@]}"
else
  "${CHECK[@]}"
fi
find "$EXT" -name '__pycache__' -type d -prune -exec rm -rf {} +

echo "5/5 mcpb pack ($MCPB_VERSION)"
rm -f "$BUNDLE"
npx --yes "@anthropic-ai/mcpb@$MCPB_VERSION" pack "$EXT" "$BUNDLE"
sha256sum "$BUNDLE"
echo "built $BUNDLE (not published)"
