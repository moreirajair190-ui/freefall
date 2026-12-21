#!/usr/bin/env bash
# Build freefall-claude-mac-<version>.mcpb: the Claude Desktop extension for
# macOS 14 or newer, one file for Apple Silicon and Intel. Builds only; never
# uploads or publishes.
#
#   clients/mac/packaging/build-mcpb.sh [VERSION]
#
# 1. The Mac client and the self-test's window (app/, Swift), each built for
#    arm64 and x86_64 and joined into one universal program.
# 2. Two standalone CPythons (pinned and checked by SHA-256), one per
#    processor, with the brain and its pinned dependencies as wheels only.
#    Left out: pyobjc, mss (the old Python client's) and cryptography (used
#    by the MCP library for OAuth only, and published for Intel Macs no more).
# 3. The extension folder: manifest.json, server/index.js, icon.png, LICENSE
#    and runtime/. Every program is signed ad hoc: macOS runs nothing
#    unsigned on Apple Silicon. There is no Apple developer signature.
# 4. check_mcpb.py starts the extension the way Claude Desktop does and
#    checks its tools and default switches (needs node).
# 5. mcpb pack (pinned @anthropic-ai/mcpb) validates the manifest and packs.
#
# Output: .scratch/mcpb-mac/freefall-claude-mac-<version>.mcpb
set -euo pipefail

VERSION=${1:-1.0.0}
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.]+)?$ ]]; then
  echo "bad version: $VERSION" >&2
  exit 2
fi
if [ "$(uname -s)-$(uname -m)" != "Darwin-arm64" ]; then
  echo "build-mcpb.sh runs on an Apple Silicon Mac only" >&2
  exit 2
fi
MCPB_VERSION=2.1.2
ROOT=$(cd "$(dirname "$0")/../../.." && pwd)
SRC="$ROOT/clients/windows/packaging/mcpb"
OUT="$ROOT/.scratch/mcpb-mac"
CACHE="$OUT/cache"
# A new folder each time, so nothing has to be removed first.
mkdir -p "$CACHE"
WORK=$(mktemp -d "$OUT/build.XXXXXX")
EXT="$WORK/freefall-claude"
BUNDLE="$OUT/freefall-claude-mac-$VERSION.mcpb"

# node's name for the processor|file|sha256
RELEASE="https://github.com/astral-sh/python-build-standalone/releases/download/20261124"
PYTHONS=(
  "arm64|cpython-3.12.16+20261124-aarch64-apple-darwin-install_only.tar.gz|431b99a9c2cdd37ad9b06e425be0e520d2dbce0552abe454257abef592fe3634"
  "x64|cpython-3.12.16+20261124-x86_64-apple-darwin-install_only.tar.gz|ccce24cfd3f56f62561d2c9480fcc567ca3a9bac68450cd73e11aeb631befa1f"
)

fetch() { # name sha256 -> prints the verified local path
  local name=$1 sum=$2
  if [ ! -f "$CACHE/$name" ]; then
    curl --fail --location --proto '=https' --silent --show-error -o "$CACHE/$name.part" "$RELEASE/${name//+/%2B}"
    mv "$CACHE/$name.part" "$CACHE/$name"
  fi
  if ! echo "$sum  $CACHE/$name" | shasum -a 256 --check --status; then
    echo "checksum mismatch: $CACHE/$name (delete it and try again)" >&2
    exit 1
  fi
  echo "$CACHE/$name"
}

echo "1/5 client and test window (release, universal)"
mkdir -p "$EXT/server" "$EXT/runtime/bin" "$EXT/runtime/brain"
for product in freefall-client freefall-fixture; do
  parts=()
  for arch in arm64 x86_64; do
    swift build --package-path "$ROOT/app" --scratch-path "$OUT/swift-$arch" -c release --arch "$arch" --product "$product" \
      -Xswiftc -file-prefix-map -Xswiftc "$ROOT=/freefall"
    parts+=("$(swift build --package-path "$ROOT/app" --scratch-path "$OUT/swift-$arch" -c release --arch "$arch" --show-bin-path)/$product")
  done
  name=$product
  [ "$product" = freefall-client ] && name=freefall-mac
  lipo -create "${parts[@]}" -output "$EXT/runtime/bin/$name"
  strip -Sx "$EXT/runtime/bin/$name"
  codesign --force --sign - --identifier "io.github.moreirajair190-ui.$name" "$EXT/runtime/bin/$name"
  chmod 0755 "$EXT/runtime/bin/$name"
done
lipo -info "$EXT/runtime/bin/freefall-mac"

echo "2/5 extension folder and standalone CPythons"
sed -e "s/@VERSION@/$VERSION/" -e "s/@PLATFORM@/darwin/" "$SRC/manifest.json" >"$EXT/manifest.json"
install -m 0644 "$SRC/server/index.js" "$EXT/server/index.js"
install -m 0644 "$SRC/icon.png" "$EXT/icon.png"
install -m 0644 "$ROOT/LICENSE" "$EXT/LICENSE"

