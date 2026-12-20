"""Discovery, cluster topology, server state, and live INFO stats tests."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest

from test_cluster import free_range, slot_keys
from votes import INSPECT, Voter, bootstrap
from wire import Client, Error, frame, redis, reply, running, server

REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")


def parse_info(raw):
    out = {}
    for line in raw.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        k, v = line.split(":", 1)
        out[k] = v
    return out


def as_map(value):
    if isinstance(value, dict):
        return value
    return dict(zip(value[::2], value[1::2]))


def colliding_keys(count=17):
    found = []
    n = 0
    while len(found) < count:
        key = f"coll-{n}".encode()
        h = 14695981039346656037
        for byte in key:
            h = ((h ^ byte) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
        if ((h ^ (h >> 32)) & 4095) == 0:
            found.append(key)
        n += 1
    return found


def parse_nodes(raw):
    text = raw.decode()
    self_count = 0
    rows = []
    for line in text.splitlines():
        parts = line.split(" ")
        assert len(parts) == 9, parts
        node_id, addr, flags, master, ping_sent, pong_recv, epoch, link, slots = parts
        ip_port, cport = addr.split("@", 1)
        ip, port = ip_port.rsplit(":", 1)
        lo, hi = slots.split("-", 1)
        if "myself" in flags.split(","):
            self_count += 1
        rows.append({
            "id": node_id,
            "ip": ip,
            "port": int(port),
            "cport": int(cport),
            "flags": flags,
            "master": master,
            "ping": int(ping_sent),
            "pong": int(pong_recv),
            "epoch": int(epoch),
            "link": link,
            "lo": int(lo),
            "hi": int(hi),
        })
    assert text.endswith("\n")
    assert self_count == 1
    return rows


class ServerApi(unittest.TestCase):
    def test_time_dbsize_role_reset_resp2_and_resp3(self):
        with server() as (port, _), Client(port) as c:
            for mode in (2, 3):
                c.command("HELLO", mode)
                before = int(time.time())
                t1 = c.command("TIME")
                after = int(time.time())
                self.assertEqual(len(t1), 2)
                self.assertTrue(all(isinstance(x, bytes) and x.isdigit() for x in t1))
                sec, usec = int(t1[0]), int(t1[1])
                self.assertLessEqual(before - 1, sec)
                self.assertLessEqual(sec, after + 1)
                self.assertGreaterEqual(usec, 0)
                self.assertLess(usec, 1_000_000)

                self.assertEqual(c.command("DBSIZE"), 0)
                self.assertEqual(c.command("SET", "a", "1"), b"OK")
                self.assertEqual(c.command("SET", "a", "2"), b"OK")
                self.assertEqual(c.command("SET", "tmp", "x", "PX", 80), b"OK")
                self.assertEqual(c.command("DBSIZE"), 2)
                time.sleep(0.12)
                self.assertEqual(c.command("DBSIZE"), 1)
                self.assertEqual(c.command("SET", "b", "3"), b"OK")
                self.assertEqual(c.command("GETDEL", "b"), b"3")
                self.assertEqual(c.command("DEL", "a"), 1)
                self.assertEqual(c.command("DBSIZE"), 0)

                self.assertEqual(c.command("ROLE"), [b"master", 0, []])

                for bad in [("TIME", "1"), ("DBSIZE", "1"), ("ROLE", "1"), ("RESET", "1")]:
                    self.assertIsInstance(c.command(*bad), Error)

                for sub in ("MYID", "NODES", "SHARDS"):
                    self.assertIsInstance(c.command("CLUSTER", sub), Error)

            # RESET must drop RESP3, name, library, and release while staying open.
            cid = c.command("CLIENT", "ID")
            self.assertEqual(c.command("HELLO", 3)[b"proto"], 3)
            self.assertEqual(c.command("CLIENT", "SETNAME", "sess"), b"OK")
            self.assertEqual(c.command("CLIENT", "SETINFO", "lib-name", "py"), b"OK")
            self.assertEqual(c.command("CLIENT", "SETINFO", "lib-ver", "9"), b"OK")
            c.sock.sendall(
                frame("GET", "missing")
                + frame("RESET")
                + frame("GET", "missing")
                + frame("CLIENT", "GETNAME")
                + frame("CLIENT", "ID")
            )
            self.assertEqual(c.file.readline(), b"_\r\n")
            self.assertEqual(c.file.readline(), b"+RESET\r\n")
            self.assertEqual(c.file.readline(), b"$-1\r\n")
            self.assertIsNone(reply(c.file))
            self.assertEqual(reply(c.file), cid)

    def test_command_table_registers_new_commands(self):
        with server() as (port, _), Client(port) as c:
            rows = {r[0]: r for r in c.command("COMMAND")}
            self.assertEqual(len(rows), c.command("COMMAND", "COUNT"))
            for name, flag in ((b"dbsize", b"readonly"), (b"time", b"fast"),
                               (b"role", b"fast"), (b"reset", b"fast")):
                self.assertIn(name, rows)
                row = rows[name]
                self.assertEqual(row[1], 1)
                self.assertEqual(row[2], [flag])
                self.assertEqual(row[3:6], [0, 0, 0])
            infos = c.command("COMMAND", "INFO", "DBSIZE", "time", "ROLE", "ReSeT")
            self.assertEqual([r[0] for r in infos], [b"dbsize", b"time", b"role", b"reset"])

    def test_info_live_counters_and_rejected_writes(self):
        with server() as (port, _), Client(port) as a:
            info0 = parse_info(a.command("INFO"))
            self.assertEqual(int(info0["connected_clients"]), 1)
            self.assertEqual(int(info0["keyspace_hits"]), 0)
            self.assertEqual(int(info0["keyspace_misses"]), 0)
            self.assertEqual(int(info0["rejected_writes"]), 0)
            cmds0 = int(info0["total_commands_processed"])

            with Client(port) as b:
                self.assertEqual(b.command("PING"), b"PONG")
                clients_now = parse_info(a.command("INFO", "CLIENTS"))
                self.assertEqual(int(clients_now["connected_clients"]), 2)

            self.assertEqual(a.command("SET", "k", "v"), b"OK")
            self.assertEqual(a.command("GET", "k"), b"v")          # hit
            self.assertIsNone(a.command("GET", "nope"))            # miss
            self.assertEqual(a.command("EXISTS", "k"), 1)          # hit
            self.assertEqual(a.command("EXISTS", "nope"), 0)       # miss
            self.assertEqual(a.command("TYPE", "k"), b"string")    # hit
            self.assertEqual(a.command("TYPE", "nope"), b"none")   # miss
            self.assertEqual(a.command("TTL", "k"), -1)            # hit
            self.assertEqual(a.command("TTL", "nope"), -2)         # miss
            self.assertEqual(a.command("GETDEL", "k"), b"v")       # hit
            self.assertIsNone(a.command("GETDEL", "k"))            # miss

            stats = parse_info(a.command("INFO", "STATS"))
            self.assertEqual(int(stats["keyspace_hits"]), 5)
            self.assertEqual(int(stats["keyspace_misses"]), 5)
            self.assertEqual(int(stats["rejected_writes"]), 0)
            # 1 INFO CLIENTS + 11 data commands after info0 (plus 1 INFO CLIENTS itself = 12 prior to this INFO STATS)
            self.assertGreaterEqual(int(stats["total_commands_processed"]), cmds0 + 12)
            # After b closed, connected_clients drops back to 1.
            clients_after = parse_info(a.command("INFO", "CLIENTS"))
            self.assertEqual(int(clients_after["connected_clients"]), 1)

            # Volatile mode uses random SipHash-2-4 seeds, so run the
            # deterministic FNV-1a bucket-0 collision check in durable mode.
            keys = colliding_keys(17)
            with tempfile.TemporaryDirectory() as d, server("--dir", d, "--init") as (dport, _), Client(dport) as dc:
                replies = dc.pipeline([("SET", k, "1") for k in keys])
                self.assertEqual(replies[:16], [b"OK"] * 16)
                self.assertIsInstance(replies[16], Error)
                self.assertTrue(replies[16].startswith(b"OOM "))
                stats_oom = parse_info(dc.command("INFO", "STATS"))
                self.assertEqual(int(stats_oom["rejected_writes"]), 1)

    def test_cluster_myid_nodes_shards_and_dbsize(self):
        keys = slot_keys()
        for count in (2, 3, 64):
            base = free_range(count)
            owner = 0 if count == 2 else 1
            port = base + owner
            hosts = [f"127.0.0.{1 + (i % 200)}" for i in range(count)]
            with server("--cluster", str(base), str(count), "--advertise", ",".join(hosts), port=port), \
                    Client(port) as c:
                expected_id = f"{port:040x}".encode()
                self.assertEqual(c.command("CLUSTER", "MYID"), expected_id)
                self.assertIsInstance(c.command("CLUSTER", "MYID", "extra"), Error)
                self.assertIsInstance(c.command("CLUSTER", "NODES", "extra"), Error)
                self.assertIsInstance(c.command("CLUSTER", "SHARDS", "extra"), Error)

                slots_reply = c.command("CLUSTER", "SLOTS")
                nodes = parse_nodes(c.command("CLUSTER", "NODES"))
                self.assertEqual(len(nodes), count)
                for i, (row, (lo, hi, snode)) in enumerate(zip(nodes, slots_reply)):
                    self.assertEqual(row["id"], snode[2].decode())
                    self.assertEqual(row["ip"], hosts[i])
                    self.assertEqual(row["port"], base + i)
                    self.assertEqual(row["cport"], base + i + 10000)
                    self.assertEqual(row["lo"], lo)
                    self.assertEqual(row["hi"], hi)
                    self.assertEqual(row["epoch"], 1)
                    self.assertEqual(row["link"], "connected")
                    if i == owner:
                        self.assertEqual(row["flags"], "myself,master")
                    else:
                        self.assertEqual(row["flags"], "master")

                for mode in (2, 3):
                    c.command("HELLO", mode)
                    shards = c.command("CLUSTER", "SHARDS")
                    self.assertEqual(len(shards), count)
                    for i, (raw_shard, (lo, hi, snode)) in enumerate(zip(shards, slots_reply)):
                        if mode == 3:
                            self.assertIsInstance(raw_shard, dict)
                        shard = as_map(raw_shard)
                        self.assertEqual(shard[b"slots"], [lo, hi])
                        self.assertEqual(len(shard[b"nodes"]), 1)
                        node_raw = shard[b"nodes"][0]
                        if mode == 3:
                            self.assertIsInstance(node_raw, dict)
                        node = as_map(node_raw)
                        self.assertEqual(node, {
                            b"id": snode[2],
                            b"port": base + i,
                            b"ip": hosts[i].encode(),
                            b"endpoint": hosts[i].encode(),
                            b"role": b"master",
                            b"replication-offset": 0,
                            b"health": b"online",
                        })

                # DBSIZE only counts keys stored on this owner.
                my_lo, my_hi = slots_reply[owner][:2]
                self.assertEqual(c.command("DBSIZE"), 0)
                self.assertEqual(c.command("SET", keys[my_lo], "ok"), b"OK")
                other_slot = 0 if owner != 0 else 16383
                self.assertIsInstance(c.command("SET", keys[other_slot], "nope"), Error)
                self.assertEqual(c.command("DBSIZE"), 1)

    def test_cluster_large_map_nodes_and_shards(self):
        port = free_range(1, minimum=10000)
        count = 256
        with server("--cluster", str(port), str(count), port=port), Client(port) as c:
            nodes = parse_nodes(c.command("CLUSTER", "NODES"))
            self.assertEqual(len(nodes), count)
            self.assertEqual(nodes[0]["lo"], 0)
            self.assertEqual(nodes[-1]["hi"], 16383)
            shards = c.command("CLUSTER", "SHARDS")
            self.assertEqual(len(shards), count)
            self.assertEqual(as_map(shards[0])[b"slots"], [0, 63])
            self.assertEqual(as_map(shards[-1])[b"slots"], [16320, 16383])

    def test_durable_dbsize_and_info(self):
        with tempfile.TemporaryDirectory() as d:
            with server("--dir", d, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "d1", "v1"), b"OK")
                self.assertEqual(c.command("SET", "d2", "v2"), b"OK")
                self.assertEqual(c.command("DBSIZE"), 2)
                info = parse_info(c.command("INFO"))
                self.assertEqual(info["ratdis_storage"], "local")
                self.assertIn("connected_clients", info)
                self.assertIn("total_commands_processed", info)
            with server("--dir", d) as (port, _), Client(port) as c:
                self.assertEqual(c.command("DBSIZE"), 2)
                self.assertEqual(c.command("ROLE"), [b"master", 0, []])

    def test_replicated_role_and_cluster_shards_offset(self):
        with ExitStack() as stack:
            base = free_range(6)
            paths = [Path(stack.enter_context(tempfile.TemporaryDirectory())) for _ in range(3)]
            group = bootstrap(paths, count=2, owner=0)
            voters = [Voter(path, base + 2 + i, i, owner=0, count=2, group=group) for i, path in enumerate(paths)]
            for v in voters:
                stack.enter_context(v.running())
            owner_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            key = slot_keys()[0]
            with server("--cluster", str(base), "2",
                        "--quorum", str(group), *(v.address() for v in voters),
                        "--dir", str(owner_dir), port=base) as (port, _), Client(port) as c:
                role0 = c.command("ROLE")
                self.assertEqual(role0[0], b"master")
                self.assertEqual(role0[1], 16)
                self.assertEqual(role0[2], [])
                self.assertEqual(c.command("SET", key, "val"), b"OK")
                expected_offset = voters[0].ask(INSPECT)[2][2]
                self.assertGreater(expected_offset, 16)
                role1 = c.command("ROLE")
                self.assertEqual(role1, [b"master", expected_offset, []])
                shards = c.command("CLUSTER", "SHARDS")
                self.assertEqual(len(shards), 2)
                self.assertEqual(as_map(as_map(shards[0])[b"nodes"][0])[b"replication-offset"], expected_offset)
                self.assertEqual(as_map(as_map(shards[1])[b"nodes"][0])[b"replication-offset"], 0)
                info = parse_info(c.command("INFO"))
                self.assertEqual(info["ratdis_storage"], "quorum")

    @unittest.skipUnless(REDIS, "requires Redis reference")
    def test_differential_against_redis(self):
        with redis(REDIS) as rport, server() as (port, _), Client(port) as a, Client(rport) as b:
            for mode in (2, 3):
                self.assertEqual(isinstance(a.command("HELLO", mode), dict), mode == 3)
                self.assertEqual(isinstance(b.command("HELLO", mode), dict), mode == 3)
                self.assertEqual(a.command("ROLE"), b.command("ROLE"))
                self.assertEqual(a.command("DBSIZE"), b.command("DBSIZE"))
                ta, tb = a.command("TIME"), b.command("TIME")
                self.assertEqual(len(ta), len(tb))
                self.assertLessEqual(abs(int(ta[0]) - int(tb[0])), 2)
                self.assertTrue(all(x.isdigit() for x in ta))

                seq = [
                    ("SET", "k1", "v1"),
                    ("DBSIZE",),
                    ("GET", "k1"),
                    ("GET", "miss"),
                    ("EXISTS", "k1"),
                    ("TYPE", "miss"),
                    ("TTL", "k1"),
                    ("GETDEL", "k1"),
                    ("DBSIZE",),
                ]
                self.assertEqual(a.pipeline(seq), b.pipeline(seq))

                # Compare RESET behavior in both modes.
                a.command("CLIENT", "SETNAME", "demo")
                b.command("CLIENT", "SETNAME", "demo")
                self.assertEqual(a.command("RESET"), b.command("RESET"))
                self.assertEqual(a.command("CLIENT", "GETNAME"), b.command("CLIENT", "GETNAME"))

            # Verify live INFO counter deltas match Redis.
            a.command("HELLO", 2)
            b.command("HELLO", 2)
            sa0 = parse_info(a.command("INFO", "STATS"))
            sb0 = parse_info(b.command("INFO", "STATS"))
            probe = [("SET", "d", "1"), ("GET", "d"), ("GET", "absent"), ("DEL", "d")]
            self.assertEqual(a.pipeline(probe), b.pipeline(probe))
            sa1 = parse_info(a.command("INFO", "STATS"))
            sb1 = parse_info(b.command("INFO", "STATS"))
            for field in ("keyspace_hits", "keyspace_misses"):
                self.assertEqual(int(sa1[field]) - int(sa0[field]),
                                 int(sb1[field]) - int(sb0[field]), field)

        # Compare cluster command schemas against Redis 8.12.2 cluster node.
        ref = free_range(3)
        argv = [str(Path(REDIS).resolve()), "--bind", "127.0.0.1", "--port", str(ref),
                "--cluster-enabled", "yes", "--cluster-port", str(ref + 1),
                "--save", "", "--appendonly", "no"]
        with redis(REDIS) as probe_port, Client(probe_port) as probe:
            if probe.command("CONFIG", "GET", "cluster-bus-port-protected-mode"):
                argv += ["--cluster-bus-port-protected-mode", "no"]
        with tempfile.TemporaryDirectory() as d, running(argv, ref, cwd=d), \
                Client(ref) as r, server("--cluster", str(ref + 2), "2", port=ref + 2), Client(ref + 2) as c:
            self.assertEqual(len(c.command("CLUSTER", "MYID")), len(r.command("CLUSTER", "MYID")))
            self.assertEqual(len(c.command("CLUSTER", "NODES").splitlines()[0].split()),
                             len(r.command("CLUSTER", "NODES").splitlines()[0].split()) + 1)  # +1 for slot range
            for mode in (2, 3):
                c.command("HELLO", mode)
                r.command("HELLO", mode)
                cs = as_map(c.command("CLUSTER", "SHARDS")[0])
                rs = as_map(r.command("CLUSTER", "SHARDS")[0])
                self.assertEqual(set(cs.keys()), set(rs.keys()))
                self.assertEqual(set(as_map(cs[b"nodes"][0]).keys()),
                                 set(as_map(rs[b"nodes"][0]).keys()))
