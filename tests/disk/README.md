# Guest writeback and power loss test

The test boots Linux in QEMU using software emulation. No elevated host privileges, host mounts, physical block devices or host TCP ports are needed. Use a disposable directory, a trusted matching kernel and modules, static BusyBox with the Debian applets, e2fsprogs and qemu-system-x86_64. The server runs as UID 1000 in the guest. Allow about 1 GiB of memory and up to 2 GiB of temporary storage with `--cuts`.

For the same run as the release workflow, use `tests/disk/guest.sh ratdis-linux-x86_64.tar.gz` on x86-64 Debian or Ubuntu with Bash, Python 3, curl, e2fsprogs and dpkg. This verifies the archive's executable checksum and reports its revision. The script checks SHA-256 values for a Debian cloud kernel, matching virtio module and static BusyBox. It uses a local QEMU installation when available. Otherwise it downloads the emulator and dependencies using APT into a private temporary directory. It removes the directory on exit. No host packages are installed.

The [check workflow](../../.github/workflows/check.yml) runs the packaged test for every source-built or soak check and on demand with `disk=true`. The `disk-history` artifact includes the server digest, injected faults, observed persistence boundaries and reboot outcomes. The modeled drive can have different numbers of flushes on successive runs.

On Debian trixie with QEMU and e2fsprogs available, the kernel and BusyBox can be extracted without installing them. From the repository root run the following in a disposable Linux environment. The example assumes exactly one kernel under the extracted path.

```sh
mkdir -p build/guest
(
  cd build/guest
  kernel=$(apt-cache depends linux-image-cloud-amd64 | awk '/Depends: linux-image-[0-9]/{print $2; exit}')
  apt-get download busybox-static "$kernel"
  for package in ./*.deb; do dpkg-deb -x "$package" root; done
)
root=build/guest/root
python3 -B tests/disk/check.py --server bazel-bin/ratdis --cuts \
  --kernel "$root"/boot/vmlinuz-* --busybox "$root/usr/bin/busybox" \
  --module "$root"/usr/lib/modules/*/kernel/drivers/block/virtio_blk.ko.xz \
  --mkfs /usr/sbin/mkfs.ext4
```

The harness creates a 64 MiB ext4 image and exports it over a private Unix socket using [NBD](https://github.com/NetworkBlockDevice/nbd/blob/master/doc/proto.md). A write normally changes a volatile copy. A successful flush persists all dirty ranges. A forced unit access write persists its own range immediately. The emulated drive makes no spontaneous progress between requests. Reads see the current copy. The guest has no external network.

1. Commit a known string and check the reply on the wire.
2. Send a second SET and a dependent GET in one pipeline. In separate runs, fail the block write containing its payload and fail the first subsequent flush. Require a device error, a storage failure from the server, exit status 1 and zero returned bytes. Abruptly terminate the VM and discard the volatile copy.
3. Start a fresh kernel on the durable image, run offline recovery and validation, restart service and check the exact replies for both keys. The first key must survive and the failed write must be absent in these pre-publication cases.
4. In a successful control, cut power after receiving both replies and require both values. With `--cuts`, also boot each distinct stable image from just before the block write to the acknowledgement. The recovered states must make one transition from old to new. An ambiguous failure after publication may legitimately keep an unacknowledged change.

These cases exercise a real kernel, block stack and filesystem on a modeled drive. They don't cover arbitrary torn sectors, write reordering, dishonest flushes, controller firmware, media wear or every filesystem. The kernel, QEMU and the fixture are outside the Rattle proofs. Never run the guest init script on the host.
