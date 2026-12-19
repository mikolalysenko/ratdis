#!/usr/bin/env python3
"""Check one owner with PING and INFO over RESP2. Requires only Python 3."""
import argparse
import ipaddress
import socket
import sys
import time

REQUEST = b"*1\r\n$4\r\nPING\r\n*1\r\n$4\r\nINFO\r\n"
PREFIX = b"+PONG\r\n$"
MAX_INFO = 8192
DURABLE = ("ratdis_wal_bytes", "ratdis_wal_limit", "ratdis_clock_floor_ms", "ratdis_compactions")


def fields(payload):
    """Fail closed if a different RESP service happens to own the port."""
    info = {}
    for line in payload.decode("ascii").split("\r\n"):
        if line and not line.startswith("# "):
            key, sep, val = line.partition(":")
            if not sep or key in info:
                raise ValueError("malformed INFO field")
            info[key] = val
    storage = info.get("ratdis_storage")
    if (info.get("server_name") != "ratdis" or info.get("loading") != "0" or
            storage not in ("local", "volatile", "quorum") or
            info.get("cluster_enabled") not in ("0", "1") or not info.get("redis_version")):
        raise ValueError("wrong service or not ready")
    if storage != "volatile":
        for name in DURABLE:
            value = info.get(name, "")
            if not value.isdecimal() or len(value) > 20:
                raise ValueError(f"invalid {name}")
            info[name] = int(value)
        if not 16 <= info["ratdis_wal_bytes"] <= info["ratdis_wal_limit"]:
            raise ValueError("invalid journal size")
    return info


def probe(host, port, deadline):
    # Apply the deadline to the entire exchange, including fragmented replies.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        def arm():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("probe expired")
            sock.settimeout(left)
        arm()
        sock.connect((host, port))
        arm()
        sock.sendall(REQUEST)
        buf = bytearray()
        end = None
        while end is None or len(buf) < end:
            arm()
            part = sock.recv(4096)
            if not part:
                raise EOFError("short reply")
            buf.extend(part)
            if end is None:
                if not buf.startswith(PREFIX) and not PREFIX.startswith(buf):
                    raise ValueError("missing PONG or INFO")
                line = buf.find(b"\r\n", len(PREFIX))
                if line < 0:
                    if len(buf) > len(PREFIX) + 5:
                        raise ValueError("missing INFO length")
                    continue
                size = buf[len(PREFIX):line]
                if len(size) > 4 or not size.isdigit() or int(size) > MAX_INFO:
                    raise ValueError("invalid INFO length")
                start = line + 2
                end = start + int(size) + 2
        if len(buf) != end or not buf.endswith(b"\r\n"):
            raise ValueError("malformed INFO reply")
        return fields(buf[start:-2])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=ipaddress.IPv4Address, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6380)
    parser.add_argument("--storage", choices=("volatile", "local", "quorum"))
    parser.add_argument("--mode", choices=("standalone", "cluster"))
    parser.add_argument("--timeout", default=2.0, type=float, help="total seconds per attempt")
    parser.add_argument("--wait", default=0.0, type=float, help="retry connection failures for this many seconds")
    args = parser.parse_args()
    if not (1 <= args.port <= 65535 and 0 < args.timeout <= 600 and 0 <= args.wait <= 3600):
        parser.error("invalid port or duration")
    started = time.monotonic()
    until = started + args.wait
    while True:
        try:
            deadline = time.monotonic() + args.timeout
            info = probe(str(args.host), args.port, min(until, deadline) if args.wait else deadline)
            if args.storage and info["ratdis_storage"] != args.storage:
                raise ValueError("unexpected storage mode")
            if args.mode and info["cluster_enabled"] != str(int(args.mode == "cluster")):
                raise ValueError("unexpected cluster mode")
        except (OSError, ValueError, EOFError) as error:
            left = until - time.monotonic()
            if left > 0 and isinstance(error, (OSError, EOFError)):
                time.sleep(min(.2, left))
                continue
            print("ratdis_up 0")
            print(f"ratdis probe failed ({error})", file=sys.stderr)
            return 1
        print("ratdis_up 1")
        print("ratdis_cluster_enabled", info["cluster_enabled"])
        print(f'ratdis_storage_info{{mode="{info["ratdis_storage"]}"}} 1')
        if info["ratdis_storage"] != "volatile":
            for name in DURABLE:
                print(name, info[name])
        return 0


if __name__ == "__main__":
    sys.exit(main())
