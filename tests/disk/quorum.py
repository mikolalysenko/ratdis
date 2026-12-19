"""Exercise changing voter majorities on private guests with independent ext4 disks.

A maximum of two guests run at once. Each runs its own kernel, clock, voter
and, when asked, an owner. Only the serial console and socket pairs connect
them to the test. No network attachment to the host or the Internet.
"""
import contextlib
import hashlib
import os
from pathlib import Path
import queue
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

from check import CAPACITY, Disk, arguments, exact, frame, ramdisk


class Fabric:
    """Two private virtual NICs with a controllable break between them."""

    def __init__(self):
        self.ports = set()
        self.lock = threading.Lock()
        self.partition = False
        self.forwarded = 0
        self.dropped = 0

    def isolate(self):
        with self.lock:
            self.partition = True

    def forward(self, port, stop, errors):
        try:
            with port.makefile("rb") as wire:
                while not stop.is_set():
                    # QEMU netdev socket with an inherited stream descriptor.
                    header = exact(wire, 4)
                    size, = struct.unpack(">I", header)
                    if not 14 <= size <= 65536:
                        raise ValueError(f"invalid NIC frame length {size}")
                    packet = header + exact(wire, size)
                    with self.lock:
                        for other in self.ports - {port}:
                            if self.partition:
                                self.dropped += 1
                            else:
                                other.sendall(packet)
                                self.forwarded += 1
        except Exception as err:
            if not stop.is_set():
                errors.put(err)


def fixture(node, group, recovery, args):
    # The first owner observes an expiry on a fast clock. A replacement owner
    # several hours behind must not resurrect it. The final majority must
    # also exclude the write that hit a block error on its sole witness.
    read = frame("GET", "key") + frame("GET", "ttl") + frame("GET", "next")
    cases = {
        "initial": (frame("SET", "key", "one") + frame("SET", "ttl", "temp", "PX", 900)
                    + frame("GET", "ttl"), b"+OK\r\n+OK\r\n$4\r\ntemp\r\n+OK\r\n"),
        "first": (read, b"$3\r\none\r\n$-1\r\n$-1\r\n+OK\r\n"),
        "advance": (frame("SET", "key", "two"), b"+OK\r\n+OK\r\n"),
        "second": (read, b"$3\r\ntwo\r\n$-1\r\n$-1\r\n+OK\r\n"),
    }
    mode = "recover" if recovery else "boot"
    return ramdisk(args, f"{node} {group} {mode}", init="quorum-init", extra=cases)


class Machine:
    def __init__(self, node, proc, log, errors, timeout):
        self.node = node
        self.proc = proc
        self.log = log
        self.errors = errors
        self.timeout = timeout

    def expect(self, marker):
        deadline = time.monotonic() + self.timeout
        while True:
            if not self.errors.empty():
                raise self.errors.get()
            output = self.log.read_text(errors="replace")
            if self.proc.poll() is not None or "GUEST_FAILED" in output or time.monotonic() > deadline:
                raise RuntimeError(f"node {self.node} did not report {marker}")
            if marker in output:
                print(f"node {self.node} {marker.rstrip()}", flush=True)
                return output
            time.sleep(.05)

    def command(self, command, marker):
        self.proc.stdin.write((command + "\n").encode("ascii"))
        self.proc.stdin.flush()
        return self.expect(marker)


