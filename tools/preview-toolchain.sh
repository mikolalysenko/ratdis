#!/usr/bin/env bash
# Only for a disposable Linux builder. This is a third-party compiler.
set -euo pipefail
dest=${1:?pass a new directory for the Rattle checkout}
"$(dirname "$0")/rattle-source.sh" "$dest"
"$(dirname "$0")/signal-effects.sh" "$dest"
cd "$dest"
curl -fsSL --connect-timeout 15 --max-time 180 --retry 3 --retry-all-errors \
  https://github.com/aarondcarr/rattle-automata/releases/download/build-3237c1496/rattle-3237c1496-x86_64-linux.tar.gz -o binary.tar.gz
echo 'b789cff3596df023e9e2111917d9581af5771f19610c300db3619bec0fd88441  binary.tar.gz' | sha256sum -c -
mkdir -p rattle/build
tar xzf binary.tar.gz -C rattle/build rattle notices
rm binary.tar.gz
echo 'f33002fbf311d44a0c1d4df229dbcbed5bdb06e401a992fb12f615fdc35747e0  rattle/build/rattle' | sha256sum -c -
