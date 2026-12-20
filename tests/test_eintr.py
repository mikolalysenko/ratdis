"""Transient EINTR (-4), short-transfer loops and fail-closed I/O errors on raw syscalls."""
import ctypes
import errno
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from votes import APPEND, HEAD, INSPECT, INSTALL, OK, PREPARE, Voter, bootstrap, wal
from wire import Client, SERVER, frame, port_number, running, server

# Tiny unprivileged seccomp_unotify launcher: installs a BPF filter covering
# only the requested syscall numbers, hands the notify fd over SCM_RIGHTS to
# the Python test harness, then execs ratdis-dev.
LAUNCHER_C = r"""
#define _GNU_SOURCE
#include <errno.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <unistd.h>

static int send_fd(int sock, int fd) {
    char buf = 'F';
    struct iovec iov = { .iov_base = &buf, .iov_len = 1 };
    char cbuf[CMSG_SPACE(sizeof(int))];
    memset(cbuf, 0, sizeof(cbuf));
    struct msghdr msg = {
        .msg_iov = &iov, .msg_iovlen = 1,
        .msg_control = cbuf, .msg_controllen = sizeof(cbuf),
    };
    struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg);
    cmsg->cmsg_level = SOL_SOCKET;
    cmsg->cmsg_type = SCM_RIGHTS;
    cmsg->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(cmsg), &fd, sizeof(int));
    return sendmsg(sock, &msg, 0) == 1 ? 0 : -1;
}

static long nr_from_name(const char *name) {
    if (!strcmp(name, "write")) return __NR_write;
    if (!strcmp(name, "pread64")) return __NR_pread64;
    if (!strcmp(name, "fsync")) return __NR_fsync;
    if (!strcmp(name, "fdatasync")) return __NR_fdatasync;
    if (!strcmp(name, "fsetxattr")) return __NR_fsetxattr;
    if (!strcmp(name, "fgetxattr")) return __NR_fgetxattr;
    if (!strcmp(name, "renameat2")) return __NR_renameat2;
    if (!strcmp(name, "sendto")) return __NR_sendto;
    if (!strcmp(name, "recvfrom")) return __NR_recvfrom;
    return -1;
}

int main(int argc, char **argv) {
    if (argc < 4) return 2;
    int sock = atoi(argv[1]);
    const char *spec = argv[2];
    struct sock_filter insns[64];
    int n = 0;
    insns[n++] = (struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS,
                                              offsetof(struct seccomp_data, arch));
    insns[n++] = (struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K,
                                              AUDIT_ARCH_X86_64, 1, 0);
    insns[n++] = (struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW);
    insns[n++] = (struct sock_filter)BPF_STMT(BPF_LD | BPF_W | BPF_ABS,
                                              offsetof(struct seccomp_data, nr));
    char *copy = strdup(spec);
    for (char *tok = strtok(copy, ","); tok; tok = strtok(NULL, ",")) {
        long nr = nr_from_name(tok);
        if (nr < 0 || n + 2 >= 62) return 3;
        insns[n++] = (struct sock_filter)BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)nr, 0, 1);
        insns[n++] = (struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_USER_NOTIF);
    }
    free(copy);
    insns[n++] = (struct sock_filter)BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW);
    struct sock_fprog prog = { .len = (unsigned short)n, .filter = insns };
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) return 4;
    long nfd = syscall(__NR_seccomp, SECCOMP_SET_MODE_FILTER,
                       SECCOMP_FILTER_FLAG_NEW_LISTENER, &prog);
    if (nfd < 0) return 5;
    if (send_fd(sock, (int)nfd) != 0) return 6;
    close((int)nfd);
    close(sock);
    execv(argv[3], argv + 3);
    return 7;
}
"""

SYS_NAMES = {
    1: "write",
    17: "pread64",
    44: "sendto",
    45: "recvfrom",
    74: "fsync",
    75: "fdatasync",
    190: "fsetxattr",
    193: "fgetxattr",
    316: "renameat2",
}

