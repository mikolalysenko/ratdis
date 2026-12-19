#!/usr/bin/env bash
# Package a successful Bazel verdict on Linux. Do not accept an arbitrary path
# to a development executable. CI independently rebuilds the same revision.
set -euo pipefail
export LC_ALL=C TZ=UTC
umask 022
root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"
src=$(cd ../rattle && pwd)
(cd "$src" && sha256sum --check "$root/tools/compiler.sha256")
test -x bazel-bin/ratdis
test ! -s bazel-bin/ratdis.verdict.axioms
test "$(bazel-bin/ratdis --version)" = "ratdis $(cat VERSION)"
rev=$(git rev-parse --verify HEAD)
stamp=$(git show -s --format=%ct "$rev")
git diff --quiet HEAD --
out=ratdis-linux-x86_64.tar.gz
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
dir="$work/payload"
mkdir -p "$dir/notices" "$dir/docs"
install -m 755 bazel-bin/ratdis "$dir/"
install -m 644 VERSION "$dir/"
install -m 644 docs/{build,design,operations,properties,replication,storage,quorum-proof,scaling,performance,lookup,fast-paths,release-plan}.md "$dir/docs/"
mkdir "$dir/deploy"
install -m 644 deploy/{README.md,ratdis.service} "$dir/deploy/"
install -m 755 deploy/probe.py "$dir/deploy/"

# The archive contains ratdis, not a Rattle or AnTT toolchain. Preserve the
# upstream notices and paths from the pinned source using the same inclusion
# rule as rattle/bootstrap/notices.sh. No generated compiler output.
(
  cd "$src"
  cp --parents LICENSE NOTICE "$dir/notices"
  find rattle antt x86-model -path rattle/build -prune -o -type f \
    -regex '.*/\(\(UN\)?LICEN[CS]E\|NOTICE\|COPYING\|COPYRIGHT\|AUTHORS\)[^/]*' \
    -exec cp --parents -t "$dir/notices" -- {} +
)
test -s "$dir/notices/rattle/LICENSE"
test -s "$dir/notices/rattle/NOTICE"
{
  printf 'ratdis_version=%s\n' "$(cat VERSION)"
  printf 'ratdis_revision=%s\n' "$rev"
  printf 'source=https://github.com/mikolalysenko/ratdis/tree/%s\n' "$rev"
  printf 'target=linux-x86_64-v3\n'
  printf 'bazel=%s\n' "$(cat .bazelversion)"
  printf 'rattle_revision=%s\n' "$(sed -n 's/^ref=//p' tools/rattle-source.sh)"
  printf 'compiler_sha256=%s\n' "$(cut -d' ' -f1 tools/compiler.sha256)"
  printf 'std_allowances_sha256=%s\n' "$(sha256sum "$src/rattle/library/std/specs/Allows.antt" | cut -d' ' -f1)"
  printf 'build=bazel build //:ratdis\n'
} > "$dir/BUILDINFO"
(
  cd "$dir"
  sha256sum ratdis > SHA256SUMS
  find . -type f ! -name MANIFEST.sha256 -print0 | sort -z | xargs -0 sha256sum > MANIFEST.sha256
  sha256sum -c --quiet MANIFEST.sha256
  tar --format=gnu --sort=name --mtime="@$stamp" --owner=0 --group=0 --numeric-owner \
    --mode='u=rwX,go=rX' -cf - -- * | gzip -n -9
) > "$work/archive"
# Verify an extraction before releasing the archive digest.
mkdir "$work/unpacked"
tar xzf "$work/archive" -C "$work/unpacked"
(cd "$work/unpacked" && sha256sum -c --quiet MANIFEST.sha256 && sha256sum -c SHA256SUMS)
mv "$work/archive" "$out"
sha256sum "$out" | tee "$out.sha256"
