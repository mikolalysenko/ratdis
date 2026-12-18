#!/usr/bin/env bash
# Run in the rattle/ subdirectory of a clean checkout from rattle-source.sh.
# Split upstream's schedule at the resumable work folder and stage 1 binary
# to fit GitHub's per-job limit. No prebuilt Rattle or Bazel cache is used.
set -euo pipefail
phase=${1:?pass frontend, backend or selfhost}
case "$phase" in frontend|backend|selfhost) ;; *) exit 2 ;; esac
test -f bootstrap/steps.sh
(cd ../antt && rustup target add x86_64-unknown-linux-musl)
source bootstrap/steps.sh
mkdir -p build/stage{1..5}
export ANTT_CACHE_DIR=$PWD/build/stage1/antt-cache
build_antt
generate_sources
bootstrap/mounts/generate.sh

case "$phase" in
  frontend)
    # Stage 0 caches each completed translation. Stop just before assembly
    # in this disposable checkout. The next job runs the entire original
    # stage0.sh over the saved work, including its final consistency checks.
    driver=reference/stage0/stage0.sh
    grep -q '^".*assemble.sh" made$' "$driver"
    cp "$driver" "$driver.orig"
    trap 'mv "$driver.orig" "$driver"' EXIT
    sed -i '/^".*assemble.sh" made$/,$d' "$driver"
    compile_with_antt build/stage1/bootstrap
    test -s build/stage1/bootstrap.work/src/Whole.antt
    tar --zstd -cf ../../frontend.tar.zst build/stage1
    ;;
  backend)
    tar --zstd -xf ../../frontend.tar.zst
    compile_with_antt build/stage1/bootstrap
    test -x build/stage1/bootstrap
    tar -cf ../../stage1.tar build/stage1/bootstrap
    ;;
  selfhost)
    tar -xf ../../stage1.tar
    test -x build/stage1/bootstrap
    # Run the original commands, including the comparison of stages 4 and 5.
    source <(sed -n '/^echo "Stage 2"$/,$p' bootstrap.sh)
    test -x build/rattle
    sha256sum build/rattle
    ;;
esac