SECCOMP_IOCTL_NOTIF_RECV = 0xC0502100
SECCOMP_IOCTL_NOTIF_SEND = 0xC0182101
SECCOMP_USER_NOTIF_FLAG_CONTINUE = 1


class SeccompData(ctypes.Structure):
    _fields_ = [
        ("nr", ctypes.c_int),
        ("arch", ctypes.c_uint32),
        ("instruction_pointer", ctypes.c_uint64),
        ("args", ctypes.c_uint64 * 6),
    ]


class SeccompNotif(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint64),
        ("pid", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("data", SeccompData),
    ]


class SeccompNotifResp(ctypes.Structure):
    _fields_ = [
        ("id", ctypes.c_uint64),
        ("val", ctypes.c_int64),
        ("error", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
    ]


def compile_launcher(tmpdir):
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc or sys.platform != "linux":
        return None
    src = Path(tmpdir) / "launch.c"
    exe = Path(tmpdir) / "launch"
    src.write_text(LAUNCHER_C)
    res = subprocess.run([cc, "-O2", str(src), "-o", str(exe)], capture_output=True)
    if res.returncode != 0:
        return None
    return str(exe)


def recv_fd(sock):
    data, anc, _, _ = sock.recvmsg(1, socket.CMSG_SPACE(4))
    if not data or not anc:
        raise RuntimeError("did not receive seccomp notify fd")
    for level, typ, raw in anc:
        if level == socket.SOL_SOCKET and typ == socket.SCM_RIGHTS:
            return struct.unpack("i", raw[:4])[0]
    raise RuntimeError("missing SCM_RIGHTS")


def pidfd_getfd(pid, target_fd):
    libc = ctypes.CDLL(None, use_errno=True)
    pidfd = libc.syscall(434, pid, 0)  # __NR_pidfd_open
    if pidfd < 0:
        raise OSError(ctypes.get_errno(), "pidfd_open")
    try:
        dup = libc.syscall(438, pidfd, target_fd, 0)  # __NR_pidfd_getfd
        if dup < 0:
            raise OSError(ctypes.get_errno(), "pidfd_getfd")
        return dup
    finally:
        os.close(pidfd)


def mem_read(pid, addr, size):
    with open(f"/proc/{pid}/mem", "rb", buffering=0) as f:
        f.seek(addr)
        return f.read(size)


def mem_write(pid, addr, data):
    with open(f"/proc/{pid}/mem", "r+b", buffering=0) as f:
        f.seek(addr)
        f.write(data)


def run_supervised(launcher, syscalls, argv, handler, port=None, timeout=6):
    parent, child = socket.socketpair()
    proc = subprocess.Popen(
        [launcher, str(child.fileno()), ",".join(syscalls), *argv],
        pass_fds=(child.fileno(),),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    child.close()
    nfd = recv_fd(parent)
    parent.close()
    stop = threading.Event()
    libc = ctypes.CDLL(None, use_errno=True)
    errors = []

    def loop():
        while not stop.is_set():
            r, _, _ = select.select([nfd], [], [], 0.05)
            if not r:
                continue
            req = SeccompNotif()
            if libc.ioctl(nfd, SECCOMP_IOCTL_NOTIF_RECV, ctypes.byref(req)) != 0:
                err = ctypes.get_errno()
                if err in (errno.EINTR, errno.ENOENT):
                    continue
                if err in (errno.EBADF, errno.EINVAL):
                    break
                errors.append(OSError(err, "NOTIF_RECV"))
                break
            resp = SeccompNotifResp()
            resp.id = req.id
            try:
                name = SYS_NAMES.get(req.data.nr, str(req.data.nr))
                val, err_code, flags = handler(name, req)
                resp.val = val
                resp.error = err_code
                resp.flags = flags
            except Exception as exc:
                errors.append(exc)
                resp.flags = SECCOMP_USER_NOTIF_FLAG_CONTINUE
            libc.ioctl(nfd, SECCOMP_IOCTL_NOTIF_SEND, ctypes.byref(resp))

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    if port is not None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), 0.1):
                    break
            except OSError:
                time.sleep(0.02)

    class Handle:
        def close(self):
            stop.set()
            t.join(timeout=2)
            os.close(nfd)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            if errors:
                raise errors[0]

    return proc, Handle()


