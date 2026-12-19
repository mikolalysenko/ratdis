"""Exercise the supported subset through real, version-pinned Redis clients."""
import argparse
import contextlib
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from test_cluster import free_range
from wire import server


def redis_py(port, mode, count):
    import redis

    cls = redis.RedisCluster if mode == "cluster" else redis.Redis
    for proto in (2, 3):
        with cls(host="127.0.0.1", port=port, protocol=proto, client_name="ratdis-py",
                 socket_connect_timeout=2, socket_timeout=2) as r:
            names = [b"{foo}a", b"{bar}b", b"{c}c", b"{bar}d"]
            values = [b"value\r\n\x00\xff" + bytes([i]) for i in range(len(names))]
            if mode == "cluster":
                assert len(r.get_primaries()) == count
                assert {r.get_node_from_key(k).port for k in names} == set(range(port, port + count))
            with r.pipeline(transaction=False) as p:
                for name, value in zip(names, values):
                    p.set(name, value, px=60000)
                for name in names:
                    p.get(name)
                for name in names:
                    p.delete(name)
                for name in names:
                    p.get(name)
                assert p.execute() == [True] * 4 + values + [1] * 4 + [None] * 4
            print("redis-py", redis.__version__, mode, "RESP", proto, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clients", nargs="+", choices=["redis-py", "node", "go"])
    options = parser.parse_args()
    if not __debug__:
        raise SystemExit("run with assertions enabled")
    for n in (1, 2, 3):
        mode = "cluster" if n > 1 else "standalone"
        print(f"Checking {n} owner(s)", flush=True)
        with contextlib.ExitStack() as stack:
            port = free_range(n)
            args = ("--cluster", str(port), str(n)) if n > 1 else ()
            for i in range(n):
                stack.enter_context(server(*args, port=port + i))
            for client in options.clients:
                if client == "redis-py":
                    redis_py(port, mode, n)
                elif client == "go":
                    subprocess.run([os.environ["RATDIS_GO_CHECK"], str(port), mode],
                                   check=True, timeout=25)
                elif client == "node":
                    subprocess.run(["node", HERE / "node.cjs", str(port), mode],
                                   check=True, timeout=25)


if __name__ == "__main__":
    main()
