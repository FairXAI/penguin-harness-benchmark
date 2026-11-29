#!/bin/sh
# Builds the offline install bundle of one harness CLI for the FrontierCS adapters (SPEC 5.1,
# I15): an official Node.js build and the pinned npm package installed into one tree under
# fcs-<harness>/, packed as a .tar.gz. The adapters unpack it at /opt/fcs-<harness> in main,
# which has no internet (P4, P5), and run the CLI through the shims in /opt/fcs-<harness>/bin.
#
#   agents/harness_adapters/bundles/make_bundle.sh <harness> <version> <out.tar.gz> [node_version]
#
#   harness: claude_code | codex | pi | dsh (the package is fixed per harness, D-08)
#
# Run it on a linux x86_64 host with curl, tar, xz, gzip and sha256sum; it needs nodejs.org
# and the npm registry once. Package install scripts are not run (--ignore-scripts): nothing
# is built or downloaded at install time, the tree is what the registry served. Each shim
# runs its target with the bundle's own Node by absolute path, so the bundle does not put
# `node` on the agent's PATH (P1 keeps Node out of main for every harness alike).
set -eu

HARNESS="$1"
VERSION="$2"
OUT="$3"
NODE_VERSION="${4:-24.18.0}"
HERE="$(cd "$(dirname "$0")" && pwd)"
NODE_INSTALL="$HERE/../../penguin_agent/node_install.sh"

case "$HARNESS" in
  claude_code) PACKAGE="@anthropic-ai/claude-code" ;;
  codex) PACKAGE="@openai/codex" ;;
  pi) PACKAGE="@earendil-works/pi-coding-agent" ;;
  dsh) PACKAGE="@deepseek-ai/dsh" ;;
  *)
    echo "make_bundle.sh: harness must be claude_code, codex, pi or dsh" >&2
    exit 2
    ;;
esac
case "$(uname -m)" in
  x86_64 | amd64) ;;
  *)
    echo "make_bundle.sh: the task containers are linux x86_64; build on such a host" >&2
    exit 1
    ;;
esac
[ ! -e "$OUT" ] || { echo "make_bundle.sh: $OUT exists; write a new file" >&2; exit 1; }

NAME="fcs-$HARNESS"
PREFIX="/opt/$NAME"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE" "$OUT.partial"' EXIT
ROOT="$STAGE/$NAME"
mkdir -p "$ROOT/bin"

sh "$NODE_INSTALL" "$NODE_VERSION" "$ROOT/node"
PATH="$ROOT/node/bin:$PATH" npm install --global --prefix "$ROOT/npm" --ignore-scripts --no-audit \
  --no-fund --no-update-notifier --loglevel=error --cache "$STAGE/npm-cache" \
  "$PACKAGE@$VERSION"
rm -rf "$STAGE/npm-cache"
# Claude Code's one install script only links the binary of its platform package (an
# optional dependency npm has already fetched) into bin/claude.exe; install.cjs downloads
# nothing (linkSync, else copyFileSync). Without it bin/claude.exe is a stub that exits 1.
if [ "$HARNESS" = claude_code ]; then
  (cd "$ROOT/npm/lib/node_modules/$PACKAGE" && "$ROOT/node/bin/node" install.cjs)
fi

INSTALLED="$("$ROOT/node/bin/node" -p "require('$ROOT/npm/lib/node_modules/$PACKAGE/package.json').version")"
[ "$INSTALLED" = "$VERSION" ] || { echo "installed $INSTALLED, expected $VERSION" >&2; exit 1; }

# One shim per command the package installs; paths are the ones after unpacking at /opt.
found=0
for link in "$ROOT/npm/bin/"*; do
  [ -e "$link" ] || continue
  cmd="$(basename "$link")"
  target="$(readlink -f "$link")"
  case "$target" in
    "$ROOT"/*) ;;
    *) echo "make_bundle.sh: $cmd points outside the bundle ($target)" >&2; exit 1 ;;
  esac
  final="$PREFIX${target#"$ROOT"}"
  if head -c 64 "$target" | head -n 1 | grep -q '^#!.*node'; then
    printf '#!/bin/sh\nexec %s/node/bin/node %s "$@"\n' "$PREFIX" "$final" > "$ROOT/bin/$cmd"
  else
    printf '#!/bin/sh\nexec %s "$@"\n' "$final" > "$ROOT/bin/$cmd"
  fi
  chmod 755 "$ROOT/bin/$cmd"
  found=$((found + 1))
done
[ "$found" -gt 0 ] || { echo "make_bundle.sh: $PACKAGE installs no command" >&2; exit 1; }

printf '{"harness": "%s", "package": "%s", "harness_version": "%s", "node_version": "%s", "arch": "%s", "built_at": "%s", "commands": [%s]}\n' \
  "$HARNESS" "$PACKAGE" "$VERSION" "$NODE_VERSION" "$(uname -m)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  "$(ls "$ROOT/bin" | sed 's/.*/"&"/' | paste -sd, -)" > "$ROOT/bundle.json"

mkdir -p "$(dirname "$OUT")"
# Written beside the target and renamed into place, so that whoever waits for the file never
# reads a half-written archive.
tar -czf "$OUT.partial" -C "$STAGE" "$NAME"
mv "$OUT.partial" "$OUT"
sha256sum "$OUT"
cat "$ROOT/bundle.json"
