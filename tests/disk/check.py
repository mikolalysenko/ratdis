"""Run the checked server on a disposable Linux guest with a failing virtual SSD.

Runs unprivileged on the host. No /dev device, mount or network interface on
the host is used. The only block device is a private in-memory NBD image.
"""
import argparse
import errno
import gzip
import hashlib
import lzma
from pathlib import Path
import os
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from wire import frame

SENTINEL = b"ratdis-disk-fault-17ff3e4c-" * 100
CAPACITY = 64 << 20
BLOCK = 512
OPTIONS = 0x49484156454F5054
REQUEST = struct.Struct(">IIQQI")
REPLY = struct.Struct(">IIQ")


def exact(stream, n):
    data = stream.read(n)
    if len(data) != n:
        raise EOFError(f"short NBD packet {len(data)}/{n}")
    return data


def negotiate(sock, stream):
    # Fixed newstyle NBD with simple replies, no optional extensions.
    sock.sendall(struct.pack(">8sQH", b"NBDMAGIC", OPTIONS, 3))
    flags, = struct.unpack(">I", exact(stream, 4))
    if flags & 1 == 0 or flags & ~3:
        raise ValueError("unexpected NBD client flags")
    info = struct.pack(">QH", CAPACITY, 1 | 4 | 8)  # HAS_FLAGS, FLUSH, FUA
    while True:
        magic, option, size = struct.unpack(">QII", exact(stream, 16))
        if magic != OPTIONS or size > 65536:
            raise ValueError("invalid NBD option")
        exact(stream, size)

        def send(kind, payload=b""):
            sock.sendall(struct.pack(">QIII", 0x3E889045565A9, option, kind, len(payload)) + payload)

        if option == 1:  # EXPORT_NAME
            sock.sendall(info + (b"" if flags & 2 else bytes(124)))
            return
        if option == 7:  # GO
            send(3, b"\0\0" + info)
            send(1)
            return
        if option == 2:
            raise RuntimeError("NBD negotiation aborted")
        send(0x80000001)  # ERR_UNSUP


class Disk:
    """Writeback caching with ordered flushes and sector-atomic persistence."""

    def __init__(self, image, cuts=None):
        self.stable = bytearray(image)
        self.reboot()
        self.cuts = cuts
        self.snapshots = []
        self.flushes = 0
        self.failed = 0
        self.writes = 0

    def reboot(self):
        self.memory = self.stable.copy()
        self.dirty = set()
        self.updating = False

    def capture(self, phase, transition):
        if self.cuts and phase == "normal" and self.updating:
            digest = hashlib.sha256(self.stable).hexdigest()
            if self.snapshots and self.snapshots[-1][0] == digest:
                return
            if len(self.snapshots) >= 24:
                raise RuntimeError("too many persistence points")
            path = self.cuts / f"cut-{len(self.snapshots)}"
            path.write_bytes(self.stable)
            self.snapshots.append((digest, path, transition))

    def serve(self, listener, phase, stop, errors):
        try:
            with listener.accept()[0] as sock, sock.makefile("rb") as stream:
                negotiate(sock, stream)
                while not stop.is_set():
                    magic, kind, handle, offset, n = REQUEST.unpack(exact(stream, REQUEST.size))
                    if (magic != 0x25609513 or offset + n > CAPACITY or n % BLOCK or offset % BLOCK
                            or kind & ~0x1ffff):
                        raise ValueError(f"bad NBD request {magic:x} {kind} {handle} {offset} {n}")
                    end = offset + n
                    code = 0
                    payload = b""
                    if kind == 0:  # READ
                        payload = self.memory[offset:end]
                    elif kind & 0xffff == 1:  # WRITE, possibly forced unit access
                        block = exact(stream, n)
                        target = SENTINEL[:64] in block
                        if target and not self.updating:
                            self.updating = True
                            self.capture(phase, "before write")
                        if phase == "write" and target:
                            self.failed += 1
                            code = errno.EIO
                            print(f"device rejected write offset={offset} length={n}", flush=True)
                        else:
                            self.writes += 1
                            self.memory[offset:end] = block
                            if kind & 0x10000:
                                self.stable[offset:end] = block
                                self.capture(phase, 'FUA')
                            else:
                                self.dirty.add((offset, end))
                    elif kind == 3 and n == 0:  # FLUSH
                        if phase == "flush" and self.updating and self.failed == 0:
                            self.failed += 1
                            code = errno.EIO
                            print("device rejected a flush after the write", flush=True)
                        else:
                            for a, b in self.dirty:
                                self.stable[a:b] = self.memory[a:b]
                            self.dirty.clear()
                            self.flushes += 1
                            self.capture(phase, "flush")
                    elif kind == 2:
                        return
                    else:
                        raise RuntimeError(f"unnegotiated NBD command {kind}")
                    sock.sendall(REPLY.pack(0x67446698, code, handle) + payload)
        except Exception as e:
            if not stop.is_set():
                errors.put(e)


