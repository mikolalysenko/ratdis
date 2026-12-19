"""Replay clock faults through a disposable instrumented copy of the server.

Linux normally answers clock_gettime via the vDSO, so a syscall filter can
miss the call. Feed native timespecs at that one call site instead. The
instrumented build is only a test fixture. Reopen with RATDIS afterwards.
"""
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time

from test_journal import FRONTIER, boundary
from test_recovery import encode, watermark
from test_split import freeze, records
from wire import Client, SERVER, port_number, server


def instrument(work):
    root = Path(__file__).resolve().parents[1]
    rattle = os.environ.get("RATTLE", root.parent / "rattle/rattle")
    shutil.copytree(root / "src", work / "src")
    shutil.copyfile(root / "Makefile", work / "Makefile")
    clock = work / "src/clock.rt"
    text = clock.read_text()
    site = "linux::clock_gettime(id, &mut time) != 0"
    if text.count(site) != 1:
        raise RuntimeError("stale clock injection site")
    clock.write_text(text.replace(site, "linux::read(0, &mut time) != 16"))
    subprocess.run(["make", "-s", "fast", f"RATTLE={Path(rattle).resolve()}",
                    "OUT=build"], cwd=work, check=True)
    return work / "build/ratdis-fast"


def stamp(ms, extra=0):
    return struct.pack("<qQ", ms // 1000, ms % 1000 * 1000000 + extra)


def failed(proc):
    assert proc.returncode == 1 and b"ratdis:" in proc.stderr, proc


def script(binary, args, inputs):
    return subprocess.run([binary, *args], input=inputs, capture_output=True, timeout=5)


def regression(binary, source):
    # Accept at boot=300. The next reading is later than the initial
    # reading but earlier than the last one. The command must not run.
    port = port_number()
    args = [binary, "--port", str(port), "--dir", source, "--idle-seconds", "0"]
    ticks = [stamp(t) for t in (2000, 100, 300, 250)]
    with tempfile.TemporaryFile() as inputs:
        inputs.write(b"".join(ticks) + stamp(300) * 128)
        inputs.seek(0)
        with subprocess.Popen(args, stdin=inputs, stderr=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        client = Client(port)
                        break
                    except ConnectionRefusedError:
                        if proc.poll() is not None or time.monotonic() > deadline:
                            raise
                        time.sleep(.005)
                with client:
                    try:
                        reply = client.command("SET", "key", "wrong")
                        raise AssertionError(reply)
                    except (EOFError, ConnectionError):
                        pass
                assert proc.wait(timeout=5) == 1 and b"ratdis:" in proc.stderr.read()
                assert inputs.tell() == 64
            finally:
                if proc.poll() is None:
                    proc.kill()


def check(work):
    if not Path(SERVER).is_file():
        raise FileNotFoundError(f"set RATDIS to the checked server, missing {SERVER}")
    binary = instrument(work)
    source = work / "original"
    source.mkdir(mode=0o700)
    subprocess.run([SERVER, "--dir", source, "--init-only"], check=True)
    wal = source / "ratdis.wal"
    data = wal.read_bytes()
    data += encode(len(data), 0, b"key", b"safe")
    data += encode(len(data), 0, b"leased", b"temporary", 2050)
    data += watermark(len(data), 2000)
    wal.write_bytes(data)
    os.setxattr(wal, FRONTIER, boundary(len(data)))
    # Reopening for service can replace the inode with a synced copy.
    before = freeze(wal)[3:]

    for values in (b"", stamp(1), stamp(-1), stamp(0), stamp(1000, 1000000000),
                   stamp(2**63), stamp(1) + stamp(-1), stamp(1) + stamp(2**63)):
        failed(script(binary, ["--dir", source, "--port", str(port_number())], values))
        assert freeze(wal)[3:] == before
    regression(binary, source)
    assert freeze(wal)[3:] == before
    before = freeze(wal)
    for i, (wall, boot, sample, expected) in enumerate((
            (1000, 400, None, None), (1000, 400, 399, None),
            (1000, 400, 449, 2049), (1000, 400, 450, 2050),
            (2100, 400, 450, 2150), (2**63 - 2, 0, 5, 2**63 - 1))):
        children = [work / f"child{i}.{j}" for j in range(2)]
        for path in children:
            path.mkdir(mode=0o700)
        readings = stamp(wall, 999999) + stamp(boot, 999999)
        result = script(binary, ["--split", source, "0", "1", *children],
                        readings + (b"" if sample is None else stamp(sample)))
        assert freeze(wal) == before
        if expected is None:
            failed(result)
            assert all(not list(path.iterdir()) for path in children)
            continue
        assert result.returncode == 0, result
        keys = []
        for path in children:
            clock, *cells = records((path / "ratdis.wal").read_bytes())
            assert clock == (65536, b"", b"", expected)
            keys.extend(row[1] for row in cells)
        assert sorted(keys) == ([b"key", b"leased"] if expected < 2050 else [b"key"])

    with server("--dir", source) as (port, _), Client(port) as c:
        assert c.pipeline([("GET", "key"), ("GET", "leased")]) == [b"safe", None]
    print("clock faults, cutoff, rollback, saturation and clean reopen passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        check(Path(temp))
