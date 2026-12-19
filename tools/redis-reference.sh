#!/usr/bin/env bash
# Build the same Redis reference for the differential suite and throughput runs.
set -euo pipefail
dest=${1:?pass a new directory for Redis 8.12.2}
mkdir "$dest"
cd "$dest"
curl -fsSL --connect-timeout 15 --max-time 180 --retry 3 --retry-all-errors \
  https://codeload.github.com/redis/redis/tar.gz/refs/tags/8.12.2 -o source.tar.gz
echo 'b38d5d37bd6de9310070efa6575af9198b3cbbe89c1f4ebd38661767f0654d55  source.tar.gz' | sha256sum -c -
tar xzf source.tar.gz --strip-components=1
rm source.tar.gz
make -C src -j"${JOBS:-2}" redis-server redis-cli redis-benchmark
src/redis-server --version
