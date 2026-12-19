#!/usr/bin/env bash
# Exercise a release archive in an unprivileged, software-emulated Linux guest.
set -euo pipefail
export LC_ALL=C
here=$(cd "$(dirname "$0")" && pwd)
archive=$(realpath "${1:?pass the checked ratdis-linux-x86_64.tar.gz}")
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
tar xzf "$archive" ratdis SHA256SUMS BUILDINFO
sha256sum -c SHA256SUMS
grep '^ratdis_revision=' BUILDINFO

# A matching kernel, module and static executable. Only the guest runs
# these files. Download into this private directory, never install them.
kernel=6.12.113+deb13-cloud-amd64
fetch_guest() {
    local path=$1 digest=$2 package=${1##*/}
    if [[ -n ${RATDIS_GUEST_DEBS:-} ]]; then
        cp "$RATDIS_GUEST_DEBS/$package" "$package"
    else
        curl --fail --silent --show-error --location --retry 3 --connect-timeout 15 \
            --max-time 180 "https://deb.debian.org/$path" -o "$package" ||
        curl --fail --silent --show-error --location --retry 3 --connect-timeout 15 \
            --max-time 180 "https://snapshot.debian.org/archive/${path%%/*}/20261218T000000Z/${path#*/}" -o "$package"
    fi
    echo "$digest  $package" | sha256sum -c -
    dpkg-deb -x "$package" guest
}
fetch_guest "debian-security/pool/updates/main/l/linux-signed-amd64/linux-image-${kernel}_6.12.113-1_amd64.deb" \
    59e24c4f0fca136b57b4a98aedea1222f0941ca5394a1265f911a2bd74256658
fetch_guest debian/pool/main/b/busybox/busybox-static_1.37.0-6+b9_amd64.deb \
    598a3fd92bdafc34cd81196b2952ad36e910e47a4ecf162f8ce5e8e262598e53

# Prefer a preinstalled system emulator. Otherwise resolve its dependencies
# against the runner's signed distribution indexes in a private APT cache.
qemu=()
if [[ -z ${RATDIS_QEMU_ROOT:-} ]] && ! command -v qemu-system-x86_64 >/dev/null; then
    mkdir -p apt/lists/partial apt/debs/partial
    cat >apt/private.conf <<'EOF'
#clear APT::Update::Post-Invoke;
#clear APT::Update::Post-Invoke-Success;
#clear APT::Update::Pre-Invoke;
EOF
    apt=(apt-get -c "$work/apt/private.conf" -o "Dir::State::lists=$work/apt/lists"
        -o "Dir::Cache=$work/apt" -o "Dir::Cache::archives=$work/apt/debs"
        -o Acquire::Languages=none -o Acquire::Retries=3 -o Debug::NoLocking=true)
    "${apt[@]}" update -qq
    "${apt[@]}" install -y --download-only --no-install-recommends --reinstall \
        qemu-system-x86 qemu-system-data seabios
    for package in apt/debs/*.deb; do dpkg-deb -x "$package" emulator; done
    RATDIS_QEMU_ROOT="$work/emulator/usr"
fi
if [[ -n ${RATDIS_QEMU_ROOT:-} ]]; then
    root=$RATDIS_QEMU_ROOT
    export LD_LIBRARY_PATH="$root/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    # Ubuntu splits the TCG accelerator out of the executable. QEMU
    # searches an absolute installation path unless told about this tree.
    export QEMU_MODULE_DIR="$root/lib/x86_64-linux-gnu/qemu"
    tcg=$(find "$root/lib" -name 'accel-tcg-x86_64.so' -printf '%h' -quit)
    if [[ -n $tcg ]]; then export QEMU_MODULE_DIR="$tcg"; fi
    qemu=(--qemu "$root/bin/qemu-system-x86_64" --bios "$root/share/seabios/bios-256k.bin"
        --firmware "$root/share/qemu")
    "$root/bin/qemu-system-x86_64" --version
else
    qemu-system-x86_64 --version
fi
# Keep the AF_UNIX path short even on a runner with a long workspace name.
module="$work/guest/usr/lib/modules/$kernel/kernel"
common=(--server "$work/ratdis" --kernel "$work/guest/boot/vmlinuz-$kernel"
    --busybox "$work/guest/usr/bin/busybox" --module "$module/drivers/block/virtio_blk.ko.xz"
    --mkfs /usr/sbin/mkfs.ext4 "${qemu[@]}")
mode=${2:-standalone}
case $mode in
    standalone|quorum|both) ;;
    *) echo "expected standalone, quorum or both" >&2; exit 2 ;;
esac
if [[ $mode != quorum ]]; then
    TMPDIR="$work" python3 -B "$here/check.py" "${common[@]}" --cuts
fi
if [[ $mode != standalone ]]; then
    TMPDIR="$work" python3 -B "$here/quorum.py" "${common[@]}" \
        --module "$module/net/core/failover.ko.xz" --module "$module/drivers/net/net_failover.ko.xz" \
        --module "$module/drivers/net/virtio_net.ko.xz"
fi
