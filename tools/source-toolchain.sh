#!/usr/bin/env bash
# Install an independently bootstrapped compiler with its exact source tree.
set -euo pipefail
compiler=${1:?pass the rattle file from the source-compiler artifact}
dest=${2:?pass a new directory for the Rattle checkout}
scripts=$(cd "$(dirname "$0")" && pwd)
test -f "$compiler"
"$scripts/rattle-source.sh" "$dest"
mkdir -p "$dest/rattle/build"
install -m 755 "$compiler" "$dest/rattle/build/rattle"
(cd "$dest" && sha256sum --check "$scripts/compiler.sha256")
"$scripts/signal-effects.sh" "$dest"
