#!/usr/bin/env python3
"""Bounded, private Cargo state for trusted Orion builds on a single Linux host."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

ROOT = Path("/var/cache/mega2-compile")
SDK = Path("/opt/mega2-sdk")
SLOTS = 4
BYPASS = 75
DIGEST = re.compile(r"[a-f0-9]{64}")


def digest(*parts):
    h = hashlib.sha256()
    for part in parts:
        h.update(len(part).to_bytes(8, "big"))
        h.update(part)
    return h.hexdigest()


def compatibility(scope, builder):
    if not DIGEST.fullmatch(scope):
        raise ValueError("invalid Orion compile scope")
    return digest(
        b"mega2-native-dev-v1", bytes.fromhex(scope),
        (SDK / "inputs.sha256").read_bytes(), Path(builder).read_bytes(),
        Path(__file__).read_bytes(), Path("/var/lib/dpkg/status").read_bytes(),
        subprocess.check_output([SDK / "bin/rustc", "-vV"]),
        subprocess.check_output([SDK / "bin/cargo", "-V"]),
    )


def private_dir(path):
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


@contextlib.contextmanager
def lock(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        os.close(fd)


def candidates(root, key, slots):
    """Only recycle managed slots. Keep a busy match private to its writer."""
    result = []
    for number in range(slots):
        path = root / f"v1-{number}"
        path.mkdir(mode=0o700, exist_ok=True)
        if not private_dir(path):
            continue
        owner = path / "owner"
        if owner.is_symlink() or (owner.exists() and owner.stat().st_nlink != 1):
            continue
        if owner.is_file():
            identity = owner.read_text()
            if DIGEST.fullmatch(identity):
                result.append((0 if identity == key else 2, path.stat().st_mtime_ns, path))
        elif not any(path.iterdir()):
            result.append((1, 0, path))
    return sorted(result)


@contextlib.contextmanager
def reserve(root, key, slots=SLOTS):
    """Serialize selection only. Keep a separate exclusive lease through Cargo."""
    with contextlib.ExitStack() as leases:
        selected = None
        with lock(root) as allocator:
            if allocator is not None:
                for rank, _, path in candidates(root, key, slots):
                    fd = leases.enter_context(lock(path))
                    if fd is not None:
                        ready = path / "ready"
                        hit = (rank == 0 and not ready.is_symlink() and ready.is_file()
                               and ready.read_text() == key and (path / "data").is_dir())
                        stamp = ready.stat().st_mtime_ns if hit else None
                        ready.unlink(missing_ok=True)
                        (path / "owner").write_text(key)
                        os.fsync(fd)
                        selected = (path, fd, stamp)
                        break
                    if rank == 0:
                        break
        if selected is None:
            yield None
            return
        slot, fd, stamp = selected
        work = slot / "data"
        if stamp is None:
            if work.exists():
                shutil.rmtree(work)
            work.mkdir(mode=0o700)
        elif not private_dir(work):
            raise ValueError("unsafe Cargo cache directory")
        yield work, fd, stamp
        # No marker survives a failed, cancelled or interrupted build.
        with (slot / "ready").open("x") as ready:
            ready.write(key)
            ready.flush()
            os.fsync(ready.fileno())
        os.fsync(fd)


def project(work, files, stamp):
    """Recreate the declared source set, keeping mtimes only for equal bytes."""
    package = work / "package"
    incoming = work / "incoming"
    incoming.mkdir()
    changed = added = 0
    coarse = False
    for arg in files:
        src = Path(arg)
        if src.is_absolute() or ".." in src.parts or not stat.S_ISREG(src.lstat().st_mode):
            raise ValueError("expected regular relative source")
        if src.parent.resolve() != Path.cwd() / src.parent:
            raise ValueError("symlink in source path")
        dst = incoming / src
        dst.parent.mkdir(parents=True, exist_ok=True)
        prev = package / src
        data = src.read_bytes()
        if prev.is_symlink() or prev.parent.resolve() != prev.parent:
            raise ValueError("symlink in cached source path")
        if prev.is_file():
            if prev.read_bytes() == data:
                prev.rename(dst)
                continue
            prev.unlink()
        else:
            added += 1
        changed += 1
        dst.write_bytes(data)
        coarse |= stamp is not None and dst.stat().st_mtime_ns <= stamp
    removed = sum(len(names) for _, _, names in os.walk(package))
    if package.exists():
        shutil.rmtree(package)
    incoming.rename(package)
    if stamp is not None and (added or removed):
        # Module discovery may change even when the old dep-info listed no new file.
        for path in ("src/lib.rs", "src/main.rs"):
            src = package / path
            os.utime(src)
            coarse |= src.stat().st_mtime_ns <= stamp
    if coarse:
        # Do not trust Cargo freshness after a clock rollback or coarse timestamp.
        shutil.rmtree(work / "target")
    return changed, removed, coarse


def cargo_jobs(cgroup=Path("/sys/fs/cgroup")):
    """Scale up only with a bounded cgroup v2 budget. Never use host CPU count."""
    cpus = 2
    try:
        cpus = max(1, len(os.sched_getaffinity(0)))
        quota, period = (cgroup / "cpu.max").read_text().split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
        limits = [(cgroup / name).read_text().strip() for name in ("memory.max", "memory.high")]
        finite = [int(limit) for limit in limits if limit != "max"]
        if finite:
            # Leave 4 GiB for linking and the agent, then budget 2 GiB per job.
            memory_jobs = (min(finite) - 4 * 2**30) // (2 * 2**30)
            return min(cpus, 8, max(1, memory_jobs))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return min(cpus, 2)


def build(work, fd, stamp, sources, out):
    if stamp is None:
        shutil.copytree(SDK / "cargo", work / "cargo", symlinks=True)
        (work / "home").mkdir()
    changed, removed, reset = project(work, sources, stamp)
    jobs = cargo_jobs()
    env = dict(
        HOME=str(work / "home"), CARGO_HOME=str(work / "cargo"),
        CARGO_TARGET_DIR=str(work / "target"), PATH=f"{SDK}/bin:/usr/bin:/bin",
        CARGO_BUILD_JOBS=str(jobs), CARGO_NET_OFFLINE="true", CARGO_PROFILE_DEV_DEBUG="0",
        CARGO_PROFILE_DEV_INCREMENTAL="true",
    )
    cmd = ["cargo", "build", "--frozen", "--package", "mega2", "--bin", "mega2",
           "--quiet", "--message-format=json-render-diagnostics"]
    fresh = rebuilt = 0
    binary = work / "target/debug/mega2"
    executable = False
    with subprocess.Popen(cmd, cwd=work / "package", env=env, stdout=subprocess.PIPE,
                          pass_fds=(fd,), text=True) as cargo:
        for line in cargo.stdout:
            event = json.loads(line)
            if event.get("reason") == "compiler-artifact":
                fresh += int(event["fresh"])
                rebuilt += int(not event["fresh"])
                executable |= event.get("executable") == str(binary)
        if cargo.wait() or not executable or not os.access(binary, os.X_OK):
            raise RuntimeError("Cargo failed to emit the expected Mega2 executable")
    shutil.copy(binary, out)
    state = "reset" if reset else "warm" if stamp is not None else "cold"
    graphs = len(list((work / "target/debug/incremental").glob("*/s-*/dep-graph.bin")))
    print(f"mega2_cargo_cache={state} changed={changed} removed={removed} "
          f"fresh={fresh} rebuilt={rebuilt} dep_graphs={graphs} slot={work.parent.name} "
          f"jobs={jobs}", file=sys.stderr)


def main(scope, builder, out, *sources):
    os.umask(0o077)
    if not ROOT.exists() or ROOT.resolve() != ROOT or not private_dir(ROOT):
        print("mega2_compile_reason=private_mount_unavailable", file=sys.stderr)
        return BYPASS
    key = compatibility(scope, builder)
    with reserve(ROOT, key) as session:
        if session is None:
            print("mega2_compile_reason=no_free_slot", file=sys.stderr)
            return BYPASS
        build(*session, sources, out)
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
