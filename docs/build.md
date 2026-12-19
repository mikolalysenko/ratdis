# Building and checking Ratdis

Use a Linux x86-64-v3 builder. Bazelisk reads [.bazelversion](../.bazelversion). The local module in [MODULE.bazel](../MODULE.bazel) expects the Rattle checkout beside Ratdis.

## Compiler

The [source bootstrap](https://github.com/mikolalysenko/ratdis/actions/runs/50413072999) built the compiler from [Anthropic's pinned source](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56). It started with AnTT and the reference translator. The last two stages produced identical trees. The final compiler matched the [development compiler digest](../tools/compiler.sha256). This is reproducibility evidence. The compiler and its bootstrap are part of [Rattle's trusted base](https://github.com/anthropics/rattle/blob/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle/docs/THREAT_MODEL.md).

To build it locally, start in this repository and follow the [upstream prerequisites](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56/rattle#building-from-source). Budget several hours.

```sh
tools/rattle-source.sh ../rattle
(cd ../rattle/rattle && ./bootstrap.sh)
(cd ../rattle && sha256sum -c ../ratdis/tools/compiler.sha256)
tools/signal-effects.sh ../rattle
make check
```

If your checkout has a different name, adjust the path in the digest check. The [signal specifications](../tools/signal-effects.sh) add six effect bounds. The standard library must prove them against its original code. The faster development route is `tools/preview-toolchain.sh ../rattle` followed by `make check`. It checks the same source and compiler digests but downloads a third-party archive. Both routes run the full Ratdis proof when building `//:ratdis`. The `dev` and `fast` targets skip verification.

## Release build

Start the manual [bootstrap workflow](../.github/workflows/bootstrap.yml) on the pinned tree. After all three steps succeed, pass that run's numeric ID to the [check workflow](../.github/workflows/check.yml) as `source_run`. The compiler artifact expires after seven days, so repeat the bootstrap when necessary.

```sh
gh workflow run bootstrap.yml --ref main
# After checking completion, use the successful run ID
gh workflow run check.yml --ref main -f source_run="$RUN_ID"
```

Two fresh runners each verify the compiler hash and build the standard library and optimized program without a restored proof cache. The [package script](../tools/package.sh) fixes archive timestamps, ordering, owner and permissions. It includes the source revision, toolchain hashes, binary checksum, deployment documents, notices and a manifest. A separate job requires identical archive digests and successful checks before attesting the tested archive. Checks include the deliberately broken contracts, client matrix, reference comparisons, cluster routing, capacity workloads and extended fault history. Publishing a GitHub release is a separate step.

## Checking a downloaded release

Use a new directory. Read the release's source commit and compare it with the revision shown by GitHub and the extracted `BUILDINFO` file.

```sh
gh attestation verify ratdis-linux-x86_64.tar.gz -R mikolalysenko/ratdis \
  --signer-workflow mikolalysenko/ratdis/.github/workflows/check.yml \
  --deny-self-hosted-runners
sha256sum --check ratdis-linux-x86_64.tar.gz.sha256
mkdir -m 700 extracted
tar xzf ratdis-linux-x86_64.tar.gz -C extracted
(cd extracted && sha256sum --check --quiet MANIFEST.sha256 && cat BUILDINFO && ./ratdis --version)
```

The signature attests where the archive was built. For the specific behavioral guarantees and assumptions, read the [proof ledger](properties.md).
