"""Connection setup and negotiated response formats."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_cluster import free_range
from wire import Client, Error, frame, redis, reply, server

CLI = os.environ.get("REDIS_CLI") or shutil.which("redis-cli")
REDIS = os.environ.get("REDIS_SERVER") or shutil.which("redis-server")
VERSION = (Path(__file__).resolve().parents[1] / "VERSION").read_bytes().strip()


class Handshake(unittest.TestCase):
    def test_pipeline_changes_protocol_only_at_hello(self):
        with server() as (port, _), Client(port) as a, Client(port) as b:
            cmds = [("GET", "nil"), ("hELLo", 3, "setNAME", "alpha"),
                    ("GET", "nil"), ("hello", 4), ("GET", "nil"),
                    ("HELLO", 2), ("GET", "nil"), ("CLIENT", "GETNAME")]
            a.sock.sendall(b"".join(frame(*q) for q in cmds))
            self.assertEqual(a.file.readline(), b"$-1\r\n")
            hello = reply(a.file)
            first = hello[b"id"]
            self.assertEqual(hello, {b"server": b"ratdis", b"version": VERSION, b"proto": 3,
                                     b"id": first, b"mode": b"standalone", b"role": b"master",
                                     b"modules": []})
            self.assertGreater(first, 0)
            self.assertEqual(a.file.readline(), b"_\r\n")
            self.assertTrue(reply(a.file).startswith(b"NOPROTO"))
            self.assertEqual(a.file.readline(), b"_\r\n")
            hello2 = reply(a.file)
            self.assertIsInstance(hello2, list)
            self.assertEqual(dict(zip(hello2[::2], hello2[1::2])), {**hello, b"proto": 2})
            self.assertEqual(a.file.readline(), b"$-1\r\n")
            self.assertEqual(reply(a.file), b"alpha")
            self.assertIsNone(b.command("CLIENT", "GETNAME"))
            self.assertNotEqual(b.command("CLIENT", "ID"), first)
            self.assertEqual(a.command("CLIENT", "ID"), first)

    def test_select_and_client_metadata(self):
        with server() as (port, _), Client(port) as c:
            self.assertEqual(c.pipeline([("CLIENT", "SETINFO", "lib-name", "redis-py"),
                                         ("client", "setinfo", "lib-ver", "7"),
                                         ("CLIENT", "SETNAME", "first"), ("select", "0")]),
                             [b"OK"] * 4)
            for cmd in [("SELECT", 1), ("CLIENT", "SETNAME", "a b"),
                        ("HELLO", 3, "SETNAME", b"\x00"), ("HELLO", 3, "AUTH", "default", "x"),
                        ("AUTH", "x"), ("CLIENT", "SETINFO", "bad", "x")]:
                self.assertIsInstance(c.command(*cmd), Error)
            self.assertEqual(c.command("CLIENT", "GETNAME"), b"first")
            self.assertIsInstance(c.command("HELLO"), list)
            self.assertEqual(c.command("CLIENT", "SETNAME", b""), b"OK")
            self.assertIsNone(c.command("CLIENT", "GETNAME"))
            self.assertEqual(c.command("echo", b"\r\n\x00\xff"), b"\r\n\x00\xff")

    def test_quit_and_transaction_refusal_stop_suffix(self):
        with tempfile.TemporaryDirectory() as d:
            with server("--dir", d, "--init") as (port, _):
                for terminal in [("quit",), ("MULTI",), ("WATCH", "k")]:
                    with Client(port) as c:
                        c.sock.sendall(frame("SET", "k", "first") + frame(*terminal)
                                       + frame("SET", "k", "never") + frame("EXEC"))
                        self.assertEqual(reply(c.file), b"OK")
                        if terminal[0] == "quit":
                            self.assertEqual(reply(c.file), b"OK")
                        else:
                            self.assertIsInstance(reply(c.file), Error)
                        self.assertEqual(c.file.read(1), b"")
                    with Client(port) as check:
                        self.assertEqual(check.command("GET", "k"), b"first")
            with server("--dir", d) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "k"), b"first")

    @unittest.skipUnless(REDIS, "requires Redis reference")
    def test_data_in_both_modes_against_redis(self):
        actions = [("PING",), ("PING", b"\r\n\x00"), ("ECHO", b""), ("SELECT", 0),
                   ("GET", "k"), ("SET", "k", b"\0\r\n", "PX", 60000), ("GET", "k"),
                   ("DEL", "k"), ("GET", "k"), ("DEL", "k"), ("CLIENT", "SETNAME", "demo"),
                   ("CLIENT", "GETNAME"), ("CLIENT", "SETINFO", "lib-name", "one")]
        with redis(REDIS) as r, server() as (p, _), Client(p) as a, Client(r) as b:
            for mode in [2, 3, 2, 3]:
                for c in [a, b]:
                    self.assertEqual(isinstance(c.command("HELLO", mode), dict), mode == 3)
                self.assertEqual(a.pipeline(actions), b.pipeline(actions))

    @unittest.skipUnless(CLI, "requires redis-cli")
    def test_redis_cli_3_cluster(self):
        base = free_range(2)
        args = ("--cluster", str(base), "2")
        with server(*args, port=base), server(*args, port=base + 1), Client(base) as c:
            self.assertEqual(c.command("HELLO", 3)[b"mode"], b"cluster")
            for cmd, expected in [(("SET", "foo", "value"), b"OK"), (("GET", "foo"), b"value")]:
                run = subprocess.run([CLI, "-3", "--raw", "-c", "-p", str(base), *cmd],
                                     capture_output=True, check=True, timeout=5)
                self.assertEqual(run.stdout.strip(), expected)


class Discovery(unittest.TestCase):
    def test_command_key_positions_and_arity(self):
        with server() as (port, _), Client(port) as c:
            for mode in (2, 3):
                c.command("HELLO", mode)
                commands = c.command("COMMAND")
                rows = {row[0]: row for row in commands}
                self.assertEqual(len(rows), c.command("COMMAND", "COUNT"))
                self.assertEqual(c.command("command", "info"), commands)
                self.assertEqual(c.command("COMMAND", "INFO", "get", "unknown", "SeT"),
                                 [rows[b"get"], None, rows[b"set"]])
                flags = {
                    **dict.fromkeys([b"get", b"ttl", b"pttl", b"expiretime", b"pexpiretime", b"getrange", b"substr", b"mget",
                                     b"hget", b"hexists", b"hlen", b"hgetall", b"hmget", b"hkeys", b"hvals",
                                     b"llen", b"lrange", b"lindex",
                                     b"sismember", b"smembers", b"scard", b"smismember", b"sunion", b"sinter", b"sdiff",
                                     b"zscore", b"zrange", b"zcard", b"zrank", b"zrevrank", b"zrevrange", b"zcount"], [b"RO", b"access"]),
                    **dict.fromkeys([b"type", b"exists", b"touch", b"strlen", b"hstrlen"], [b"RO"]),
                    **dict.fromkeys([b"del", b"unlink"], [b"RM", b"delete"]),
                    **dict.fromkeys([b"set", b"setex", b"psetex", b"setnx", b"mset"], [b"OW", b"update"]),
                    b"msetnx": [b"OW", b"insert"],
                    **dict.fromkeys([b"getset", b"getex", b"append", b"incr", b"decr", b"incrby", b"decrby",
                                     b"expire", b"pexpire", b"expireat", b"pexpireat", b"persist", b"hincrby", b"zincrby"], [b"RW", b"access", b"update"]),
                    **dict.fromkeys([b"setrange", b"hset", b"lpush", b"rpush", b"lset", b"sadd", b"zadd"], [b"RW", b"update"]),
                    b"hsetnx": [b"RW", b"insert"],
                    **dict.fromkeys([b"ltrim", b"lrem"], [b"RW", b"delete"]),
                    **dict.fromkeys([b"getdel", b"hdel", b"lpop", b"rpop", b"srem", b"zrem"], [b"RW", b"access", b"delete"]),
                }
                arities = {
                    b"set": -3, b"setex": 4, b"psetex": 4, b"getrange": 4, b"substr": 4,
                    b"getex": -2, b"setrange": 4, b"del": -2, b"exists": -2, b"unlink": -2,
                    b"touch": -2, b"mget": -2, b"mset": -3, b"msetnx": -3,
                    b"setnx": 3, b"getset": 3, b"append": 3, b"incrby": 3, b"decrby": 3,
                    b"expire": 3, b"pexpire": 3, b"expireat": 3, b"pexpireat": 3,
                    b"hset": -4, b"hget": 3, b"hdel": -3, b"hexists": 3, b"hmget": -3, b"hincrby": 4,
                    b"hsetnx": 4, b"hstrlen": 3,
                    b"lpush": -3, b"rpush": -3, b"lrange": 4, b"lindex": 3,
                    b"lset": 4, b"ltrim": 4, b"lrem": 4,
                    b"sadd": -3, b"srem": -3, b"sismember": 3,
                    b"smismember": -3, b"sunion": -2, b"sinter": -2, b"sdiff": -2,
                    b"zadd": -4, b"zrem": -3, b"zscore": 3, b"zrange": -4,
                    b"zincrby": 4, b"zrank": 3, b"zrevrank": 3, b"zrevrange": -4, b"zcount": 4,
                }
                dual = {
                    b"rename": [b"OW", b"update"],
                    b"renamenx": [b"OW", b"insert"],
                }
                multi1 = {b"del", b"exists", b"unlink", b"touch", b"mget", b"sunion", b"sinter", b"sdiff"}
                multi2 = {b"mset", b"msetnx"}
                self.assertEqual({name for name, row in rows.items() if row[3:6] != [0, 0, 0]}, set(flags) | set(dual))
                for name, dst_flags in dual.items():
                    row = rows[name]
                    self.assertEqual(len(row), 10)
                    self.assertEqual(row[1], 3)
                    self.assertEqual(row[3:6], [1, 2, 1])
                    self.assertEqual(len(row[8]), 2)
                    self.assertEqual(row[8][0][b"flags"] if mode == 3 else row[8][0][1], [b"RW", b"access", b"delete"])
                    self.assertEqual(row[8][1][b"flags"] if mode == 3 else row[8][1][1], dst_flags)
                    if mode == 3:
                        self.assertEqual(row[8][0][b"begin_search"][b"spec"], {b"index": 1})
                        self.assertEqual(row[8][1][b"begin_search"][b"spec"], {b"index": 2})
                        self.assertEqual(row[8][0][b"find_keys"][b"spec"], {b"lastkey": 0, b"keystep": 1, b"limit": 0})
                        self.assertEqual(row[8][1][b"find_keys"][b"spec"], {b"lastkey": 0, b"keystep": 1, b"limit": 0})
                for name, keys in flags.items():
                    arity = arities.get(name, 2)
                    row = rows[name]
                    self.assertEqual(len(row), 10)
                    self.assertEqual(row[1], arity)
                    if name in multi1:
                        pos, lastkey, keystep = [1, -1, 1], -1, 1
                    elif name in multi2:
                        pos, lastkey, keystep = [1, -1, 2], -1, 2
                    else:
                        pos, lastkey, keystep = [1, 1, 1], 0, 1
                    self.assertEqual(row[3:6], pos)
                    self.assertEqual(len(row[8]), 1)
                    self.assertEqual(row[8][0][b"flags"] if mode == 3 else row[8][0][1], keys)
                    if mode == 3:
                        self.assertEqual(row[8][0][b"begin_search"][b"spec"], {b"index": 1})
                        self.assertEqual(row[8][0][b"find_keys"][b"spec"],
                                         {b"lastkey": lastkey, b"keystep": keystep, b"limit": 0})
                for flush_name in (b"flushdb", b"flushall"):
                    self.assertEqual(rows[flush_name][1], -1)
                    self.assertEqual(rows[flush_name][2], [b"write"])
                    self.assertEqual(rows[flush_name][3:6], [0, 0, 0])
                    self.assertEqual(rows[flush_name][8], [])
                self.assertIsInstance(c.command("COMMAND", "bad"), Error)

    def test_info_storage_and_cluster_sections(self):
        with tempfile.TemporaryDirectory() as d:
            with server("--dir", d, "--init") as (p, _), Client(p) as c:
                for mode in (2, 3):
                    c.command("HELLO", mode)
                    self.assertIn(b"redis_version:" + VERSION, c.command("INFO", "Server"))
                    self.assertNotIn(b"loading:", c.command("info", "server"))
                    self.assertEqual(c.command("info", "bogus"), b"")
                    self.assertIn(b"ratdis_storage:local\r\n", c.command("INFO"))
                    self.assertIn(b"cluster_enabled:0\r\n", c.command("INFO", "CLUSTER"))
                    self.assertIsInstance(c.command("CLUSTER", "info"), Error)
                    self.assertEqual(c.command("SET", "k", "v"), b"OK")
                    self.assertIn(b"ratdis_wal_bytes:%d\r\n" % (Path(d) / "ratdis.wal").stat().st_size,
                                  c.command("INFO", "PERSISTENCE"))
        base = free_range(4)
        with server("--cluster", str(base), "4", port=base) as (_, _proc), Client(base) as c:
            for mode in (2, 3):
                c.command("HELLO", mode)
                self.assertIn(b"cluster_enabled:1\r\n", c.command("INFO"))
                self.assertIn(b"ratdis_storage:volatile\r\n", c.command("INFO"))
                self.assertIn(b"cluster_size:4\r\n", c.command("CLUSTER", "INFO"))
                self.assertEqual(c.command("CLUSTER", "KEYSLOT", "a{foo}b"), 12182)