class EintrRetry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ratdis-eintr-")
        cls.launcher = compile_launcher(cls.tmpdir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def require_notify(self):
        if not self.launcher:
            self.skipTest("requires linux cc with seccomp_unotify")

    def require_libseccomp(self):
        try:
            ctypes.CDLL("libseccomp.so.2")
        except OSError:
            self.skipTest("requires libseccomp.so.2")

    def test_storage_syscalls_retry_eintr_and_persist(self):
        self.require_notify()
        with tempfile.TemporaryDirectory() as d:
            injected = {}
            seen = {}

            def inject_two(name, req):
                if name == "write" and req.data.args[0] < 3:
                    return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE
                seen[name] = seen.get(name, 0) + 1
                # Inject 2 consecutive EINTRs on the first call to each syscall
                # (including write, fdatasync, fsetxattr, fsync, renameat2, fgetxattr, pread64).
                if name in ("write", "fdatasync", "fsetxattr", "fsync", "renameat2", "fgetxattr", "pread64"):
                    if injected.get(name, 0) < 2:
                        injected[name] = injected.get(name, 0) + 1
                        return 0, -errno.EINTR, 0
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            port = port_number()
            proc, sup = run_supervised(
                self.launcher,
                ["write", "fdatasync", "fsetxattr", "fsync", "renameat2", "fgetxattr", "pread64"],
                [SERVER, "--port", str(port), "--dir", d, "--init"],
                inject_two,
                port=port,
            )
            try:
                with Client(port) as c:
                    self.assertEqual(c.command("SET", "eintr_k", "eintr_v"), b"OK")
                    self.assertEqual(c.command("GET", "eintr_k"), b"eintr_v")
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                sup.close()

            for name in ("write", "fdatasync", "fsetxattr", "fsync", "renameat2"):
                self.assertEqual(injected.get(name), 2, f"did not inject EINTR for {name}")
                self.assertGreaterEqual(seen.get(name, 0), 3, f"did not retry {name}")

            # Restart under EINTR on fgetxattr + pread64 as well.
            injected2 = {}
            seen2 = {}

            def inject_read(name, req):
                if name == "write" and req.data.args[0] < 3:
                    return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE
                seen2[name] = seen2.get(name, 0) + 1
                if injected2.get(name, 0) < 2:
                    injected2[name] = injected2.get(name, 0) + 1
                    return 0, -errno.EINTR, 0
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            port2 = port_number()
            proc2, sup2 = run_supervised(
                self.launcher,
                ["fgetxattr", "pread64", "write", "fsetxattr", "fsync", "renameat2"],
                [SERVER, "--port", str(port2), "--dir", d],
                inject_read,
                port=port2,
            )
            try:
                with Client(port2) as c:
                    self.assertEqual(c.command("GET", "eintr_k"), b"eintr_v")
                proc2.send_signal(signal.SIGTERM)
                self.assertEqual(proc2.wait(timeout=5), 0)
            finally:
                sup2.close()

            for name in ("fgetxattr", "pread64"):
                self.assertEqual(injected2.get(name), 2)
                self.assertGreaterEqual(seen2.get(name, 0), 3)

    def test_short_write_advances_and_persists(self):
        self.require_notify()
        with tempfile.TemporaryDirectory() as d:
            state = {"split_done": False, "second_len": None, "orig_len": None}

            def split_first_wal_write(name, req):
                if name == "write":
                    fd, ptr, length = req.data.args[0], req.data.args[1], req.data.args[2]
                    if fd >= 3 and length >= 20 and not state["split_done"]:
                        part = length // 2
                        raw = mem_read(req.pid, ptr, part)
                        dup = pidfd_getfd(req.pid, fd)
                        try:
                            wrote = os.write(dup, raw)
                        finally:
                            os.close(dup)
                        state["split_done"] = True
                        state["orig_len"] = length
                        return wrote, 0, 0
                    if fd >= 3 and state["split_done"] and state["second_len"] is None:
                        state["second_len"] = length
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            port = port_number()
            proc, sup = run_supervised(
                self.launcher,
                ["write"],
                [SERVER, "--port", str(port), "--dir", d, "--init"],
                split_first_wal_write,
                port=port,
            )
            try:
                with Client(port) as c:
                    self.assertEqual(c.command("SET", "split_w", "hello_world_123456"), b"OK")
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                sup.close()

            self.assertTrue(state["split_done"])
            self.assertEqual(state["second_len"], state["orig_len"] - state["orig_len"] // 2)
            with server("--dir", d) as (port2, _), Client(port2) as c:
                self.assertEqual(c.command("GET", "split_w"), b"hello_world_123456")

    def test_short_pread_advances_offset_and_recovers(self):
        self.require_notify()
        with tempfile.TemporaryDirectory() as d:
            with server("--dir", d, "--init") as (port, _), Client(port) as c:
                self.assertEqual(c.command("SET", "short_r", "value_bytes_987654"), b"OK")

            state = {"split_done": False, "first_off": None, "second_off": None, "second_len": None, "part": None}

            def split_first_pread(name, req):
                if name == "pread64":
                    fd, ptr, length, off = req.data.args[0], req.data.args[1], req.data.args[2], req.data.args[3]
                    if length >= 16 and not state["split_done"]:
                        part = length // 2
                        dup = pidfd_getfd(req.pid, fd)
                        try:
                            data = os.pread(dup, part, off)
                        finally:
                            os.close(dup)
                        mem_write(req.pid, ptr, data)
                        state["split_done"] = True
                        state["first_off"] = off
                        state["part"] = len(data)
                        state["orig_len"] = length
                        return len(data), 0, 0
                    if state["split_done"] and state["second_off"] is None:
                        state["second_off"] = off
                        state["second_len"] = length
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            port2 = port_number()
            proc, sup = run_supervised(
                self.launcher,
                ["pread64"],
                [SERVER, "--port", str(port2), "--dir", d],
                split_first_pread,
                port=port2,
            )
            try:
                with Client(port2) as c:
                    self.assertEqual(c.command("GET", "short_r"), b"value_bytes_987654")
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                sup.close()

            self.assertTrue(state["split_done"])
            self.assertEqual(state["second_off"], state["first_off"] + state["part"])
            self.assertEqual(state["second_len"], state["orig_len"] - state["part"])

    def test_persistent_eintr_fails_closed_bounded(self):
        self.require_notify()
        # Permanent EINTR must fail closed after exactly 1 + MAX_EINTR (65) attempts.
        for call in ("write", "fsetxattr", "fsync", "renameat2"):
            with self.subTest(call=call, mode="EINTR"), tempfile.TemporaryDirectory() as d:
                count = {call: 0}

                def always_eintr(name, req):
                    if name == call and (name != "write" or req.data.args[0] >= 3):
                        count[call] += 1
                        return 0, -errno.EINTR, 0
                    return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

                proc, sup = run_supervised(
                    self.launcher,
                    [call],
                    [SERVER, "--dir", d, "--init-only"],
                    always_eintr,
                )
                try:
                    rc = proc.wait(timeout=5)
                finally:
                    sup.close()
                self.assertGreater(rc, 0)
                self.assertEqual(count[call], 65)
                self.assertFalse((Path(d) / "ratdis.wal").exists())

        # Permanent EIO on fsync / fdatasync must fail closed on the very first call (no retry).
        with tempfile.TemporaryDirectory() as d:
            count = {"fsync": 0}

            def eio_fsync(name, req):
                if name == "fsync":
                    count["fsync"] += 1
                    return 0, -errno.EIO, 0
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            proc, sup = run_supervised(
                self.launcher,
                ["fsync"],
                [SERVER, "--dir", d, "--init-only"],
                eio_fsync,
            )
            try:
                rc = proc.wait(timeout=5)
            finally:
                sup.close()
            self.assertGreater(rc, 0)
            self.assertEqual(count["fsync"], 1)
            self.assertFalse((Path(d) / "ratdis.wal").exists())

        with tempfile.TemporaryDirectory() as d:
            count = {"fdatasync": 0}

            def eio_fdatasync(name, req):
                if name == "fdatasync":
                    count["fdatasync"] += 1
                    return 0, -errno.EIO, 0
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            port = port_number()
            proc, sup = run_supervised(
                self.launcher,
                ["fdatasync"],
                [SERVER, "--port", str(port), "--dir", d, "--init"],
                eio_fdatasync,
                port=port,
            )
            try:
                try:
                    with Client(port) as c:
                        c.command("SET", "eio_k", "v")
                except (EOFError, OSError):
                    pass
                rc = proc.wait(timeout=5)
            finally:
                sup.close()
            self.assertGreater(rc, 0)
            self.assertEqual(count["fdatasync"], 1)

        with tempfile.TemporaryDirectory() as d:
            count = {"fdatasync": 0}

            def eintr_fdatasync(name, req):
                if name == "fdatasync":
                    count["fdatasync"] += 1
                    return 0, -errno.EINTR, 0
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            port = port_number()
            proc, sup = run_supervised(
                self.launcher,
                ["fdatasync"],
                [SERVER, "--port", str(port), "--dir", d, "--init"],
                eintr_fdatasync,
                port=port,
            )
            try:
                try:
                    with Client(port) as c:
                        c.command("SET", "eintr_k", "v")
                except (EOFError, OSError):
                    pass
                rc = proc.wait(timeout=5)
            finally:
                sup.close()
            self.assertGreater(rc, 0)
            self.assertEqual(count["fdatasync"], 65)

    def test_enospc_on_write_does_not_retry(self):
        self.require_notify()
        with tempfile.TemporaryDirectory() as d:
            count = {"write": 0}

            def fail_enospc(name, req):
                if name == "write" and req.data.args[0] >= 3:
                    count["write"] += 1
                    return 0, -errno.ENOSPC, 0
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            proc, sup = run_supervised(
                self.launcher,
                ["write"],
                [SERVER, "--dir", d, "--init-only"],
                fail_enospc,
            )
            try:
                rc = proc.wait(timeout=5)
            finally:
                sup.close()
            self.assertGreater(rc, 0)
            self.assertEqual(count["write"], 1)

    def test_voter_link_retries_eintr_on_pull_and_push(self):
        self.require_notify()
        paths = [Path(self.enterContext(tempfile.TemporaryDirectory())) for _ in range(3)]
        v = Voter(paths[0], port_number(), group=bootstrap(paths))
        injected = {"recvfrom": 0, "sendto": 0}

        def inject_net(name, req):
            if name in ("recvfrom", "sendto") and injected[name] < 2:
                injected[name] += 1
                return 0, -errno.EINTR, 0
            return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

        proc, sup = run_supervised(
            self.launcher,
            ["recvfrom", "sendto"],
            [SERVER, "--voter", str(v.group), str(v.member), str(v.owner), str(v.count),
             "--dir", str(paths[0]), "--port", str(v.port)],
            inject_net,
            port=v.port,
        )
        try:
            self.assertEqual(v.ask(INSPECT)[0], OK)
            self.assertEqual(v.ask(PREPARE, 1)[0], OK)
            self.assertEqual(v.ask(INSTALL, 1, (1, 0, 16), wal())[:3], (OK, 1, (1, 0, 16)))
            self.assertEqual(v.ask(APPEND, 1, (1, 0, 16), b"")[:3], (OK, 1, (1, 0, 16)))
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=5), 0)
        finally:
            sup.close()

        self.assertEqual(injected["recvfrom"], 2)
        self.assertEqual(injected["sendto"], 2)
