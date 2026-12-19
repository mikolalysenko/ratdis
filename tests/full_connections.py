"""Saturate the owner with live TCP sessions, reclaim slots and verify isolation.

Linux only. The default needs 16,416 descriptors per process, a matching
supply of loopback ports and room for server, driver and socket buffers.
This is a correctness and capacity test. The Python driver checks every reply.
"""
import argparse
import contextlib
import hashlib
import json
from pathlib import Path
import resource
import time

from wire import Client, SERVER, frame, reply, server


def check(actual, expected, context):
    if actual != expected:
        raise AssertionError(f"{context}: {actual!r} != {expected!r}")


def resources(count):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    need = count + 32
    if hard != resource.RLIM_INFINITY and hard < need:
        raise RuntimeError(f"RLIMIT_NOFILE hard limit {hard} is below {need}")
    if soft != resource.RLIM_INFINITY and soft < need:
        resource.setrlimit(resource.RLIMIT_NOFILE, (need, hard))


def name(i, generation):
    return f"connection-{generation}-{i}"


def attach(port, i, generation, cleanup):
    # The next accept may precede the FIN from a closing tenant.
    deadline = time.monotonic() + 4
    while True:
        c = Client(port)
        try:
            identity, prior, ok = c.pipeline([("CLIENT", "ID"), ("CLIENT", "GETNAME"),
                                              ("CLIENT", "SETNAME", name(i, generation))])
        except (EOFError, ConnectionResetError, BrokenPipeError):
            c.__exit__(None, None, None)
            if not generation or time.monotonic() >= deadline:
                raise
            time.sleep(.01)
            continue
        cleanup.enter_context(c)
        break
    if not isinstance(identity, int) or identity <= 0:
        raise AssertionError(f"invalid ID on connection {i}: {identity!r}")
    check((prior, ok), (None, b"OK"), f"new connection {i}")
    return c, identity, generation


def capacity(port):
    with Client(port) as extra:
        try:
            received = extra.command("PING")
        except (EOFError, ConnectionResetError, BrokenPipeError):
            return
        raise AssertionError(f"served an excess client: {received!r}")


def roundtrip(peers, turn):
    # A large set of outstanding replies, carrying a different binary value
    # and a connection-local identity for every token, including high bytes.
    prefix = frame("CLIENT", "ID") + frame("CLIENT", "GETNAME")
    for i, (c, _, _) in enumerate(peers):
        tag = i.to_bytes(4, "little") + turn.to_bytes(4, "big")
        c.sock.sendall(prefix + frame("ECHO", tag) + frame("GET", "partial"))
    for i in reversed(range(len(peers))):
        c, identity, gen = peers[i]
        tag = i.to_bytes(4, "little") + turn.to_bytes(4, "big")
        check([reply(c.file) for _ in range(4)], [identity, name(i, gen).encode(), tag, None],
              f"round {turn}, connection {i}")


def exercise(count, rounds):
    resources(count)
    start = time.monotonic()
    with server("--max-clients", str(count), "--idle-seconds", "0") as (port, proc), \
            contextlib.ExitStack() as cleanup:
        peers = [attach(port, i, 0, cleanup) for i in range(count)]
        identifiers = {identity for _, identity, _ in peers}
        check(len(identifiers), count, "distinct IDs")
        admitted = time.monotonic()
        capacity(port)
        for turn in range(rounds):
            roundtrip(peers, turn)
        # Close one in four, leaving a legal but unfinished write on each.
        # The server should keep the remaining sockets and recycle all holes.
        replaced = range(0, count, 4)
        for i in replaced:
            c = peers[i][0]
            c.sock.sendall(frame("SET", "partial", i)[:-1])
            c.__exit__(None, None, None)
        keep = peers[-1][0]
        check(keep.command("PING"), b"PONG", "surviving connection")
        for i in replaced:
            peers[i] = attach(port, i, 1, cleanup)
            identifiers.add(peers[i][1])
        check(len(identifiers), count + len(replaced), "recycled IDs")
        capacity(port)
        roundtrip(peers, rounds)
        status = Path(f"/proc/{proc.pid}/status").read_text().splitlines()
        peak = int(next(s for s in status if s.startswith("VmHWM:")).split()[1])
        check(proc.poll(), None, "owner exited")
        print(json.dumps(dict(sha256=hashlib.sha256(Path(SERVER).read_bytes()).hexdigest(),
                              clients=count, replaced=len(replaced), distinct_ids=len(identifiers),
                              commands_per_round=4 * count, checked_rounds=rounds + 1,
                              owner_peak_rss_kib=peak, admission_seconds=round(admitted - start, 3),
                              elapsed_seconds=round(time.monotonic() - start, 3))), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, default=16384)
    parser.add_argument("--rounds", type=int, default=4)
    args = parser.parse_args()
    if not (4 <= args.clients <= 16384 and args.clients % 4 == 0 and 1 <= args.rounds <= 1000):
        parser.error("use a multiple of 4 between 4 and 16384 and 1 to 1000 rounds")
    exercise(args.clients, args.rounds)


if __name__ == "__main__":
    main()
