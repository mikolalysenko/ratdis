# A supervised local owner

This example runs one durable, standalone cache on `127.0.0.1:6380` in a Linux systemd user session. Use a dedicated unprivileged account, x86-64-v3 hardware, Python 3.11 or newer and local storage with working user xattrs and sync. Keep the cache on the same host as trusted clients. A user unit runs while its user manager is active. Check that your host keeps that manager running when sessions close.

## Install a verified release

Follow the [archive verification procedure](../docs/build.md) first. The following commands start in a directory containing the verified archive. They install in a versioned path, separate from the mutable state. Use the same shell for the next step.

```sh
set -eu
umask 077
base="$HOME/.local/share/ratdis"
mkdir -p "$base" "$HOME/.config/systemd/user" "$HOME/.local/state/ratdis"
new=$(mktemp -d "$base/release.XXXXXXXX")
tar xzf ratdis-linux-x86_64.tar.gz -C "$new"
(cd "$new" && sha256sum -c --quiet MANIFEST.sha256)
"$new/ratdis" --version
```

## First start only

The setup creates a new empty directory. If it already exists, inspect the existing owner and storage before doing anything else.

```sh
state="$HOME/.local/state/ratdis/default"
mkdir -m 700 "$state"
"$new/ratdis" --dir "$state" --init-only
ln -sT "$new" "$base/current"
install -m 0644 "$new/deploy/ratdis.service" "$HOME/.config/systemd/user/ratdis.service"
systemctl --user daemon-reload
systemctl --user enable --now ratdis.service
python3 -IB "$base/current/deploy/probe.py" --storage local --mode standalone
```

The [unit](ratdis.service) requests 2,048 descriptors, admits at most 1,024 clients and leaves the normal compaction threshold in place. Size memory for a full table, queued responses, the largest snapshot and the kernel socket buffers. Check the [connection budget](../docs/operations.md#connection-capacity) and your user's limits before increasing concurrency.

[systemd service settings](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html) make readiness part of startup. The probe has 280 seconds to obtain a response. Tune this and the five-minute unit timeout to measured worst-case restart time. `Restart=on-abnormal` retries unexpected signal deaths with a rate limit. A reported storage error exits nonzero and leaves the service stopped for investigation. The unit never initializes, repairs or resets a failed journal.

## Observe and recover

```sh
systemctl --user status ratdis.service
journalctl --user -u ratdis.service --since today
python3 -IB "$HOME/.local/share/ratdis/current/deploy/probe.py" --storage local --mode standalone
```

The [probe](probe.py) sends one RESP2 pipeline containing PING and INFO. It verifies the reply frames, service identity, loading state and optional storage and cluster expectations. It emits Prometheus text on stdout. Exit status zero and `ratdis_up 1` mean this owner responded. On failure it prints `ratdis_up 0`, emits a diagnostic on stderr and exits 1. Invalid arguments exit 2. Readiness is point-in-time. A quorum owner requires a majority even for these reads. Probe each shard separately. Monitor available disk space, sync latency, fallback rate, process restarts and memory pressure separately from these fields.

On failure, bypass the cache and inspect the service log, clock and storage. Follow the [storage runbook](../docs/storage.md). Never use `--init` or unconditional `--recover` in a restart command. Copy the entire stopped state directory, including xattrs, before any repair.

## Upgrade or roll back

Extract the next verified archive with the install commands above. Drain traffic, stop the unit and preserve the previous generation. Check compatibility offline. These commands assume that both versions read the same on-disk format and use the same service options.

```sh
state="$HOME/.local/state/ratdis/default"
previous=$(readlink "$base/current")
systemctl --user stop ratdis.service
"$new/ratdis" --dir "$state" --check
ln -sT "$new" "$base/next"
mv -Tf "$base/next" "$base/current"
systemctl --user start ratdis.service
```

Keep the previous binary until the new process passes readiness and application checks. To roll back, use the same stop, offline check and link replacement with `new=$previous`. Check the **current** data with the previous reader first. Restoring an old directory can discard acknowledged updates. For replicated groups use the separate [voter replacement and election procedure](../docs/replication.md).