def ramdisk(args, phase, *, init="init", extra=None):
    # Write a newc archive directly. The guest kernel creates /dev/console.
    data = bytearray()
    ino = 0

    def add(name, mode, contents=b""):
        nonlocal ino
        ino += 1
        path = name.encode("ascii") + b"\0"
        fields = [ino, mode, 0, 0, 1, 0, len(contents), 0, 0, 0, 0, len(path), 0]
        data.extend(b"070701" + "".join(f"{f:08x}" for f in fields).encode() + path)
        data.extend(bytes(-len(data) % 4))
        data.extend(contents)
        data.extend(bytes(-len(data) % 4))

    for directory in ["bin", "dev", "proc", "sys", "modules", "volume", "wire", "tmp", "etc"]:
        add(directory, 0o40755)
    add("etc/passwd", 0o100644, b"root:x:0:0::/:/bin/sh\ntest:x:1000:1000::/:/bin/sh\n")
    add("etc/group", 0o100644, b"root:x:0:\ntest:x:1000:\n")
    add("bin/busybox", 0o100755, args.busybox.read_bytes())
    add("init", 0o100755, (HERE / init).read_bytes())
    add("ratdis", 0o100755, args.server.read_bytes())
    add("ratdis-fixture", 0o100644, phase.encode())
    for i, path in enumerate(args.module):
        content = path.read_bytes()
        if path.suffix == ".xz":
            content = lzma.decompress(content)
        add(f"modules/{i:04d}.ko", 0o100644, content)

    def case(name, pipeline, response):
        add("wire/" + name, 0o100644, pipeline + frame("QUIT"))
        add("wire/" + name + ".expected", 0o100644, response)

    seed = frame("SET", "safe", "stable")
    update = frame("SET", "next", SENTINEL) + frame("GET", "next")
    read = frame("GET", "safe") + frame("GET", "next")
    bulk = b"$%d\r\n" % len(SENTINEL) + SENTINEL + b"\r\n"
    case("ping", frame("PING"), b"+PONG\r\n+OK\r\n")
    case("seed", seed, b"+OK\r\n+OK\r\n")
    case("fault", update, b"")
    case("normal", update, b"+OK\r\n" + bulk + b"+OK\r\n")
    case("inspect", read, b"$6\r\nstable\r\n$-1\r\n+OK\r\n")
    add("wire/committed", 0o100644, b"$6\r\nstable\r\n" + bulk + b"+OK\r\n")
    for name, (pipeline, response) in (extra or {}).items():
        case(name, pipeline, response)
    add("TRAILER!!!", 0)
    return gzip.compress(data, mtime=0)


