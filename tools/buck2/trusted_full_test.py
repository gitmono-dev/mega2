#!/usr/bin/env python3
"""Single-use, Linux-only bridge from a trusted Buck2 pool to a pinned local gate.

The client accepts no commands, tokens or host paths. Only the operator selects
the commit. Even a forged request can only run that pre-approved snapshot.
"""
import argparse
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import resource
import secrets
import select
import signal
import socket
import subprocess as sp
import sys
import tempfile
import time


def digest(root):
    # ScorpioFS exposes the bytes, not Git's executable bit. Execution always
    # uses the modes from the approved Git tree. Reject links and special files.
    result = hashlib.sha256()
    for base, dirs, files in os.walk(root, onerror=raise_os_error):
        if Path(base) == root:
            ignored = {".git", ".libra", "buck-out", ".buckd"}
            dirs[:] = [d for d in dirs if d not in ignored]
            files = [f for f in files if f not in ignored]
        dirs.sort()
        for name in dirs + sorted(files):
            path = Path(base) / name
            if path.is_symlink():
                raise ValueError("symlink in source tree")
            if path.is_dir():
                continue
            if not path.is_file():
                raise ValueError("special file in source tree")
            result.update(os.fsencode(path.relative_to(root)) + b"\0")
            with path.open("rb") as f:
                result.update(hashlib.file_digest(f, "sha256").digest())
    return result.hexdigest()


def raise_os_error(error):
    raise error


def request():
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(90)
        key = digest(Path.cwd())
        peer.connect("/run/mega2-gate/once.sock")
        peer.sendall(key.encode("ascii") + b"\n")
        with peer.makefile("rb") as messages:
            for line in messages:
                if line == b"PASS\n":
                    print("PASS trusted-full-test", flush=True)
                    return 0
                print(line.decode().rstrip(), flush=True)
    return 1


