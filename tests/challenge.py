"""Negative controls for the contracts, run after a successful proof build."""
from pathlib import Path
import shutil
import subprocess
import tempfile

# Each single-line bug must reach the named proof, not just cause a build error.
BUGS = [
    ("extent", "if end > available {", "if end > available + 1 {"),
    ("extent", "if !valid || at < HEADER", "if at < HEADER"),
    ("persist-io", "std::os::linux::fdatasync(fd) == 0", "true"),
    ("persist-io", "n as usize != batch.len()", "n as usize > batch.len()"),
    ("live", "now < deadline\n}", "now <= deadline\n}"),
    ("owner", "(s / 4096) as u8", "(s / 8192) as u8"),
    ("probe", "e.key.as_slice() == key", "e.key.len() == key.len()"),
    ("probe", "i < WAYS {", "i <= WAYS {"),
    ("deadline", "delta = amount * 1000;", "delta = amount * 100;"),
    ("install", "e.value.extend_from_slice(value);", "e.value.extend_from_slice(key);"),
    ("erase", "entries[i].deadline = 0;", "entries[i].deadline = 1;"),
]


def challenge(run, source, scratch):
    with tempfile.TemporaryDirectory(dir=scratch, prefix="check_") as directory:
        package = Path(directory)
        for name in ["src", "proofs", "specs"]:
            if (source / name).is_dir():
                shutil.copytree(source / name, package / name)
        shutil.copy(source / "BUILD.bazel", package)
        policy = package / "src" / "policy.rt"
        clean = policy.read_text()
        for fn, old, wrong in BUGS:
            if clean.count(old) != 1:
                raise SystemExit(f"stale negative control: {old!r}")
            policy.write_text(clean.replace(old, wrong))
            result = run(package)
            expected = f"error: `policy-{fn}` has goals"
            if result.returncode == 0 or expected not in result.stdout:
                print(result.stdout[-3000:])
                raise SystemExit(f"missing rejection for {fn}: {wrong!r}")
            print(f"rejected {fn}: {wrong!r}", flush=True)


def bazel(package):
    return subprocess.run(["bazel", "build", "--color=no", "--jobs=2",
                           f"//{package.name}:ratdis"],
                          text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


if __name__ == "__main__":
    challenge(bazel, Path.cwd(), Path.cwd())