def boot(args, tmp, disk, phase):
    marker = {"inspect": "RECOVERY_OK", "normal": "AFTER_ACK"}.get(phase, "NO_DEPENDENT_REPLY")
    image = tmp / "initrd.gz"
    image.write_bytes(ramdisk(args, phase))
    endpoint = tmp / (phase + ".sock")
    log = tmp / (phase + ".log")
    stop = threading.Event()
    errors = queue.Queue()
    with socket.socket(socket.AF_UNIX) as listener, log.open("wb") as output:
        listener.bind(os.fspath(endpoint))
        listener.listen(1)
        listener.settimeout(15)
        worker = threading.Thread(target=disk.serve, args=(listener, phase, stop, errors),
                                  daemon=True)
        worker.start()
        firmware = []
        if args.firmware:
            firmware += ["-L", args.firmware]
        if args.bios:
            firmware += ["-bios", args.bios]
        cmd = [args.qemu, *firmware, "-nodefaults", "-machine", "pc,accel=tcg", "-cpu", "max",
               "-m", "384M", "-kernel", args.kernel, "-initrd", image, "-no-reboot",
               "-append", "console=ttyS0 quiet panic=-1 init=/init random.trust_cpu=on",
               "-display", "none", "-nic", "none", "-serial", "stdio",
               "-blockdev", f"driver=nbd,server.type=unix,server.path={endpoint},node-name=data",
               "-device", "virtio-blk-pci,drive=data,write-cache=on"]
        guest = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=output, stderr=output)
        try:
            deadline = time.monotonic() + args.timeout
            while True:
                report = log.read_text(errors="replace")
                if not errors.empty():
                    raise errors.get()
                if marker in report:
                    if phase in ("write", "flush") and (disk.failed == 0 or "SEED_ACK" not in report
                            or "journal append or sync failed" not in report):
                        raise RuntimeError("missing seed, device failure or server failure")
                    if disk.flushes == 0:
                        raise RuntimeError("no device flush observed")
                    outcome = "new" if "new RECOVERY_OK" in report else "old"
                    if phase == "inspect" and outcome + " RECOVERY_OK" not in report:
                        raise RuntimeError("missing recovery result")
                    label = f"{outcome} {marker}" if phase == "inspect" else marker
                    print(label, f"writes={disk.writes} flushes={disk.flushes} errors={disk.failed}", flush=True)
                    break
                if "GUEST_FAILED" in report or guest.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"guest failed in {phase}")
                time.sleep(.02)
        except Exception:
            print(log.read_text(errors="replace")[-3500:], file=sys.stderr)
            raise
        finally:
            stop.set()
            guest.kill()
            guest.wait()
            worker.join(16)
    if worker.is_alive():
        raise RuntimeError("NBD worker did not finish")
    disk.reboot()
    return outcome


def arguments(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--server", required=True, type=Path)
    parser.add_argument("--kernel", required=True, type=Path)
    parser.add_argument("--module", type=Path, action="append", default=[])
    parser.add_argument("--busybox", required=True, type=Path)
    parser.add_argument("--qemu", default="qemu-system-x86_64")
    parser.add_argument("--bios")
    parser.add_argument("--firmware")
    parser.add_argument("--mkfs", default="mkfs.ext4")
    parser.add_argument("--timeout", type=int, default=90)
    return parser


def main():
    parser = arguments(__doc__)
    parser.add_argument("--case", choices=["write", "flush", "normal", "all"], default="all")
    parser.add_argument("--cuts", action="store_true", help="boot each intermediate stable image")
    args = parser.parse_args()
    print("server", hashlib.sha256(args.server.read_bytes()).hexdigest(), flush=True)
    with tempfile.TemporaryDirectory(prefix="ratdis-disk-") as folder:
        root = Path(folder)
        image = root / "template"
        with image.open("wb") as f:
            f.truncate(CAPACITY)
        subprocess.run([args.mkfs, "-q", "-F", "-I", "256", "-b", "4096", "-O",
                        "has_journal,ext_attr,extent,filetype", image], check=True)
        for case in (["write", "flush", "normal"] if args.case == "all" else [args.case]):
            tmp = root / case
            tmp.mkdir()
            disk = Disk(image.read_bytes(), tmp if args.cuts else None)
            boot(args, tmp, disk, case)
            recovered = boot(args, tmp, disk, "inspect")
            if recovered != ("new" if case == "normal" else "old"):
                raise RuntimeError(f"incorrect recovery in {case}")
            if args.cuts and case == "normal":
                states = []
                for i, (digest, path, event) in enumerate(disk.snapshots):
                    sandbox = tmp / f"boot-{i}"
                    sandbox.mkdir()
                    print(f"cut {i} at {event}, SHA256 {digest}", flush=True)
                    states.append(boot(args, sandbox, Disk(path.read_bytes()), "inspect"))
                if (len(states) < 3 or states[0] != "old" or states[-1] != "new"
                        or ("new", "old") in zip(states, states[1:])):
                    raise RuntimeError(f"unexpected durable states {states}")


if __name__ == "__main__":
    main()
