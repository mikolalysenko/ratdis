#!/usr/bin/env bash
# Only for a disposable Linux builder. Fetch source without executing a Rattle binary.
set -euo pipefail
dest=${1:?pass a new directory for the Rattle checkout}
ref=3237c1496bb7566637d2bacf51c67d8c984d4e56
mkdir "$dest"
cd "$dest"
curl -fsSL --connect-timeout 15 --max-time 180 --retry 3 --retry-all-errors \
  "https://codeload.github.com/anthropics/rattle/tar.gz/$ref" -o source.tar.gz
echo '4e5d430bc3da0ac290af65d97899923e08cb2941e95258d198666c8b752446f0  source.tar.gz' | sha256sum -c -
tar xzf source.tar.gz --strip-components=1
rm source.tar.gz