@contextlib.contextmanager
def boot(args, root, fabric, node, group, disk, *, fault="normal", recovery=False):
    """Power off unconditionally on exit and drop all volatile writes."""
    tmp = root / f"b{node}"
    tmp.mkdir(exist_ok=True)
    image = tmp / "initrd"
    image.write_bytes(fixture(node, group, recovery, args))
    log = tmp / "log"
    endpoint = root / f"v{node}"
    stop = threading.Event()
    errors = queue.Queue()
    port, guest = socket.socketpair()
    with socket.socket(socket.AF_UNIX) as listener, port, guest, log.open("wb") as output:
        listener.bind(os.fspath(endpoint))
        listener.listen(1)
        listener.settimeout(20)
        net = threading.Thread(target=fabric.forward, args=(port, stop, errors), daemon=True)
        storage = threading.Thread(target=disk.serve, args=(listener, fault, stop, errors), daemon=True)
        with fabric.lock:
            if len(fabric.ports) >= 2:
                raise RuntimeError("test requires a two-voter majority")
            fabric.ports.add(port)
        storage.start()
        net.start()
        firmware = (["-L", args.firmware] if args.firmware else [])
        if args.bios:
            firmware += ["-bios", args.bios]
        cmd = [args.qemu, *firmware, "-nodefaults", "-machine", "pc,accel=tcg", "-cpu", "max",
               "-m", "448M", "-kernel", args.kernel, "-initrd", image, "-no-reboot",
               "-rtc", f"base=2026-12-19T{12 - 3 * node:02d}:00:00,clock=host",
               "-append", "console=ttyS0 quiet panic=-1 init=/init random.trust_cpu=on",
               "-display", "none", "-serial", "stdio",
               "-netdev", f"socket,id=private,fd={guest.fileno()}",
               "-device", f"virtio-net-pci,netdev=private,mac=52:54:00:12:34:0{node},romfile=",
               "-blockdev", f"driver=nbd,server.type=unix,server.path={endpoint},node-name=data",
               "-device", "virtio-blk-pci,drive=data,write-cache=on"]
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=output, stderr=output,
                                    pass_fds=(guest.fileno(),))
            guest.close()
            machine = Machine(node, proc, log, errors, args.timeout)
            report = machine.expect(f"VOTER_UP {node} ")
            machine.clock = int(re.search(rf"VOTER_UP {node} (\d+)", report)[1])
            if recovery:
                if "RECOVERED_VOTER" not in report:
                    raise RuntimeError("missing offline voter recovery")
                machine.marker = "MARKER_ENFORCED" in report
                print("recovery fence", "marker" if machine.marker else "external", flush=True)
            yield machine
            if not errors.empty():
                raise errors.get()
        except Exception:
            print(log.read_text(errors="replace")[-2000:], file=sys.stderr)
            raise
        finally:
            stop.set()
            with fabric.lock:
                fabric.ports.remove(port)
            if proc is not None:
                proc.kill()
                proc.wait()
                proc.stdin.close()
            guest.close()
            port.shutdown(socket.SHUT_RDWR)
            net.join(5)
            storage.join(21)
            endpoint.unlink()
            if net.is_alive() or storage.is_alive():
                raise RuntimeError("guest workers did not finish")
            disk.reboot()
            print(f"node {node} powered off, {disk.flushes} flushes, {disk.failed} errors", flush=True)


def provision(args, root):
    # The ordinary provisioning command creates a fresh group. mkfs -d
    # preserves its journal files and frontier extended attributes.
    volumes = [root / f"node-{i}" for i in range(3)]
    for volume in volumes:
        volume.mkdir()
        for part in ("state", "owner"):
            (volume / part).mkdir(mode=0o700)
    group = int(subprocess.check_output([args.server, "--new-group", "0", "1",
                                         *(p / "state" for p in volumes)]))
    disks = []
    for volume in volumes:
        image = root / "image"
        with image.open("wb") as f:
            f.truncate(CAPACITY)
        subprocess.run([args.mkfs, "-q", "-F", "-I", "256", "-b", "4096", "-O",
                        "has_journal,ext_attr,extent,filetype", "-d", volume, image], check=True)
        disks.append(Disk(image.read_bytes()))
        image.unlink()
    return group, disks


def run(args, root, fault):
    group, disks = provision(args, root)
    fabric = Fabric()

    def machine(node, **options):
        return boot(args, root, fabric, node, group, disks[node], **options)

    # The three successive majorities intersect pairwise in one member.
    # Each takeover needs that member to supply the last acknowledged state.
    with machine(1) as b:
        with machine(0) as a:
            print(f"owner clock difference {a.clock - b.clock}s", flush=True)
            if a.clock - b.clock < 7200:
                raise RuntimeError("clock skew was not applied")
            a.command("seed", "FIRST_ACK_AND_EXPIRY")
        with machine(2, fault=fault) as c:
            b.command("promote", "SECOND_ACK")
            b.command("fault", "NO_QUORUM_REPLY")
            report = c.command("check-fault", "VOTER_RETIRED")
            aborted = "READ_ONLY_ABORT" in report
            if not (aborted and fault == "flush" or "MARKER_PRESENT" in report):
                raise RuntimeError("missing voter quarantine on a writable device")
            print("voter storage", "read-only" if aborted else "marked", flush=True)
            if disks[2].failed == 0 or "replica append or sync failed" not in report:
                raise RuntimeError("missing injected replica storage error")
    if any(d.flushes == 0 for d in disks):
        raise RuntimeError("missing storage barriers")
    with machine(0), machine(2, recovery=True) as c:
        if not aborted and not c.marker:
            raise RuntimeError("quarantine marker did not survive power loss")
        c.command("verify", "LAST_ACK_RECOVERED")
        fabric.isolate()
        c.command("isolated", "ISOLATED_OWNER_STOPPED")
    if not fabric.forwarded or not fabric.dropped:
        raise RuntimeError("private network or partition was not exercised")
    print(f"QUORUM_OK fault={fault} forwarded={fabric.forwarded} dropped={fabric.dropped}", flush=True)


def main():
    parser = arguments(__doc__)
    parser.add_argument("--fault", choices=("write", "flush", "both"), default="both")
    args = parser.parse_args()
    print("quorum server", hashlib.sha256(args.server.read_bytes()).hexdigest(), flush=True)
    for fault in (["write", "flush"] if args.fault == "both" else [args.fault]):
        print(f"fault={fault}", flush=True)
        with tempfile.TemporaryDirectory(prefix="rdq-") as folder:
            run(args, Path(folder), fault)


if __name__ == "__main__":
    main()