def supervised(peer, src, out, env, limit):
    # Own and reap nextest children even when they start new process groups.
    if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise RuntimeError("cannot supervise descendants")
    deadline = time.monotonic() + limit
    with (out / "gate.log").open("wb") as log:
        p = sp.Popen(["bash", "tools/buck2/repository_gates.sh"], cwd=src, env=env,
                     stdout=log, stderr=sp.STDOUT, start_new_session=True)
        last = None
        stage = out / "stages.log"
        try:
            while p.poll() is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError("gate deadline")
                if select.select([peer], [], [], 1)[0]:
                    raise ConnectionAbortedError("Buck2 stopped")
                current = stage.read_text().splitlines() if stage.exists() else []
                heartbeat = (current[-1:] or ["starting"])[0], int(time.monotonic() // 20)
                if last != heartbeat:
                    peer.sendall(f"trusted-full-test {heartbeat[0]}\n".encode())
                    last = heartbeat
            return p.returncode
        finally:
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)
                    p.wait(timeout=4)
                except (ProcessLookupError, sp.TimeoutExpired):
                    pass
            # A test binary can outlive its group. As the subreaper this
            # dedicated process has no other children until teardown starts.
            children = Path(f"/proc/self/task/{os.getpid()}/children")
            for _ in range(200):
                p.poll()
                try:
                    while os.waitpid(-1, os.WNOHANG)[0]:
                        pass
                except ChildProcessError:
                    break
                for pid in children.read_text().split():
                    try:
                        os.kill(int(pid), signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                time.sleep(0.05)
            else:
                raise RuntimeError("unable to reap test processes")


def resources(project):
    # The exact Compose label, never container-name substring matching.
    for kind in ("container", "network", "volume"):
        yield from sp.check_output(["docker", kind, "ls", *(["-a"] if kind == "container" else []),
                                    "-q", "--filter", f"label=com.docker.compose.project={project}"],
                                   text=True).split()


def run(peer, src, out, temp, opts, revision):
    project = "mega2-full-" + secrets.token_hex(12)
    if list(resources(project)):
        raise RuntimeError("project collision")
    env = {k: v for k, v in os.environ.items() if k in {
        "PATH", "HOME", "USER", "LANG", "RUSTUP_HOME", "CARGO_HOME", "CARGO_BUILD_JOBS",
        "CARGO_NET_OFFLINE", "DOCKER_HOST", "XDG_RUNTIME_DIR"}}
    env.update(TMPDIR=str(temp), MEGA2_IT_PROJECT=project, MEGA2_IT_NETWORK=project + "-net",
               MEGA2_IT_GIT_WORKDIR=str(temp / "git"), RUSTUP_TOOLCHAIN="stable",
               MEGA2_FULL_RESULTS=str(out), CARGO_TARGET_DIR=str(opts.target.resolve()),
               MEGA2_TEST_PASSWORD=secrets.token_hex(24),
               MEGA2_IT_RUSTFS_ACCESS_KEY=secrets.token_hex(10),
               MEGA2_IT_RUSTFS_SECRET_KEY=secrets.token_hex(24))
    overlay = temp / "isolated.json"
    overlay.write_text(json.dumps({"services": {
        "postgres": {"environment": {"POSTGRES_PASSWORD": "${MEGA2_TEST_PASSWORD:?}"}},
        "git-cli": {"image": opts.git_image, "pull_policy": "never"}}}))
    cmd = ["docker", "compose", "-p", project, "-f", "docker/docker-compose.test.yml",
           "-f", str(overlay), "--profile", "git"]
    began = time.monotonic()
    status = 1
    try:
        status = supervised(peer, src, out, env, opts.timeout)
    finally:
        stats = resource.getrusage(resource.RUSAGE_CHILDREN)
        if not project.startswith("mega2-full-") or env["MEGA2_IT_PROJECT"] != project:
            raise RuntimeError("unexpected test project")
        with (out / "cleanup.log").open("wb") as log:
            cleanup = sp.run(cmd + ["down", "--volumes", "--timeout", "12"], cwd=src, env=env,
                             stdout=log, stderr=sp.STDOUT, timeout=90)
        remaining = list(resources(project))
        metrics = dict(project=project, revision=revision, seconds=round(time.monotonic()-began, 2),
                       max_child_rss_kib=stats.ru_maxrss, in_blocks=stats.ru_inblock,
                       out_blocks=stats.ru_oublock, exit=status, cleanup=cleanup.returncode,
                       remaining=remaining)
        (out / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
        print(json.dumps(metrics), flush=True)
        if remaining or cleanup.returncode:
            raise RuntimeError("verify isolated project cleanup")
    if status == 0:
        peer.sendall(b"PASS\n")
    return status


def extract_snapshot(revision, src, repo=None):
    # git archive uses the commit time for every file. Cargo may then
    # reuse a workspace binary embedding the previous, deleted checkout's
    # CARGO_MANIFEST_DIR. Refresh only source mtimes, retaining dependencies.
    with sp.Popen(["git", "archive", revision], cwd=repo, stdout=sp.PIPE) as archive:
        sp.run(["tar", "-xmf", "-", "-C", str(src)], stdin=archive.stdout, check=True)
        if archive.wait():
            raise RuntimeError("git archive failed")


def prepare_snapshot(src):
    # Validate the entire private archive before preparing any bind mount.
    expected = digest(src)
    # Extraction inherits umask 077. The PostgreSQL entrypoint reads the
    # read-only init script as a different uid. Keep the enclosing temporary
    # directory private and never relax the umask for results or credentials.
    init = src / "docker/traces_pg_trgm_init.sql"
    if not init.is_file():
        raise ValueError("missing PostgreSQL initialization SQL")
    init.chmod(0o644, follow_symlinks=False)
    return expected


def check_probe_tools():
    # The legacy fence probe runs on the host, outside the database container.
    # Check the client binaries before accepting a multi-hour test job.
    for tool in ("psql", "curl"):
        try:
            sp.run([tool, "--version"], stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                   check=True, timeout=10)
        except (OSError, sp.SubprocessError) as exc:
            raise RuntimeError(f"legacy fence probe requires a working {tool} on PATH") from exc


def serve(opts):
    os.umask(0o077)
    check_probe_tools()
    revision = sp.check_output(["git", "rev-parse", "--verify", "--end-of-options",
                                opts.commit + "^{commit}"], text=True).strip()
    opts.target.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A private target directory may be reused sequentially by trusted runs.
    # The fastcdc copy and JUnit files must not race another invocation.
    lease = (opts.target / ".gate.lock").open("a")
    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    out = opts.results.resolve()
    out.mkdir(parents=True, exist_ok=False)
    bridge = opts.bridge.resolve()
    bridge.mkdir(mode=0o700, parents=True, exist_ok=True)
    if bridge.stat().st_uid != os.getuid() or bridge.stat().st_mode & 0o077:
        raise ValueError("bridge directory must be private and owned by the runner")
    sock = bridge / "once.sock"
    with tempfile.TemporaryDirectory(prefix="m2-") as root:
        temp = Path(root)
        src = temp / "snapshot"
        src.mkdir()
        # Never run a shell, script or Compose file supplied over the socket.
        extract_snapshot(revision, src)
        expected = prepare_snapshot(src)
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(sock))
            try:
                server.listen(1)
                server.settimeout(1800)
                print(f"Ready for {revision} tree {expected}", flush=True)
                peer, _ = server.accept()
                with peer:
                    peer.settimeout(15)
                    with peer.makefile("rb") as reader:
                        key = reader.readline(66)
                    if key != (expected + "\n").encode():
                        peer.sendall(b"Refused: workspace does not match approved tree\n")
                        return 78
                    return run(peer, src, out, temp, opts, revision)
            finally:
                sock.unlink(missing_ok=True)


def interrupted(*_):
    raise InterruptedError("runner stopped")


if __name__ == "__main__":
    if sys.argv[1:] == ["request"]:
        sys.exit(request())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge", required=True, type=Path)
    parser.add_argument("--results", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--target", required=True, type=Path)
    parser.add_argument("--git-image", default="mega2-git-cli:3.8.1")
    parser.add_argument("--timeout", type=int, default=13800)
    signal.signal(signal.SIGTERM, interrupted)
    sys.exit(serve(parser.parse_args()))
