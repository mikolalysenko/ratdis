# Guest writeback and power loss test

The test boots Linux in QEMU using software emulation. No elevated host privileges, host mounts, physical block devices or host TCP ports are needed. Use a disposable directory, a trusted matching kernel and modules, static BusyBox with the Debian applets, e2fsprogs and qemu-system-x86_64. The server runs as UID 1000 in the guest. Allow about 1 GiB of memory and up to 2 GiB of temporary storage with `--cuts`.

For the same run as the release workflow, use `tests/disk/guest.sh ratdis-linux-x86_64.tar.gz both` on x86-64 Debian or Ubuntu with Bash, Python 3, curl, e2fsprogs and dpkg. This verifies the archive's executable checksum and reports its revision. The script checks SHA-256 values for a Debian cloud kernel, matching virtio modules and static BusyBox. It uses a local QEMU installation when available. Otherwise it downloads the emulator and dependencies using APT into a private temporary directory. It removes the directory on exit. No host packages are installed.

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

## Three-voter power loss, storage errors and partitions

Pass `quorum` for just this fixture, `both` for both suites or omit the mode for the single-server test. Allow 2 GiB of available RAM for the quorum test. The controller uses three freshly provisioned ext4 images and runs two 448 MiB guests at a time. Each has its own Linux kernel, clock and disk. Their virtio NICs exchange private Ethernet frames over inherited [QEMU socket connections](https://www.qemu.org/docs/master/system/invocation.html). The controller can discard all traffic without terminating either guest.

The fixture runs the sequence twice, first with a write error and then with a flush error.

1. Voters 0 and 1 elect an owner on guest 0. Store a value and an expiring key. Check the live and expired replies, then cut power to guest 0.
2. Voters 1 and 2 elect on guest 1, whose clock is three hours behind guest 0. Confirm the value and the observed expiry, then overwrite the value and check the acknowledgement.
3. Fail voter 2's block write or flush after the next SET reaches the device. Require no bytes in reply to SET, GET and QUIT. Require status 1 from both the owner and the failed voter. Terminate the guests and discard all volatile device writes.
4. Boot voters 0 and 2 from stable images. On a writable filesystem, require that the failure marker survived and blocks ordinary validation. A failed flush can abort the ext4 journal and prevent even creating the marker. In that case require a read-only remount diagnostic and a failed probe write. The controller independently blocks automatic restart in both cases. Restore the device, run offline recovery and validate before starting voter 2.
5. Elect on guest 2. This majority must recover the last acknowledged overwrite from voter 2, preserve the expiry and exclude the specific pre-publication update. Partition both live guests and require the owner to stop after losing its majority.

The model assumes the surviving durable images are trustworthy. A different failure after publication can leave a write committed without a reply. All guests share a physical host. This test does not establish independence of real failure domains, arbitrary partition safety or a bound on takeover time. The [sample run](../../docs/evidence/3d45a7a-quorum.log) gives the digest and event order.
