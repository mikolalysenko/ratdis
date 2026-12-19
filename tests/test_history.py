"""Look for a legal sequential history of a contended string register."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import cache
import random
import tempfile
from threading import Barrier
from time import monotonic_ns
import unittest

from wire import Client, server


def linearizable(history, final):
    """Backtrack over overlapping calls, starting with a missing key."""
    @cache
    def search(todo, value):
        if not todo:
            return value == final
        earliest = min(history[i][1] for i in todo)
        for i in todo:
            start, _, command, answer = history[i]
            if start > earliest:
                continue  # an unplaced call finished before this one began
            if command[0] == "SET":
                options = command[3:]
                applies = not (("NX" in options and value is not None) or
                               ("XX" in options and value is None))
                result = value if "GET" in options else (b"OK" if applies else None)
                after = command[2] if applies else value
            elif command[0] == "GETDEL":
                result, after = value, None
            elif command[0] == "DEL":
                result, after = int(value is not None), None
            else:
                result, after = value, value
            if result == answer and search(todo - {i}, after):
                return True
        return False

    return search(frozenset(range(len(history))), None)


def exercise(client, barrier, commands):
    history = []
    for command in commands:
        barrier.wait(timeout=10)
        start = monotonic_ns()
        answer = client.command(*command)
        stop = monotonic_ns()
        history.append((start, stop, command, answer))
    return history


class History(unittest.TestCase):
    def test_oracle(self):
        put = (1, 4, ("SET", "k", b"v"), b"OK")
        self.assertTrue(linearizable([put, (2, 6, ("GET", "k"), None)], b"v"))
        self.assertFalse(linearizable([put, (5, 6, ("GET", "k"), None)], b"v"))
        self.assertFalse(linearizable([put, (6, 7, ("DEL", "k"), 1),
                                      (6, 8, ("DEL", "k"), 1)], None))

        wins = [(1, 4, ("SET", "k", b"a", "NX"), b"OK"),
                (2, 5, ("SET", "k", b"b", "NX"), b"OK")]
        self.assertFalse(linearizable(wins, b"b"))
        self.assertTrue(linearizable([wins[0], (5, 6, ("SET", "k", b"b", "NX", "GET"), b"a")], b"a"))
        self.assertFalse(linearizable([wins[0], (5, 6, ("SET", "k", b"b", "XX", "GET"), b"b")], b"b"))

    def test_contended_key(self):
        with tempfile.TemporaryDirectory() as directory:
            for args in [(), ("--dir", directory, "--init")]:
                with self.subTest(durable=bool(args)), ExitStack() as stack:
                    port, _ = stack.enter_context(server(*args))
                    clients = [stack.enter_context(Client(port)) for _ in range(3)]
                    pool = stack.enter_context(ThreadPoolExecutor(max_workers=3))
                    rng = random.Random(37)
                    for sample in range(80):
                        clients[0].command("DEL", "k")
                        barrier = Barrier(3)
                        work = []
                        for c in clients:
                            commands = []
                            for _ in range(3):
                                v = rng.randbytes(4)
                                choices = [("GET", "k"), ("DEL", "k"), ("SET", "k", v)]
                                if sample >= 40:
                                    choices.extend([("GETDEL", "k"), ("SET", "k", v, "NX"),
                                                    ("SET", "k", v, "XX"), ("SET", "k", v, "GET"),
                                                    ("SET", "k", v, "NX", "GET"),
                                                    ("SET", "k", v, "XX", "GET")])
                                commands.append(rng.choice(choices))
                            work.append(pool.submit(exercise, c, barrier, commands))
                        history = [op for task in work for op in task.result()]
                        final = clients[0].command("GET", "k")
                        self.assertTrue(linearizable(history, final), (history, final))
