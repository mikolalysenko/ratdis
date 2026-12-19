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


def redis_py(port, mode):
    import redis

    cls = redis.RedisCluster if mode == "cluster" else redis.Redis
    for proto in (2, 3):
        with cls(host="127.0.0.1", port=port, protocol=proto, client_name="ratdis-py",
                 socket_connect_timeout=2, socket_timeout=2) as r:
            names = [b"{foo}a", b"{bar}b", b"{foo}c", b"{bar}d"]
            values = [b"value\r\n\x00\xff" + bytes([i]) for i in range(len(names))]
            if mode == "cluster":
                assert len(r.get_primaries()) == 2
                assert r.get_node_from_key(names[0]).port != r.get_node_from_key(names[1]).port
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
    for mode in ("standalone", "cluster"):
        with contextlib.ExitStack() as stack:
            n = 2 if mode == "cluster" else 1
            port = free_range(n)
            args = ("--cluster", str(port), str(n)) if n == 2 else ()
            for i in range(n):
                stack.enter_context(server(*args, port=port + i))
            for client in options.clients:
                if client == "redis-py":
                    redis_py(port, mode)
                elif client == "go":
                    subprocess.run([os.environ["RATDIS_GO_CHECK"], str(port), mode],
                                   check=True, timeout=25)
                elif client == "node":
                    subprocess.run(["node", HERE / "node.cjs", str(port), mode],
                                   check=True, timeout=25)


if __name__ == "__main__":
    main()
