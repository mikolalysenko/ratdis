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
                 socket_connect_timeout=2, socket_timeout=5) as r:
            if mode == "wide":
                rows = r.execute_command("CLUSTER", "SLOTS")
                assert len(rows) == count
                for i, (lo, hi, node) in enumerate(rows):
                    assert lo == hi == i
                    assert node == [b"127.0.0.1", port + i, f"{port+i:040x}".encode()]
                assert r.ping()
                print("redis-py", redis.__version__, "wide RESP", proto, flush=True)
                continue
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
            with r.pipeline(transaction=False) as p:
                for name, value in zip(names, values):
                    p.set(name, value)
                    p.exists(name)
                    p.strlen(name)
                    p.type(name)
                    p.pttl(name)
                    p.getdel(name)
                    p.unlink(name)
                assert p.execute() == [item for v in values for item in
                                       [True, 1, len(v), b"string", -1, v, 0]]
            with r.pipeline(transaction=False) as p:
                for name, value in zip(names, values):
                    p.set(name, value, nx=True, ex=600)
                    p.set(name, b"blocked", nx=True, get=True)
                    p.set(name, b"next", xx=True, get=True, keepttl=True)
                    p.pttl(name)
                    p.getdel(name)
                    p.set(name, b"absent", xx=True, get=True)
                answers = p.execute()
                for i, value in enumerate(values):
                    result = answers[6*i:6*i + 6]
                    assert result[:3] == [True, value, value] and result[4:] == [b"next", None]
                    assert 0 < result[3] <= 600000
            print("redis-py", redis.__version__, mode, "RESP", proto, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clients", nargs="+", choices=["redis-py", "node", "go"])
    options = parser.parse_args()
    if not __debug__:
        raise SystemExit("run with assertions enabled")
    for n, mode in [(1, "standalone"), (2, "cluster"), (3, "cluster"), (16384, "wide")]:
        # Decode the largest discovery reply through one connection, without
        # launching a server and a pool for every advertised endpoint.
        live = 1 if mode == "wide" else n
        print(f"Checking {n} configured, {live} active owner(s)", flush=True)
        with contextlib.ExitStack() as stack:
            port = free_range(live)
            args = ("--cluster", str(port), str(n)) if n > 1 else ()
            for i in range(live):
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