echo "3/5 brain and its pinned dependencies (wheels only)"
mkdir -p "$WORK/host" "$WORK/wheels"
IFS='|' read -r _ name sum <<<"${PYTHONS[0]}"
tar -xzf "$(fetch "$name" "$sum")" -C "$WORK/host"
HOST="$WORK/host/python/bin/python3"
"$HOST" -I -m pip wheel --disable-pip-version-check --no-cache-dir --no-deps -w "$WORK/wheels" "$ROOT"
"$HOST" -I - "$ROOT/pyproject.toml" >"$WORK/requirements.txt" <<'PY'
import re
import sys
import tomllib

LEFT_OUT = re.compile(r"(pyobjc|mss|cryptography|cffi|pycparser|pywin32)\b")
for dep in tomllib.load(open(sys.argv[1], "rb"))["project"]["dependencies"]:
    if not LEFT_OUT.match(dep):
        print(dep.split(";")[0].strip())
PY
cat "$WORK/requirements.txt"
for spec in "${PYTHONS[@]}"; do
  IFS='|' read -r cpu name sum <<<"$spec"
  tag=macosx_14_0_arm64
  [ "$cpu" = x64 ] && tag=macosx_14_0_x86_64
  mkdir -p "$WORK/full-$cpu"
  tar -xzf "$(fetch "$name" "$sum")" -C "$WORK/full-$cpu" # extracts python/
  PY="$EXT/runtime/brain/python-$cpu"
  mkdir -p "$PY/bin" "$PY/lib"
  # Copy only what `python3 -m freefall.cli desktop` needs: no Tk, IDLE,
  # tests, headers or pip; links become files (a .mcpb keeps no links).
  rsync -aL --exclude '__pycache__' --exclude '/test' --exclude '/idlelib' --exclude '/tkinter' --exclude '/turtledemo' \
    --exclude '/ensurepip' --exclude '/lib2to3' --exclude '/config-3*' --exclude '/site-packages/*' --exclude '_tkinter*.so' \
    "$WORK/full-$cpu/python/lib/python3.12/" "$PY/lib/python3.12/"
  install -m 0755 "$WORK/full-$cpu/python/bin/python3.12" "$PY/bin/python3"
  if otool -L "$PY/bin/python3" | grep -q libpython; then
    cp -L "$WORK/full-$cpu/python/lib/"libpython3.12.dylib "$PY/lib/"
  fi
  "$HOST" -I -m pip install --disable-pip-version-check --no-cache-dir --no-compile --no-deps --only-binary ':all:' \
    --platform "$tag" --python-version 3.12 --implementation cp --target "$WORK/site-$cpu" \
    -r "$WORK/requirements.txt" "$WORK"/wheels/freefall-*.whl
  rsync -a --exclude '/bin' --exclude 'direct_url.json' --exclude '__pycache__' "$WORK/site-$cpu/" "$PY/lib/python3.12/site-packages/"
  while IFS= read -r f; do
    strip -x "$f" 2>/dev/null || true
    codesign --force --sign - "$f"
  done < <(find "$PY" -type f \( -name '*.so' -o -name '*.dylib' -o -path '*/bin/python3' \))
done
LEAKS=$(grep -rlF -a -e "$ROOT" -e "$HOME/" "$EXT/runtime" || true)
if [ -n "$LEAKS" ]; then
  echo "build machine paths found in:" >&2
  echo "$LEAKS" >&2
  exit 1
fi
codesign --verify --strict "$EXT/runtime/bin/freefall-mac"
"$EXT/runtime/brain/python-arm64/bin/python3" -I -B -c 'import sys, ssl, freefall.desktop.main; print(sys.version)'
if arch -x86_64 /usr/bin/true 2>/dev/null; then
  arch -x86_64 "$EXT/runtime/brain/python-x64/bin/python3" -I -B -c \
    'import platform, ssl, PIL.Image, pydantic_core, rpds, websockets, freefall.desktop.server; print(platform.machine(), "ok")'
  arch -x86_64 "$EXT/runtime/bin/freefall-mac" --doctor
else
  echo "no Rosetta here: the Intel half was built but not run"
fi

echo "4/5 check the extension as Claude Desktop starts it"
"$EXT/runtime/brain/python-arm64/bin/python3" -I -B "$SRC/check_mcpb.py" "$EXT"
if find "$EXT" -name '__pycache__' | grep -q .; then
  echo "compiled files were left in the extension folder" >&2
  exit 1
fi

echo "5/5 mcpb pack ($MCPB_VERSION)"
npx --yes "@anthropic-ai/mcpb@$MCPB_VERSION" pack "$EXT" "$BUNDLE"
shasum -a 256 "$BUNDLE"
du -sh "$EXT" "$BUNDLE"
echo "$EXT" >"$OUT/unpacked.txt"
echo "built $BUNDLE (not published)"
