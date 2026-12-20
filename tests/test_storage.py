"""Directory-descriptor anchoring, symlink rejection, special-file rejection, and EINTR tests."""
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

from wire import Client, SERVER, port_number, server

AT_FDCWD_VALUES = {(-100) & 0xffffffff, (-100) & 0xffffffffffffffff}

LAUNCHER_C = r"""
#define _GNU_SOURCE
#include <errno.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <stddef.h>
#include <stdint.h>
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
    if (!strcmp(name, "openat")) return __NR_openat;
    if (!strcmp(name, "newfstatat")) return __NR_newfstatat;
    if (!strcmp(name, "unlinkat")) return __NR_unlinkat;
    if (!strcmp(name, "renameat2")) return __NR_renameat2;
    if (!strcmp(name, "stat")) return __NR_stat;
    if (!strcmp(name, "lstat")) return __NR_lstat;
    if (!strcmp(name, "unlink")) return __NR_unlink;
    if (!strcmp(name, "rename")) return __NR_rename;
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
    4: "stat",
    6: "lstat",
    82: "rename",
    87: "unlink",
    257: "openat",
    262: "newfstatat",
    263: "unlinkat",
    316: "renameat2",
}

SECCOMP_IOCTL_NOTIF_RECV = 0xC0502100
SECCOMP_IOCTL_NOTIF_SEND = 0xC0182101
SECCOMP_USER_NOTIF_FLAG_CONTINUE = 1
WATCHED = ["openat", "newfstatat", "unlinkat", "renameat2", "stat", "lstat", "unlink", "rename"]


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
    src = Path(tmpdir) / "storage_launch.c"
    exe = Path(tmpdir) / "storage_launch"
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


def read_cstr(pid, addr, limit=512):
    if addr == 0:
        return b""
    try:
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as f:
            f.seek(addr)
            raw = f.read(limit)
    except OSError:
        return b""
    nul = raw.find(b"\0")
    return raw if nul < 0 else raw[:nul]


def supervise(launcher, syscalls, argv, handler, port=None, timeout=6):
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


def cli(*args, timeout=3):
    return subprocess.run([SERVER, *args], capture_output=True, timeout=timeout)


def init_with_marker(directory, value):
    with server("--dir", directory, "--init") as (port, _), Client(port) as c:
        assert c.command("SET", "marker", value) == b"OK"


class StorageHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ratdis-storage-")
        cls.launcher = compile_launcher(cls.tmpdir)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def require_notify(self):
        if not self.launcher:
            self.skipTest("requires linux cc with seccomp_unotify")

    def test_symlink_leaf_trailing_slash_and_parent_rejected(self):
        with tempfile.TemporaryDirectory() as root_s:
            root = Path(root_s)
            real_parent = root / "real_parent"
            real_parent.mkdir(mode=0o700)
            state = real_parent / "state"
            state.mkdir(mode=0o700)
            self.assertEqual(cli("--dir", state, "--init-only").returncode, 0)

            leaf_link = root / "leaf_link"
            leaf_link.symlink_to(state)
            parent_link = root / "parent_link"
            parent_link.symlink_to(real_parent)

            for bad in (leaf_link, f"{leaf_link}/", parent_link / "state",
                        f"{parent_link}/../real_parent/state"):
                with self.subTest(path=str(bad)):
                    res = cli("--dir", bad, "--check")
                    self.assertGreater(res.returncode, 0, res)
                    self.assertTrue(res.stderr)

            # A real directory with a trailing slash or redundant '.' stays valid.
            self.assertEqual(cli("--dir", f"{state}/", "--check").returncode, 0)
            self.assertEqual(cli("--dir", f"{state}/.", "--check").returncode, 0)

            # Intermediate execute-only parent (0111) resolves via O_PATH.
            if os.geteuid() != 0:
                real_parent.chmod(0o111)
                try:
                    self.assertEqual(cli("--dir", state, "--check").returncode, 0)
                finally:
                    real_parent.chmod(0o700)

    def test_invalid_directory_paths_rejected(self):
        with tempfile.TemporaryDirectory() as root_s:
            root = Path(root_s)
            reg = root / "not_a_dir"
            reg.write_bytes(b"file")
            reg.chmod(0o600)
            long_name = root / ("a" * 260)
            for bad in ("", root / "missing", reg, long_name):
                with self.subTest(path=str(bad)):
                    res = cli("--dir", bad, "--check")
                    self.assertGreater(res.returncode, 0, res)

    def test_fifo_rejected_without_hanging(self):
        with tempfile.TemporaryDirectory() as d_s:
            d = Path(d_s)
            os.mkfifo(d / "ratdis.wal", 0o600)
            for extra in (("--check",), ("--init-only",), ("--recover",), ("--port", str(port_number()))):
                with self.subTest(target="wal", extra=extra):
                    res = cli("--dir", d, *extra, timeout=2)
                    self.assertGreater(res.returncode, 0, res)
            (d / "ratdis.wal").unlink()

            self.assertEqual(cli("--dir", d, "--init-only").returncode, 0)
            os.mkfifo(d / "ratdis.wal.next", 0o600)
            res = cli("--dir", d, "--port", str(port_number()), timeout=2)
            self.assertGreater(res.returncode, 0, res)
            (d / "ratdis.wal.next").unlink()

            os.mkfifo(d / "ratdis.failed", 0o600)
            for extra in (("--check",), ("--recover",), ("--port", str(port_number()))):
                with self.subTest(target="failed", extra=extra):
                    res = cli("--dir", d, *extra, timeout=2)
                    self.assertGreater(res.returncode, 0, res)

    def test_hardlink_rejected(self):
        with tempfile.TemporaryDirectory() as d_s:
            d = Path(d_s)
            self.assertEqual(cli("--dir", d, "--init-only").returncode, 0)
            wal = d / "ratdis.wal"
            wal_alias = d / "wal_alias"
            os.link(wal, wal_alias)
            for extra in (("--check",), ("--recover",), ("--port", str(port_number()))):
                with self.subTest(target="wal", extra=extra):
                    self.assertGreater(cli("--dir", d, *extra).returncode, 0)
            wal_alias.unlink()

            # Hardlinked stale stage must be refused and left untouched.
            tag = wal.read_bytes()[:16]
            stage = d / "ratdis.wal.next"
            stage.write_bytes(tag)
            stage.chmod(0o600)
            stage_alias = d / "stage_alias"
            os.link(stage, stage_alias)
            self.assertGreater(cli("--dir", d, "--port", str(port_number())).returncode, 0)
            self.assertTrue(stage.exists())
            stage_alias.unlink()
            stage.unlink()

            # Hardlinked failure marker must be refused on both --check and --recover.
            failed = d / "ratdis.failed"
            failed.write_bytes(b"")
            failed.chmod(0o600)
            failed_alias = d / "failed_alias"
            os.link(failed, failed_alias)
            self.assertGreater(cli("--dir", d, "--check").returncode, 0)
            self.assertGreater(cli("--dir", d, "--recover").returncode, 0)
            self.assertTrue(failed.exists())

    def test_non_private_modes_rejected(self):
        with tempfile.TemporaryDirectory() as d_s:
            d = Path(d_s)
            self.assertEqual(cli("--dir", d, "--init-only").returncode, 0)
            wal = d / "ratdis.wal"
            tag = wal.read_bytes()[:16]

            for mode in (0o750, 0o705, 0o770, 0o755):
                with self.subTest(dir_mode=oct(mode)):
                    d.chmod(mode)
                    try:
                        self.assertGreater(cli("--dir", d, "--check").returncode, 0)
                    finally:
                        d.chmod(0o700)

            for mode in (0o640, 0o604, 0o660, 0o644, 0o1600):
                with self.subTest(wal_mode=oct(mode)):
                    wal.chmod(mode)
                    try:
                        self.assertGreater(cli("--dir", d, "--check").returncode, 0)
                        self.assertGreater(cli("--dir", d, "--port", str(port_number())).returncode, 0)
                    finally:
                        wal.chmod(0o600)

            for extra_bit in (0o4600, 0o2600):
                wal.chmod(extra_bit)
                actual = wal.stat().st_mode & 0o7777
                try:
                    if actual & 0o7000:
                        with self.subTest(wal_mode=oct(actual)):
                            self.assertGreater(cli("--dir", d, "--check").returncode, 0)
                finally:
                    wal.chmod(0o600)

            stage = d / "ratdis.wal.next"
            stage.write_bytes(tag)
            stage.chmod(0o644)
            self.assertGreater(cli("--dir", d, "--port", str(port_number())).returncode, 0)
            self.assertTrue(stage.exists())
            stage.unlink()

            failed = d / "ratdis.failed"
            failed.write_bytes(b"")
            failed.chmod(0o644)
            self.assertGreater(cli("--dir", d, "--check").returncode, 0)
            self.assertGreater(cli("--dir", d, "--recover").returncode, 0)
            self.assertTrue(failed.exists())

    def test_post_lock_directory_rename_stays_anchored(self):
        self.require_notify()
        # Case 1: --recover clears ratdis.failed, discards stale ratdis.wal.next,
        # and renews ratdis.wal inside the originally locked directory inode.
        with tempfile.TemporaryDirectory() as root_s:
            root = Path(root_s)
            orig = root / "orig"
            decoy = root / "decoy"
            moved = root / "moved"
            orig.mkdir(mode=0o700)
            decoy.mkdir(mode=0o700)
            init_with_marker(orig, "from_orig")
            init_with_marker(decoy, "from_decoy")

            tag = (orig / "ratdis.wal").read_bytes()[:16]
            (orig / "ratdis.wal.next").write_bytes(tag)
            (orig / "ratdis.wal.next").chmod(0o600)
            (orig / "ratdis.failed").write_bytes(b"")
            (orig / "ratdis.failed").chmod(0o600)

            decoy_wal_bytes = (decoy / "ratdis.wal").read_bytes()
            (decoy / "ratdis.wal.next").write_bytes(b"DECOY_STAGE")
            (decoy / "ratdis.wal.next").chmod(0o600)
            (decoy / "ratdis.failed").write_bytes(b"")
            (decoy / "ratdis.failed").chmod(0o600)

            events = []
            swapped = {"done": False}
            lock = threading.Lock()

            def handler(name, req):
                args = req.data.args
                if name in ("openat", "newfstatat", "unlinkat"):
                    path = read_cstr(req.pid, args[1])
                    if b"ratdis." in path:
                        with lock:
                            events.append((name, args[0], path))
                            if not swapped["done"] and path == b"ratdis.wal":
                                os.rename(orig, moved)
                                os.rename(decoy, orig)
                                swapped["done"] = True
                elif name == "renameat2":
                    old_p = read_cstr(req.pid, args[1])
                    new_p = read_cstr(req.pid, args[3])
                    if b"ratdis." in old_p or b"ratdis." in new_p:
                        with lock:
                            events.append((name, args[0], old_p))
                            events.append((name, args[2], new_p))
                elif name in ("stat", "lstat", "unlink", "rename"):
                    path = read_cstr(req.pid, args[0])
                    if b"ratdis." in path:
                        with lock:
                            events.append((name, None, path))
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            proc, sup = supervise(
                self.launcher,
                WATCHED,
                [SERVER, "--dir", str(orig), "--recover"],
                handler,
            )
            try:
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                sup.close()

            self.assertTrue(swapped["done"], "never intercepted ratdis.wal open/stat")
            self.assertFalse((moved / "ratdis.wal.next").exists())
            self.assertFalse((moved / "ratdis.failed").exists())
            self.assertEqual((orig / "ratdis.wal").read_bytes(), decoy_wal_bytes)
            self.assertEqual((orig / "ratdis.wal.next").read_bytes(), b"DECOY_STAGE")
            self.assertTrue((orig / "ratdis.failed").exists())
            self.assertTrue(events)
            for name, dirfd, path in events:
                self.assertIn(name, ("openat", "newfstatat", "unlinkat", "renameat2"), (name, path))
                self.assertNotIn(dirfd, AT_FDCWD_VALUES, (name, dirfd, path))
                self.assertNotIn(b"/", path, (name, path))
                self.assertNotIn(b"\0", path, (name, path))

            with server("--dir", moved) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "marker"), b"from_orig")

        # Case 2: Live server startup + compaction stays anchored after post-lock rename.
        with tempfile.TemporaryDirectory() as root_s:
            root = Path(root_s)
            orig = root / "orig"
            decoy = root / "decoy"
            moved = root / "moved"
            orig.mkdir(mode=0o700)
            decoy.mkdir(mode=0o700)
            init_with_marker(orig, "live_orig")
            init_with_marker(decoy, "live_decoy")

            tag = (orig / "ratdis.wal").read_bytes()[:16]
            (orig / "ratdis.wal.next").write_bytes(tag)
            (orig / "ratdis.wal.next").chmod(0o600)
            decoy_wal_bytes = (decoy / "ratdis.wal").read_bytes()
            (decoy / "ratdis.wal.next").write_bytes(b"DECOY_STAGE")
            (decoy / "ratdis.wal.next").chmod(0o600)

            events = []
            swapped = {"done": False}
            lock = threading.Lock()

            def live_handler(name, req):
                args = req.data.args
                if name in ("openat", "newfstatat", "unlinkat"):
                    path = read_cstr(req.pid, args[1])
                    if b"ratdis." in path:
                        with lock:
                            events.append((name, args[0], path))
                            if not swapped["done"] and path == b"ratdis.wal":
                                os.rename(orig, moved)
                                os.rename(decoy, orig)
                                swapped["done"] = True
                elif name == "renameat2":
                    old_p = read_cstr(req.pid, args[1])
                    new_p = read_cstr(req.pid, args[3])
                    if b"ratdis." in old_p or b"ratdis." in new_p:
                        with lock:
                            events.append((name, args[0], old_p))
                            events.append((name, args[2], new_p))
                elif name in ("stat", "lstat", "unlink", "rename"):
                    path = read_cstr(req.pid, args[0])
                    if b"ratdis." in path:
                        with lock:
                            events.append((name, None, path))
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            port = port_number()
            proc, sup = supervise(
                self.launcher,
                WATCHED,
                [SERVER, "--port", str(port), "--dir", str(orig), "--compact-at-mib", "1"],
                live_handler,
                port=port,
            )
            try:
                with Client(port) as c:
                    self.assertEqual(c.command("GET", "marker"), b"live_orig")
                    old_ino = (moved / "ratdis.wal").stat().st_ino
                    block = b"z" * (4096 - 28 - 1)
                    self.assertEqual(c.pipeline([("SET", "k", block)] * 256), [b"OK"] * 256)
                    self.assertEqual(c.command("PING"), b"PONG")
                    new_ino = (moved / "ratdis.wal").stat().st_ino
                    self.assertNotEqual(old_ino, new_ino)
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                sup.close()

            self.assertTrue(swapped["done"], "never intercepted ratdis.wal open/stat")
            self.assertFalse((moved / "ratdis.wal.next").exists())
            self.assertEqual((orig / "ratdis.wal").read_bytes(), decoy_wal_bytes)
            self.assertEqual((orig / "ratdis.wal.next").read_bytes(), b"DECOY_STAGE")
            self.assertTrue(events)
            for name, dirfd, path in events:
                self.assertIn(name, ("openat", "newfstatat", "unlinkat", "renameat2"), (name, path))
                self.assertNotIn(dirfd, AT_FDCWD_VALUES, (name, dirfd, path))
                self.assertNotIn(b"/", path, (name, path))
                self.assertNotIn(b"\0", path, (name, path))

    def test_dirfd_syscalls_retry_eintr(self):
        self.require_notify()
        with tempfile.TemporaryDirectory() as d_s:
            d = Path(d_s)
            init_with_marker(d, "eintr_ok")
            tag = (d / "ratdis.wal").read_bytes()[:16]
            (d / "ratdis.wal.next").write_bytes(tag)
            (d / "ratdis.wal.next").chmod(0o600)
            (d / "ratdis.failed").write_bytes(b"")
            (d / "ratdis.failed").chmod(0o600)

            injected = {}
            seen = {}
            lock = threading.Lock()

            def handler(name, req):
                if name in ("openat", "newfstatat", "unlinkat"):
                    path = read_cstr(req.pid, req.data.args[1])
                    if b"ratdis." in path:
                        with lock:
                            seen[name] = seen.get(name, 0) + 1
                            if injected.get(name, 0) < 2:
                                injected[name] = injected.get(name, 0) + 1
                                return 0, -errno.EINTR, 0
                return 0, 0, SECCOMP_USER_NOTIF_FLAG_CONTINUE

            proc, sup = supervise(
                self.launcher,
                ["openat", "newfstatat", "unlinkat"],
                [SERVER, "--dir", str(d), "--recover"],
                handler,
            )
            try:
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                sup.close()

            self.assertFalse((d / "ratdis.wal.next").exists())
            self.assertFalse((d / "ratdis.failed").exists())
            for name in ("openat", "newfstatat", "unlinkat"):
                self.assertEqual(injected.get(name), 2, f"did not inject EINTR for {name}: {injected}")
                self.assertGreaterEqual(seen.get(name, 0), 3, f"did not retry {name}: {seen}")
            with server("--dir", d) as (port, _), Client(port) as c:
                self.assertEqual(c.command("GET", "marker"), b"eintr_ok")


if __name__ == "__main__":
    unittest.main()
