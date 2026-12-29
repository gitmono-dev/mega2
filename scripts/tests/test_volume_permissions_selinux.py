from pathlib import Path
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if __package__:
    from ._engine_snapshot import engine_snapshot_exports
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _engine_snapshot import engine_snapshot_exports
from deploy_local.py import compose_gen
from deploy_local.py import options_schema as schema
from deploy_local.py import platform_probe as p
from deploy_local.py import secrets_mgr

ROOT = Path(__file__).resolve().parents[2]


class VolumeTests(unittest.TestCase):
    def refuse(self, code, fn, *args, **kwargs):
        with self.assertRaises(p.Refusal) as raised:
            fn(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        self.assertTrue(str(raised.exception))
        return raised.exception

    def test_dl10_postgres(self):
        config = {"User": "", "Entrypoint": ["docker-entrypoint.sh"], "Cmd": ["postgres"]}
        service = {"group_add": ["77", "77"]}
        def lookup(user):
            self.assertEqual(user, "postgres")
            return (70, 70, [70, 80])
        self.assertEqual(p.identity("postgres", service, config, lookup), (70, 70, (77, 80)))
        service["user"] = "123:456"
        self.assertEqual(p.identity("postgres", service, config, lookup), (123, 456, (77,)))

    def test_dl10_roles(self):
        for role, user, pair in [("redis", "999:1000", (999, 1000)), ("rustfs", "10001:10001", (10001, 10001)),
                                 ("mega2", "10001:10001", (10001, 10001)), ("mega2", "", (0, 0))]:
            self.assertEqual(p.identity(role, {}, {"User": user}, None), (*pair, ()))
        err = self.refuse("PLATFORM_PREFLIGHT", p.identity, "postgres", {}, {"Entrypoint": ["custom"]}, None)
        self.assertIn("unverified privilege drop", str(err))

    def test_dl10_redis_official_aof_guard_wrapper_allowed_and_tamper_rejected(self):
        config = {"User": "", "Entrypoint": ["docker-entrypoint.sh"], "Cmd": ["redis-server"]}
        guard_script = (
            'if { [ -e dump.rdb ] || [ -e appendonlydir ]; } && [ ! -s appendonlydir/appendonly.aof.manifest ]; then\n'
            '  echo "Redis AOF manifest missing. Stop writers and convert the existing RDB online first (docs/deployment.md)." >&2\n'
            '  exit 1\n'
            'fi\n'
            'exec docker-entrypoint.sh redis-server --appendonly yes --appendfsync always --maxmemory-policy noeviction\n'
        )
        service = {"command": ["/bin/sh", "-ec", guard_script]}
        self.assertEqual(p.identity("redis", service, config, lambda u: (999, 999, [999])), (999, 999, ()))
        tampered = {"command": ["/bin/sh", "-ec", "echo evil; exec redis-server"]}
        err = self.refuse("PLATFORM_PREFLIGHT", p.identity, "redis", tampered, config, lambda u: (999, 999, [999]))
        self.assertIn("unverified privilege drop", str(err))

    def test_dl10_pgdata_and_root_drop_denied(self):
        # PGDATA outside bind, '..' traversal, and missing PGDATA all fail with PLATFORM_PREFLIGHT (never KeyError).
        self.assertEqual(
            p.pg_relative({"environment": {}}, {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]}, "/var/lib/postgresql"),
            "18/docker",
        )
        self.refuse("PLATFORM_PREFLIGHT", p.pg_relative, {}, {"Env": []}, "/var/lib/postgresql")
        self.refuse("PLATFORM_PREFLIGHT", p.pg_relative, {}, {"Env": ["PGDATA=/tmp/pg"]}, "/var/lib/postgresql")
        self.refuse("PLATFORM_PREFLIGHT", p.pg_relative, {}, {"Env": ["PGDATA=/var/lib/postgresql/../escape"]}, "/var/lib/postgresql")

        # Root-writable existing directory fails when postgres entrypoint drops privilege to UID 70.
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        class PgFixture:
            dry = False
            system = "Linux"
            def check(self, saved):
                return ["docker"]
            def run(self, args, **kwargs):
                return json.dumps([{"Id": "sha256:pg", "Config": {"User": "", "Entrypoint": ["docker-entrypoint.sh"], "Cmd": ["postgres"], "Env": ["PGDATA=/var/lib/postgresql/18/docker"]}}])
            def mutate(self, saved, args):
                if "uid_map" in args[-1]:
                    return "0 0 4294967295\nsep\n0 0 4294967295"
                if "id -u" in args[-1]:
                    return "70\n70\n70"
                self.writes = getattr(self, "writes", [])
                self.writes.append(args)
                # Existing dir is root-writable, so dropped user 70:70 gets permission denied without repair.
                if "--user" in args and args[args.index("--user") + 1] == "70:70":
                    raise p.Refusal("VOLUME_DENIED", "permission denied")
                return ""
        with tempfile.TemporaryDirectory() as tmp:
            pg_dir = Path(tmp) / "pg"
            pg_dir.mkdir()
            req = {"engine": p.asdict(snap), "services": {"postgres": {"image": "postgres:18.7", "volumes": [{"type": "bind", "source": str(pg_dir), "target": "/var/lib/postgresql"}]}}}
            engine = PgFixture()
            err = self.refuse("VOLUME_DENIED", p.volumes, engine, req)
            self.assertIn("postgres write probe failed", str(err))
            self.assertTrue(engine.writes)
            self.assertIn("18/docker", engine.writes[0])

    def test_dl10_maps_and_mode_matrix_same_path(self):
        self.assertEqual(p.mapped("rootful", "0 0 4294967295", 70), 70)
        self.assertEqual(p.mapped("userns-remap", "0 200000 65536", 70), 200070)
        self.assertEqual(p.mapped("rootless", "0 501 1\n1 100000 65536", 70), 100069)
        for mapping in ("0 0 65536", "0 501 1", "0 501 1\n1 500 65536", "0 501 1\n1 100000 5"):
            self.refuse("UNKNOWN_UID_MAP", p.mapped, "rootless", mapping, 70)

        # Same bind path tested across rootful, userns-remap, and rootless engines.
        with tempfile.TemporaryDirectory() as tmp:
            bind_dir = Path(tmp) / "shared_path"
            bind_dir.mkdir()
            tables = {
                "rootful": "0 0 4294967295\nsep\n0 0 4294967295",
                "userns-remap": "0 200000 65536\nsep\n0 200000 65536",
                "rootless": "0 501 1\n1 100000 65536\nsep\n0 501 1\n1 100000 65536",
            }
            expected_ids = {"rootful": (999, 1000), "userns-remap": (200999, 201000), "rootless": (100998, 100999)}
            for mode in ("rootful", "userns-remap", "rootless"):
                snap = p.Snapshot("unix:///test", "demo", "1.47", mode)
                class ModeEngine:
                    dry = False
                    system = "Linux"
                    def check(self, saved): return ["docker"]
                    def run(self, args, **kwargs): return '[{"Id":"sha256:r","Config":{"User":"999:1000"}}]'
                    def mutate(self, saved, args):
                        if "uid_map" in args[-1]:
                            return tables[mode]
                        return ""
                req = {"engine": p.asdict(snap), "services": {"redis": {"image": "redis:7", "volumes": [{"type": "bind", "source": str(bind_dir), "target": "/data"}]}}}
                rows = p.volumes(ModeEngine(), req)
                self.assertEqual((rows[0]["host_uid"], rows[0]["host_gid"]), expected_ids[mode])

    def test_dl10_invalid_later_gid_map_zero_mutations(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootless")
        class BadGidEngine:
            dry = False
            system = "Linux"
            def check(self, saved): return ["docker"]
            def run(self, args, **kwargs):
                if "redis" in args[-1]:
                    return '[{"Id":"sha256:r","Config":{"User":"10:10"}}]'
                return '[{"Id":"sha256:p","Config":{"User":"10:99999"}}]'
            def mutate(self, saved, args):
                if "uid_map" in args[-1]:
                    return "0 501 1\n1 100000 65536\nsep\n0 501 1\n1 100000 50"
                return ""
        with tempfile.TemporaryDirectory() as tmp:
            redis_dir = Path(tmp) / "redis"
            mega_dir = Path(tmp) / "mega2"
            req = {
                "engine": p.asdict(snap),
                "services": {
                    "redis": {"image": "redis:7", "volumes": [{"type": "bind", "source": str(redis_dir), "target": "/data"}]},
                    "mega2": {"image": "mega2:latest", "volumes": [{"type": "bind", "source": str(mega_dir), "target": "/var/lib/mega2"}]},
                },
            }
            self.refuse("UNKNOWN_UID_MAP", p.volumes, BadGidEngine(), req)
            self.assertFalse(redis_dir.exists())
            self.assertFalse(mega_dir.exists())

    def test_dl10_labels_and_apply_volume_mounts(self):
        for shared in (True, False):
            self.assertEqual(p.suffix(True, shared, True), ":ro")
            self.assertEqual(p.suffix(False, shared, True), ":z" if shared else ":Z")
            self.assertEqual(p.suffix(False, shared, False), "")
            self.assertEqual(
                compose_gen.render_bind_mount("/srv/data", "/data", readonly=True, shared=shared, enforcing=True),
                "/srv/data:/data:ro",
            )
            self.assertEqual(
                compose_gen.render_bind_mount("/srv/data", "/data", readonly=False, shared=shared, enforcing=True),
                "/srv/data:/data" + (":z" if shared else ":Z"),
            )
            self.assertEqual(
                compose_gen.render_bind_mount("/srv/data", "/data", readonly=False, shared=shared, enforcing=False),
                "/srv/data:/data",
            )
        with patch.object(p, "suffix", return_value=":ro,Z"):
            with self.assertRaises(schema.ConfigError) as exc:
                compose_gen.bind_label(True, False, True)
            self.assertEqual(exc.exception.code, "INVALID_VALUE")

        # Merge :Z/:z/:ro into real final Compose model while preserving mount options and named volumes.
        model = {
            "services": {
                "postgres": {
                    "volumes": [
                        {"type": "bind", "source": "/srv/pg", "target": "/var/lib/postgresql", "bind": {"propagation": "rprivate"}},
                        {"type": "bind", "source": "/srv/ca.crt", "target": "/etc/ssl/ca.crt", "read_only": True, "bind": {"selinux": "Z"}},
                    ]
                },
                "redis": {
                    "volumes": [
                        {"type": "volume", "source": "mega2-redis", "target": "/data"},
                    ]
                },
            }
        }
        rows = [
            {"role": "postgres", "target": "/var/lib/postgresql", "suffix": ":Z", "mount": "/srv/pg:/var/lib/postgresql:Z"},
            {"role": "postgres", "target": "/etc/ssl/ca.crt", "suffix": ":ro", "mount": "/srv/ca.crt:/etc/ssl/ca.crt:ro"},
        ]
        compose_gen.apply_volume_mounts(model, rows)
        pg_vols = model["services"]["postgres"]["volumes"]
        self.assertEqual(pg_vols[0]["bind"], {"propagation": "rprivate", "selinux": "Z"})
        self.assertTrue(pg_vols[1]["read_only"])
        self.assertNotIn("bind", pg_vols[1])
        self.assertEqual(model["services"]["redis"]["volumes"][0]["type"], "volume")
        self.assertEqual(model["services"]["postgres"]["image"] if "image" in model["services"]["postgres"] else None, None)
        stale = {
            "services": {"postgres": {"image": "postgres:18", "volumes": [
                {"type": "bind", "source": "/srv/pg-new", "target": "/var/lib/postgresql"},
            ]}}
        }
        with self.assertRaises(schema.ConfigError) as stale_exc:
            compose_gen.apply_volume_mounts(stale, rows[:1])
        self.assertIn("different path", str(stale_exc.exception))
        self.assertNotIn("selinux", json.dumps(stale))
        dup = [rows[0], dict(rows[0])]
        with self.assertRaises(schema.ConfigError) as dup_exc:
            compose_gen.apply_volume_mounts(model, dup)
        self.assertIn("Duplicate", str(dup_exc.exception))
        missing_svc = {
            "services": {
                "postgres": {"volumes": [{"type": "bind", "source": "/srv/pg", "target": "/var/lib/postgresql"}]},
                "rustfs": {"volumes": [{"type": "bind", "source": "/srv/rustfs", "target": "/data"}]},
            }
        }
        with self.assertRaises(schema.ConfigError) as missing_exc:
            compose_gen.apply_volume_mounts(missing_svc, rows[:1])
        self.assertIn("not probed", str(missing_exc.exception))

    def test_dl10_probe_real_io(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            subprocess.run(["sh", "-ec", p.WRITE_TEST, "probe", directory, "18/docker"], check=True)
            self.assertEqual(list((path / "18/docker").iterdir()), [])
            (path / "bad").symlink_to(path)
            with self.assertRaises(subprocess.CalledProcessError):
                subprocess.run(["sh", "-ec", p.WRITE_TEST, "probe", directory, "bad"], check=True)

    def test_dl10_forbidden(self):
        for location in ("/", "/usr", "/etc/data", "/var", "/var/../etc", "/proc", "/dev",
                         "/var/lib", "/var/log", "/var/cache", "/var/spool", "/private/var"):
            err = self.refuse("PLATFORM_PREFLIGHT", p.safe_path, location)
            self.assertTrue(str(err))
            self.assertRegex(str(err), r"unsafe bind path|system mount refused|invalid data directory")
        with tempfile.TemporaryDirectory() as tmp:
            child = Path(tmp) / "dedicated"
            resolved = p.safe_path(str(child))
            self.assertTrue(str(resolved).endswith("dedicated"))
            self.assertFalse(child.exists())

    @patch.object(os, "fchown", side_effect=PermissionError)
    def test_dl10_repair_scope_and_denial_and_new_parent(self, direct):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        class Fixture:
            dry = False
            system = "Linux"
            denial = "permission denied"
            repairs = 0
            repair_cmds = []
            def check(self, saved):
                if saved != snap:
                    raise p.Refusal("ENGINE_DRIFT", "drift")
                return ["docker"]
            def run(self, args, **kwargs):
                return '[{"Id":"sha256:demo","Config":{"User":"999:1000"}}]'
            def mutate(self, saved, args):
                self.check(saved)
                if "uid_map" in args[-1]:
                    return "0 0 4294967295\nsep\n0 0 4294967295"
                if "repair" in args:
                    self.repairs += 1
                    self.repair_cmds.append(args)
                    return ""
                if self.denial:
                    reason, self.denial = self.denial, None
                    raise p.Refusal("VOLUME_DENIED", reason)
                return ""
        with tempfile.TemporaryDirectory() as tmp:
            # Missing parent directory (/new-root/redis) must be created and leaf still repaired as fresh.
            new_root = Path(tmp) / "new-root"
            path = new_root / "redis"
            selinux_flag = Path(tmp) / "selinux_enforce"
            selinux_flag.write_text("1", encoding="utf-8")
            ro_cfg = Path(tmp) / "redis.conf"
            ro_cfg.write_text("port 6379\n", encoding="utf-8")
            mount = dict(type="bind", source=str(path), target="/data")
            ro_mount = dict(type="bind", source=str(ro_cfg), target="/etc/redis.conf", read_only=True)
            req = dict(engine=p.asdict(snap), services={"redis": dict(image="redis", volumes=[mount, ro_mount])})
            engine = Fixture()
            rows = p.volumes(engine, req, selinux_path=selinux_flag)
            self.assertEqual(rows[0]["host_gid"], 1000)
            self.assertEqual(rows[0]["suffix"], ":Z")
            self.assertEqual(rows[1]["suffix"], ":ro")
            self.assertTrue(rows[1]["mount"].endswith(":ro"))
            direct.assert_called_once()
            self.assertEqual(engine.repairs, 1)
            repair_script = next(arg for arg in engine.repair_cmds[0] if "chown" in str(arg))
            self.assertLess(repair_script.index(".dl-volume-identity"), repair_script.index('chown "$1" /probe'))
            self.assertIn('chown "$1" /probe', repair_script)
            self.assertNotIn("-R", repair_script)
            self.assertIn("ls -A /probe", repair_script)

            (path / "existing").touch()
            before = path.stat()
            counts = direct.call_count, engine.repairs
            for denial in ("AppArmor denial", "permission denied", "cannot relabel SELinux mount"):
                engine.denial = denial
                err = self.refuse("VOLUME_DENIED", p.volumes, engine, req, selinux_path=selinux_flag)
                self.assertIn(denial, str(err))
                self.assertEqual((direct.call_count, engine.repairs), counts)
                self.assertEqual((path.stat().st_uid, path.stat().st_gid), (before.st_uid, before.st_gid))

            # A denial that appears only after the probe starts, and names the probe profile, is confirmed.
            aa_path = Path(tmp) / "aa_redis"
            aa_engine = Fixture()
            aa_req = dict(engine=p.asdict(snap), services={"redis": dict(image="redis", volumes=[dict(type="bind", source=str(aa_path), target="/data")])})
            seen = {"n": 0}

            def fresh_denial():
                seen["n"] += 1
                if seen["n"] == 1:
                    return "older unrelated line\n"
                return 'older unrelated line\naudit: type=1400 apparmor="DENIED" operation="mkdir" profile="docker-default" name="/probe/.dl-write.A2bc3Def/" pid=317 comm="mktemp" requested_mask="c" denied_mask="c"\n'

            err_aa = self.refuse("VOLUME_DENIED", p.volumes, aa_engine, aa_req, audit_reader=fresh_denial)
            self.assertIn("AppArmor denial confirmed", str(err_aa))
            self.assertEqual(aa_engine.repairs, 0)
            self.assertEqual(direct.call_count, counts[0])
            for name in (str(aa_path.resolve()), "/probe/pgdata/.dl-write.X9wy/"):
                self.assertTrue(p._denial_tied_to_probe(f'apparmor="DENIED" name="{name}" comm="mktemp"', aa_path))
            for name in ("", "/probe/other", "/probe2/.dl-write.ABC/", str(aa_path.resolve()) + "-other"):
                self.assertFalse(p._denial_tied_to_probe(f'apparmor="DENIED" profile="docker-default" name="{name}" comm="busybox"', aa_path))

            # A fresh unrelated denial is not confirmed and does not block repair of a new empty directory.
            other_path = Path(tmp) / "other_redis"
            other = Fixture()
            other_req = dict(engine=p.asdict(snap), services={"redis": dict(image="redis", volumes=[dict(type="bind", source=str(other_path), target="/data")])})
            other_seen = {"n": 0}

            def fresh_unrelated():
                other_seen["n"] += 1
                if other_seen["n"] == 1:
                    return "older unrelated line\n"
                return 'older unrelated line\napparmor="DENIED" profile="docker-default" name="/unrelated" comm="other"\n'

            rows_other = p.volumes(other, other_req, audit_reader=fresh_unrelated)
            self.assertEqual(other.repairs, 1)
            self.assertEqual(rows_other[0]["suffix"], "")

            # Unprotected world-writable non-sticky parent refuses exclusive repair.
            unsafe_parent = Path(tmp) / "unsafe_parent"
            unsafe_parent.mkdir()
            os.chmod(unsafe_parent, 0o777)
            try:
                unsafe_req = dict(engine=p.asdict(snap), services={"redis": dict(image="redis", volumes=[dict(type="bind", source=str(unsafe_parent / "redis"), target="/data")])})
                up_engine = Fixture()
                self.refuse("VOLUME_DENIED", p.volumes, up_engine, unsafe_req)
                self.assertEqual(up_engine.repairs, 0)
            finally:
                os.chmod(unsafe_parent, 0o755)

            # Directory swapped during repair's engine check -> VOLUME_DENIED ('bind replaced').
            swap_path = Path(tmp) / "swap_redis"
            class SwapFixture(Fixture):
                def mutate(self, saved, args):
                    if "repair" in args:
                        decoy = Path(tmp) / "swap_decoy"
                        decoy.mkdir(exist_ok=True)
                        swap_path.rename(Path(tmp) / "swap_orig")
                        decoy.rename(swap_path)
                        self.repairs += 1
                        return ""
                    return super().mutate(saved, args)
            swap_req = dict(engine=p.asdict(snap), services={"redis": dict(image="redis", volumes=[dict(type="bind", source=str(swap_path), target="/data")])})
            err_swap = self.refuse("VOLUME_DENIED", p.volumes, SwapFixture(), swap_req)
            self.assertIn("replaced", str(err_swap))
            decoy_now = swap_path
            original = Path(tmp) / "swap_orig"
            self.assertTrue(original.is_dir())
            self.assertTrue(decoy_now.is_dir())
            self.assertEqual(original.stat().st_uid, os.getuid())
            self.assertEqual(decoy_now.stat().st_uid, os.getuid())
            self.assertFalse((decoy_now / ".dl-volume-identity").exists())

            # Verify pull_policy='always' pulls helper and service image before inspecting/probing.
            pull_calls = []
            class PullOrderEngine(Fixture):
                denial = None
                def run(self, args, **kwargs):
                    pull_calls.append(args)
                    return super().run(args, **kwargs)
                def mutate(self, saved, args):
                    pull_calls.append(args)
                    if args[:1] == ["pull"]:
                        return ""
                    return super().mutate(saved, args)
            pull_dir = Path(tmp) / "pull_redis"
            pull_dir.mkdir()
            pull_req = {
                "engine": p.asdict(snap),
                "pull_policy": "always",
                "services": {"redis": {"image": "redis@sha256:" + "c" * 64, "volumes": [{"type": "bind", "source": str(pull_dir), "target": "/data"}]}},
            }
            p.volumes(PullOrderEngine(), pull_req)
            svc_pull_idx = next(i for i, a in enumerate(pull_calls) if "pull" in a and ("redis@sha256:" + "c" * 64) in a)
            svc_insp_idx = next(i for i, a in enumerate(pull_calls) if "image" in a and "inspect" in a and ("redis@sha256:" + "c" * 64) in a)
            self.assertLess(svc_pull_idx, svc_insp_idx)

    def test_dl10_named_and_dry(self):
        request = {"services": {"postgres": {"volumes": [{"type": "volume", "source": "pg"}]}}}
        self.assertEqual(p.volumes(p.Engine(), request), [])
        err = self.refuse("DRY_RUN_FORBIDDEN", p.volumes, p.Engine(dry=True), request)
        self.assertIn("dry-run", str(err))

    def test_dl10_wizard_selinux_end_to_end_and_no_legacy_chown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            gw_dir = state_dir / "secrets" / "proj"
            gw_dir.mkdir(parents=True, mode=0o700)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            rustfs_dir = root / "rustfs-existing"
            rustfs_dir.mkdir()
            (rustfs_dir / "keep-data").write_text("data", encoding="utf-8")
            docker_log = root / "docker.log"
            py_bin = shutil.which("python3")
            bash_bin = shutil.which("bash") or "/bin/bash"
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "wc"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            (bin_dir / "python3").symlink_to(py_bin)
            (bin_dir / "lsof").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (bin_dir / "lsof").chmod(0o755)
            (bin_dir / "docker").write_text(
                f"""#!{py_bin}
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(docker_log)!r}).open("a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
if args[:1] == ["context"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif args[:1] == ["info"]:
    print(json.dumps({{"ID": "d1", "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "OrbStack", "MemTotal": 10**11}}))
elif args[:1] == ["version"]:
    print("27.0.0")
elif args[:2] == ["compose", "version"]:
    print("2.24.4")
elif "compose" in args and "config" in args and "--format" in args:
    if "--no-env-resolution" in args:
        print(json.dumps({{"services": {{"probe": {{"pull_policy": "never"}}}}}}))
    else:
        print(json.dumps({{"services": {{
            "rustfs": {{"image": "rustfs/rustfs:1.0.7", "volumes": [{{"type": "bind", "source": {str(rustfs_dir)!r}, "target": "/data"}}]}},
            "mega2": {{"image": "genedna/mega2:latest", "volumes": [{{"type": "bind", "source": {str(root / "ca.crt")!r}, "target": "/etc/ssl/ca.crt", "read_only": True}}]}}
        }}}}))
elif "compose" in args and "--help" in args:
    print("--pull string always missing never --policy --no-deps --no-start")
else:
    print("")
""",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o755)

            sh_script = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
: > "$TUI_LOG"
STATE_DIR="{state_dir}"
GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"
COMPOSE_FILE="{ROOT / 'linux-storage-only-compose.yml'}"
COMPOSE_DIR="{ROOT}"
PROJECT="proj"
AUTHORITY_ROOT="{gw_dir}"
RECREATE=0
PLATFORM="linux"
HOST_OS="linux"
MODE="storage"
ACCESS="local"
VOLUME_ACTION="keep"
VOL_DIR_POSTGRES=""
VOL_DIR_RUSTFS="{rustfs_dir}"
VOL_DIR_REDIS=""
VOL_DIR_MEGA2=""
ARTIFACTS_ENABLED="true"
OCI_ENABLED="true"
OCI_MAX_UPLOAD=1024
IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433
PORT_MEGA2=9000
PORT_WEB=7001
PORT_COLLAB=7002
PORT_REDIS=16380
PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
{engine_snapshot_exports()}
tui_keep_log() {{ :; }}
tui_stepper() {{ :; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
ui_warn() {{ :; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
run_py platform compose >/dev/null 2>&1 || true
run_python_code 'import json, sys; json.dump({{"services": {{"mega2": {{}}}}}}, open(sys.argv[1], "w"))' "$TMP_DIR/config.json"
run_builder() {{ echo "changed"; }}
cat >"$TMP_DIR/override.yml" <<'YAML'
services:
  mega2:
    environment: {{}}
YAML
dl29_resolve_tls() {{ return 0; }}
dl06_validate_scope_evidence() {{ return 0; }}
reset_builder_env() {{ :; }}
dl08_cedar_install_guard() {{ :; }}
dl06_stamp_scope_labels() {{ :; }}
dl06_verify_final_labels() {{ return 0; }}
dl06_orb_dns_probe() {{ return 0; }}
dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\n' > "$DLWB_OVERRIDE_FILE"; }}
dl07_backup_publication() {{ :; }}
dl07_restore_publication() {{ :; }}
dl07_verify_compose_stage() {{ return 0; }}
remove_our_gateway() {{ :; }}
curl() {{ printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'; }}
eval "$(declare -f run_py | sed '1s/^run_py/_orig_run_py/')"
run_py() {{
  if [[ "${{1:-}}" == "gateway" ]]; then
    printf '{{"services":{{}}}}\\n' > "$3"
    return 0
  fi
  if [[ "${{1:-}}" == "audit-bindings" ]]; then
    return 0
  fi
  _orig_run_py "$@"
}}
dl_compose_caps() {{ printf '%s\\n' '{{"version":"2.24.4","override":true,"pull_policy":"never","policy":true,"up":{{"pull":true}},"run":{{"pull":true}}}}'; }}
dl_engine_check() {{ return 0; }}
dl_assert_engine_pin() {{ return 0; }}
dl_resources() {{
  cat >/dev/null
  printf '%s\\n' '{{"warnings":[],"compose":{{"up":{{"pull":true}},"run":{{"pull":true}}}},"digests":{{}}}}'
}}
dl_volumes() {{
  cat >"{root / "volume-req.json"}"
  printf '%s\\n' '[{{"role":"rustfs","target":"/data","suffix":":Z","mount":"{rustfs_dir}:/data:Z"}},{{"role":"mega2","target":"/etc/ssl/ca.crt","suffix":":ro","mount":"{root / "ca.crt"}:/etc/ssl/ca.crt:ro"}}]'
}}
dl_credentials() {{
  local dest=""
  if [[ "${{1:-}}" == wizard || "${{1:-}}" == stage || "${{1:-}}" == stage-candidate || "${{1:-}}" == commit-staged ]]; then
    dest="${{9:-}}"
  fi
  [[ -n "$dest" ]] || return 0
  cp "$TMP_DIR/final.json" "$dest"
  chmod 600 "$dest"
}}
start_gateway() {{ :; }}
check_health() {{ :; }}
print_install_summary() {{ :; }}
# Simulated engine without a manifest or authority container.
dl15_precheck_write() {{ return 0; }}
dl15_run_guarded() {{ shift; "$@"; }}
dl15_authority_override_path() {{ return 1; }}
apply_stack
"""
            env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                       DL_WORKING_BYTES="10", DL_GENERATION_BYTES="30")
            proc = subprocess.run([bash_bin, "-c", sh_script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            deployed = json.loads((gw_dir / "deploy-local.compose.yml").read_text(encoding="utf-8"))
            self.assertEqual(deployed["services"]["rustfs"]["volumes"][0]["bind"]["selinux"], "Z")
            self.assertTrue(deployed["services"]["mega2"]["volumes"][0]["read_only"])
            self.assertNotIn("bind", deployed["services"]["mega2"]["volumes"][0])
            # Verify legacy blind chown 10001:10001 never ran.
            self.assertNotIn("10001:10001", docker_log.read_text(encoding="utf-8") if docker_log.exists() else "")
            volume_req = json.loads((root / "volume-req.json").read_text(encoding="utf-8"))
            self.assertTrue(volume_req.get("services"))
            self.assertEqual(volume_req.get("pull_policy"), "never")

    def test_dl10_cli_wiring(self):
        bootstrap = ROOT / "scripts" / "deploy_local" / "py" / "_bootstrap.py"
        installer = ROOT / "deploy-local.sh"
        for cmd in (
            [sys.executable, "-I", "-B", str(bootstrap), "platform", "volumes"],
            [str(installer), "platform", "volumes"],
        ):
            proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(ROOT), input="", timeout=15)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            payload = json.loads(proc.stderr)
            self.assertEqual(payload["error"]["code"], "PLATFORM_PREFLIGHT")
            self.assertTrue(payload["error"]["message"])
        rendered = runpy.run_path(str(ROOT / "scripts" / "deploy_local" / "build.py"))["render"]()
        text = installer.read_text(encoding="utf-8")
        self.assertEqual(text, rendered)
        self.assertIn("run_py platform volumes", rendered)
        self.assertIn("dl_volumes()", rendered)
        cg_text = (ROOT / "scripts" / "deploy_local" / "py" / "compose_gen.py").read_text(encoding="utf-8")
        self.assertIn("render_bind_mount", cg_text)
        self.assertIn("apply_volume_mounts", cg_text)

    def test_dl10_rootful_map_drift_policy_recheck_and_mixed(self):
        self.refuse("UNKNOWN_UID_MAP", p.mapped, "rootful", "0 0 65536", 70)
        self.refuse("UNKNOWN_UID_MAP", p.mapped, "rootful", "0 1000 4294967295", 1)
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")

        class BadRoot:
            dry = False
            system = "Linux"
            def check(self, saved):
                return ["docker"]
            def run(self, args, **kwargs):
                return '[{"Id":"sha256:r","Config":{"User":"999:1000"}}]'
            def mutate(self, saved, args):
                if "uid_map" in args[-1]:
                    return "0 0 65536\nsep\n0 0 65536"
                return ""

        with tempfile.TemporaryDirectory() as tmp:
            redis_dir = Path(tmp) / "redis"
            self.refuse("UNKNOWN_UID_MAP", p.volumes, BadRoot(), {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis:7", "volumes": [{"type": "bind", "source": str(redis_dir), "target": "/data"}]}},
            })
            self.assertFalse(redis_dir.exists())

            class Drift(BadRoot):
                def mutate(self, saved, args):
                    if "uid_map" in args[-1]:
                        return "0 0 4294967295\nsep\n0 0 4294967295"
                    raise p.Refusal("ENGINE_DRIFT", "drift")

            drift_dir = Path(tmp) / "drift"
            drift_dir.mkdir()
            err = self.refuse("ENGINE_DRIFT", p.volumes, Drift(), {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis:7", "volumes": [{"type": "bind", "source": str(drift_dir), "target": "/data"}]}},
            })
            self.assertNotIn("VOLUME_DENIED", err.code)

            class Twice:
                dry = False
                system = "Linux"
                repairs = 0
                def check(self, saved):
                    return ["docker"]
                def run(self, args, **kwargs):
                    return '[{"Id":"sha256:r","Config":{"User":"999:1000"}}]'
                def mutate(self, saved, args):
                    if "uid_map" in args[-1]:
                        return "0 0 4294967295\nsep\n0 0 4294967295"
                    if "repair" in args:
                        self.repairs += 1
                        return ""
                    if not hasattr(self, "left"):
                        self.left = 2
                    if self.left:
                        self.left -= 1
                        raise p.Refusal("VOLUME_DENIED", "permission denied")
                    return ""

            fresh = Path(tmp) / "fresh"
            engine = Twice()
            err = self.refuse("VOLUME_DENIED", p.volumes, engine, {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis", "volumes": [{"type": "bind", "source": str(fresh), "target": "/data"}]}},
            })
            self.assertIn("after ownership repair", str(err))
            self.assertEqual(engine.repairs, 1)

            class Policy(Twice):
                info = {"SecurityOptions": ["name=apparmor"]}
                def mutate(self, saved, args):
                    if "uid_map" in args[-1]:
                        return "0 0 4294967295\nsep\n0 0 4294967295"
                    if "repair" in args:
                        self.repairs += 1
                        return ""
                    raise p.Refusal("VOLUME_DENIED", "permission denied")

            blocked = Path(tmp) / "nolog"
            pol = Policy()
            err = self.refuse("VOLUME_DENIED", p.volumes, pol, {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis", "volumes": [{"type": "bind", "source": str(blocked), "target": "/data"}]}},
            }, audit_reader=lambda: "")
            self.assertIn("ambiguous", str(err))
            self.assertNotIn("confirmed", str(err))
            self.assertEqual(pol.repairs, 0)

            parent = Path(tmp) / "tree"
            parent.mkdir()
            child = parent / "ro"
            child.mkdir()

            class Mixed:
                dry = False
                system = "Linux"
                repairs = 0
                def check(self, saved):
                    return ["docker"]
                def run(self, args, **kwargs):
                    return '[{"Id":"sha256:r","Config":{"User":"999:1000"}}]'
                def mutate(self, saved, args):
                    if "repair" in args:
                        self.repairs += 1
                    if "uid_map" in args[-1]:
                        return "0 0 4294967295\nsep\n0 0 4294967295"
                    return ""

            mix = Mixed()
            err = self.refuse("PLATFORM_PREFLIGHT", p.volumes, mix, {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis", "volumes": [
                    {"type": "bind", "source": str(parent), "target": "/data"},
                    {"type": "bind", "source": str(child), "target": "/etc/redis.conf", "read_only": True},
                ]}},
            })
            self.assertIn("mixed writable and read-only", str(err))
            self.assertEqual(mix.repairs, 0)

            class Helper:
                dry = False
                system = "Linux"
                pulls = []
                def check(self, saved):
                    return ["docker"]
                def run(self, args, **kwargs):
                    return '[{"Id":"sha256:r","Config":{"User":"999:1000"}}]'
                def _ensure_probe_image(self, saved, image, pull_policy=None):
                    self.pulls.append((image, pull_policy))
                    if pull_policy == "never":
                        raise p.Refusal("PLATFORM_PREFLIGHT", "helper pull skipped")
                    if pull_policy != "always":
                        raise p.Refusal("PLATFORM_PREFLIGHT", "helper policy was not always")
                def mutate(self, saved, args):
                    if "uid_map" in args[-1]:
                        return "0 0 4294967295\nsep\n0 0 4294967295"
                    return ""

            present = Path(tmp) / "present"
            present.mkdir()
            never = Helper()
            self.refuse("PLATFORM_PREFLIGHT", p.volumes, never, {
                "engine": p.asdict(snap),
                "pull_policy": "never",
                "services": {"redis": {"image": "redis", "volumes": [{"type": "bind", "source": str(present), "target": "/data"}]}},
            })
            self.assertEqual(never.pulls, [(p.PROBE_IMAGE, "never")])
            always = Helper()
            p.volumes(always, {
                "engine": p.asdict(snap),
                "pull_policy": "always",
                "services": {"redis": {"image": "redis", "volumes": [{"type": "bind", "source": str(present), "target": "/data"}]}},
            })
            self.assertIn((p.PROBE_IMAGE, "always"), always.pulls)

    def _redis_engine(self, snap, *, mode_map="0 0 4294967295\nsep\n0 0 4294967295", user="999:1000"):
        class Engine:
            dry = False
            system = "Linux"
            repairs = 0
            calls = []
            timeouts = []
            denial = None
            pull_error = None
            missing = False

            def check(self, saved):
                if saved != snap:
                    raise p.Refusal("ENGINE_DRIFT", "drift")
                return ["docker"]

            def run(self, args, **kwargs):
                if self.missing and "inspect" in args:
                    raise p.Refusal("PLATFORM_PREFLIGHT", "No such image")
                return json.dumps([{"Id": "sha256:demo", "Config": {"User": user}}])

            def mutate_volume(self, saved, args, timeout=10):
                self.calls.append(list(args))
                self.timeouts.append(timeout)
                return self._mutate(args)

            def mutate(self, saved, args, timeout=10):
                raise AssertionError("production volumes() must call mutate_volume")

            def _mutate(self, args):
                if args[:1] == ["pull"]:
                    if self.pull_error:
                        raise p.Refusal("PLATFORM_PREFLIGHT", self.pull_error)
                    return ""
                if "uid_map" in args[-1]:
                    return mode_map
                if "repair" in args:
                    self.repairs += 1
                    return ""
                if self.denial:
                    reason, self.denial = self.denial, None
                    raise p.Refusal("VOLUME_DENIED", reason)
                if any("verify_directory" in str(arg) for arg in args):
                    bind = args[args.index("-v") + 1]
                    host = bind.split(":", 1)[0]
                    pg = args[-1]
                    subprocess.run(["sh", "-ec", p.WRITE_TEST, "probe", host, pg], check=True)
                return ""

        return Engine()

    def test_dl10_pgdata_cleanup_and_credential_classification(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")

        class Pg(self._redis_engine(snap, user="70:70").__class__):
            def run(self, args, **kwargs):
                return json.dumps([{
                    "Id": "sha256:pg",
                    "Config": {
                        "User": "",
                        "Entrypoint": ["docker-entrypoint.sh"],
                        "Cmd": ["postgres"],
                        "Env": ["PGDATA=/var/lib/postgresql/18/docker"],
                    },
                }])

            def _mutate(self, args):
                if "id -u" in str(args[-1]):
                    return "70\n70\n70"
                return super()._mutate(args)

        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            pg_dir = Path(tmp) / "pg"
            engine = Pg()
            req = {
                "engine": p.asdict(snap),
                "services": {"postgres": {"image": "postgres:18.7", "volumes": [
                    {"type": "bind", "source": str(pg_dir), "target": "/var/lib/postgresql"},
                ]}},
            }
            rows = p.volumes(engine, req)
            self.assertEqual(rows[0]["pgdata"], "18/docker")
            self.assertTrue(any("18/docker" in call for call in engine.calls))
            self.assertFalse((pg_dir / "18").exists())
            self.assertFalse(secrets_mgr.retained(pg_dir))
            self.assertIn("mv ", p.WRITE_TEST)
            self.assertIn("verify_directory", p.WRITE_TEST)

    def test_dl10_identity_token_preserves_preexisting_sentinel(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "redis"
            path.mkdir()
            sentinel = path / ".dl-volume-identity"
            sentinel.write_bytes(b"keep-me")
            engine = self._redis_engine(snap)
            req = {"engine": p.asdict(snap), "services": {"redis": {"image": "redis", "volumes": [
                {"type": "bind", "source": str(path), "target": "/data"},
            ]}}}
            p.volumes(engine, req)
            self.assertEqual(sentinel.read_bytes(), b"keep-me")
            engine.denial = "permission denied"
            (path / "data").write_text("x", encoding="utf-8")
            err = self.refuse("VOLUME_DENIED", p.volumes, engine, req)
            self.assertIn("permission denied", str(err))
            self.assertEqual(sentinel.read_bytes(), b"keep-me")

    def test_dl10_failed_fresh_leaf_is_removed_and_empty_owned_dir_refused(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "redis"
            engine = self._redis_engine(snap)
            engine.denial = "probe timed out"
            req = {"engine": p.asdict(snap), "services": {"redis": {"image": "redis", "volumes": [
                {"type": "bind", "source": str(path), "target": "/data"},
            ]}}}
            self.refuse("VOLUME_DENIED", p.volumes, engine, req)
            self.assertFalse(path.exists())
            engine.denial = None
            rows = p.volumes(engine, req)
            self.assertEqual(rows[0]["role"], "redis")
            self.assertTrue(path.is_dir())

            leftover = Path(tmp) / "leftover"
            leftover.mkdir(mode=0o700)
            retry = self._redis_engine(snap)
            retry.denial = "permission denied"
            retry_req = {"engine": p.asdict(snap), "services": {"redis": {"image": "redis", "volumes": [
                {"type": "bind", "source": str(leftover), "target": "/data"},
            ]}}}
            before = leftover.stat()
            with patch.object(os, "fchown") as direct:
                err = self.refuse("VOLUME_DENIED", p.volumes, retry, retry_req)
            self.assertIn("chown 999:1000", str(err))
            direct.assert_not_called()
            self.assertEqual(retry.repairs, 0)
            self.assertEqual((leftover.stat().st_uid, leftover.stat().st_gid), (before.st_uid, before.st_gid))
            self.assertEqual(list(leftover.iterdir()), [])

            # Simulate data arriving during the failed probe and during host repair.
            for stage in ("probe", "repair", "direct"):
                path.rmdir()
                engine = self._redis_engine(snap)
                engine.denial = "permission denied"
                original = engine._mutate
                def mutate(args):
                    if stage == "probe" and "probe" in args:
                        (path / "data").touch()
                    return original(args)
                engine._mutate = mutate
                def repair(fd, uid, gid):
                    if stage == "repair":
                        (path / "data").touch()
                        raise PermissionError
                    self.assertEqual((uid, gid), (999, 1000))
                with patch.object(os, "fchown", side_effect=repair) as direct:
                    if stage == "direct":
                        p.volumes(engine, req)
                    else:
                        self.refuse("VOLUME_DENIED", p.volumes, engine, req)
                        (path / "data").unlink()
                    self.assertEqual(direct.call_count, int(stage != "probe"))
                    self.assertEqual(engine.repairs, 0)

    def test_dl10_service_pull_timeout_and_never_skips_service_pull(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "redis"
            path.mkdir()
            engine = self._redis_engine(snap)
            engine.pull_error = "probe unavailable or timed out: docker"
            req = {
                "engine": p.asdict(snap),
                "pull_policy": "always",
                "services": {"redis": {"image": "redis:7", "volumes": [
                    {"type": "bind", "source": str(path), "target": "/data"},
                ]}},
            }
            err = self.refuse("PLATFORM_PREFLIGHT", p.volumes, engine, req)
            self.assertIn("timed out pulling image redis:7", str(err))
            self.assertIn(p.PULL_TIMEOUT, engine.timeouts)
            self.assertGreaterEqual(p.PULL_TIMEOUT, 30)

            missing = self._redis_engine(snap)
            missing.missing = True
            never_req = dict(req, pull_policy="never")
            err = self.refuse("PLATFORM_PREFLIGHT", p.volumes, missing, never_req)
            self.assertIn("missing locally", str(err))
            self.assertFalse(any(call[:1] == ["pull"] and "redis:7" in call for call in missing.calls))

    def test_dl10_symlink_ancestor_and_empty_rows(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            real = root / "real"
            real.mkdir()
            link = root / "link"
            link.symlink_to(real)
            pg = link / "postgres"
            pg.mkdir()
            snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
            engine = self._redis_engine(snap, user="70:70")

            class Pg(engine.__class__):
                def run(self, args, **kwargs):
                    return json.dumps([{
                        "Id": "sha256:pg",
                        "Config": {"User": "70:70", "Env": ["PGDATA=/var/lib/postgresql/data"]},
                    }])

            req = {"engine": p.asdict(snap), "services": {"postgres": {"image": "postgres:18", "volumes": [
                {"type": "bind", "source": str(pg), "target": "/var/lib/postgresql"},
            ]}}}
            rows = p.volumes(Pg(), req)
            self.assertEqual(os.path.realpath(rows[0]["mount"].split(":", 1)[0]), os.path.realpath(pg))
            model = {"services": {"postgres": {"volumes": [
                {"type": "bind", "source": str(pg), "target": "/var/lib/postgresql"},
            ]}}}
            compose_gen.apply_volume_mounts(model, rows)
            self.assertEqual(model["services"]["postgres"]["volumes"][0]["source"], str(pg))
            with self.assertRaises(schema.ConfigError) as empty:
                compose_gen.apply_volume_mounts({"services": {"postgres": {"volumes": [
                    {"type": "bind", "source": str(pg), "target": "/var/lib/postgresql"},
                ]}}}, [])
            self.assertIn("not probed", str(empty.exception))
            compose_gen.apply_volume_mounts({"services": {"redis": {"volumes": [
                {"type": "volume", "source": "redis-data", "target": "/data"},
            ]}}}, [])

    def test_dl10_selinux_fallback_avc_shared_group_add_and_foreign_parent(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            shared = root / "shared"
            shared.mkdir()
            engine = self._redis_engine(snap)
            engine.info = {"SecurityOptions": ["name=selinux"]}
            req = {"engine": p.asdict(snap), "services": {
                "redis": {"image": "redis", "group_add": ["77"], "volumes": [
                    {"type": "bind", "source": str(shared), "target": "/data"},
                ]},
                "rustfs": {"image": "rustfs", "volumes": [
                    {"type": "bind", "source": str(shared), "target": "/data"},
                ]},
            }}
            rows = p.volumes(engine, req, selinux_path=root / "missing-selinux")
            self.assertEqual({row["suffix"] for row in rows}, {":z"})
            self.assertTrue(any("--group-add" in call and "77" in call for call in engine.calls))

            avc_path = root / "avc-redis"
            avc = self._redis_engine(snap)
            avc.denial = "permission denied"
            seen = {"n": 0}

            def avc_reader():
                seen["n"] += 1
                if seen["n"] == 1:
                    return "baseline\n"
                return 'baseline\navc:  denied  { write } for  comm="mktemp" name="avc-redis"\n'

            err = self.refuse("VOLUME_DENIED", p.volumes, avc, {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis", "volumes": [
                    {"type": "bind", "source": str(avc_path), "target": "/data"},
                ]}},
            }, audit_reader=avc_reader)
            self.assertIn("SELinux AVC denial confirmed", str(err))
            self.assertEqual(avc.repairs, 0)

            parent = root / "foreign"
            parent.mkdir()
            foreign = self._redis_engine(snap)
            with patch.object(p.os, "getuid", return_value=os.getuid() + 1):
                err = self.refuse("VOLUME_DENIED", p.volumes, foreign, {
                    "engine": p.asdict(snap),
                    "services": {"redis": {"image": "redis", "volumes": [
                        {"type": "bind", "source": str(parent / "redis"), "target": "/data"},
                    ]}},
                })
            self.assertIn("foreign-owned", str(err))
            self.assertEqual(foreign.repairs, 0)
            self.assertFalse((parent / "redis").exists())

    def test_dl10_remap_repair_reports_chown_when_container_cannot_enter(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "userns-remap")
        engine = self._redis_engine(snap, mode_map="0 200000 65536\nsep\n0 200000 65536")
        engine.denial = "permission denied"

        def refuse_repair(args):
            if "repair" in args:
                engine.repairs += 1
                raise p.Refusal("VOLUME_DENIED", "permission denied")
            return type(engine)._mutate(engine, args)

        engine._mutate = refuse_repair
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "redis"
            err = self.refuse("VOLUME_DENIED", p.volumes, engine, {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis", "volumes": [
                    {"type": "bind", "source": str(path), "target": "/data"},
                ]}},
            })
            self.assertIn("chown 200999:201000", str(err))
            self.assertFalse(path.exists())

    def test_dl10_unreadable_audit_includes_chown_command(self):
        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        engine = self._redis_engine(snap)
        engine.info = {"SecurityOptions": ["name=apparmor"]}
        engine.denial = "permission denied"
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            path = Path(tmp) / "redis"
            err = self.refuse("VOLUME_DENIED", p.volumes, engine, {
                "engine": p.asdict(snap),
                "services": {"redis": {"image": "redis", "volumes": [
                    {"type": "bind", "source": str(path), "target": "/data"},
                ]}},
            }, audit_reader=lambda: "")
            self.assertIn("ambiguous", str(err))
            self.assertIn("chown 999:1000", str(err))
            self.assertEqual(engine.repairs, 0)

    def test_dl10_foreign_owner_pending_recovery_refuses(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            priv = deploy_dir / "secrets" / "mega2" / "private"
            priv.mkdir(mode=0o700, parents=True)
            key_path = compose_gen.dl28_otp_key_path(deploy_dir / "secrets" / "mega2")
            dest = deploy_dir / "override.yml"
            dest.write_bytes(b"old-override\n")
            os.chmod(dest, 0o640)
            state = schema.load_state(cli_values={
                "deployment.mode": "megaui",
                "deployment.deploy_dir": str(deploy_dir),
                "deployment.project_name": "mega2",
                "megaui.feishu.enabled": True,
                "megaui.feishu.app_id": "cli_x",
                "megaui.feishu.app_secret": "s3cret-value",
            }, environ={})
            real_replace = os.replace

            def crash_after_key(src, dst):
                if Path(dst).resolve() == dest.resolve():
                    raise SystemExit(99)
                return real_replace(src, dst)

            with patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(99)), patch("os.replace", side_effect=crash_after_key):
                with self.assertRaises(SystemExit):
                    compose_gen.prepare_dlwb_override(state, dest, probe_ports=False)
            live = key_path.read_bytes()
            owner_path = priv / compose_gen._DL28_OTP_OWNER_NAME
            owner = json.loads(owner_path.read_text(encoding="utf-8"))
            owner["writer_id"] = "writer-b"
            owner_path.write_text(json.dumps(owner), encoding="utf-8")
            os.chmod(owner_path, 0o600)
            with self.assertRaises(schema.ConfigError) as raised:
                compose_gen._cli(["dl28-recover-pending", str(priv)])
            self.assertEqual(raised.exception.code, "OTP_GENERATION_MISMATCH")
            self.assertIn("another writer", str(raised.exception))
            self.assertEqual(key_path.read_bytes(), live)
            self.assertEqual(dest.read_bytes(), b"old-override\n")

    def test_dl10_wizard_surfaces_denial_and_rejects_empty_rows(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            final = tmp_work / "final.json"
            rustfs = root / "rustfs"
            rustfs.mkdir()
            final.write_text(json.dumps({"services": {"rustfs": {"image": "rustfs", "volumes": [
                {"type": "bind", "source": str(rustfs), "target": "/data"},
            ]}}}), encoding="utf-8")
            script = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
: > "$TUI_LOG"
ENGINE_SNAPSHOT='{{"endpoint":"unix:///test","daemon_id":"demo","api":"1.47","mode":"rootful"}}'
DEPLOY_PULL_POLICY=never
make_py_runtime
dl_volumes() {{
  printf '%s\\n' '{{"error":{{"code":"VOLUME_DENIED","message":"AppArmor denial"}}}}' >&2
  return 2
}}
if _dl_probe_volume_binds; then
  echo unexpected-success
  exit 0
else
  rc=$?
fi
printf 'RC=%s\\n' "$rc"
printf 'ERR=%s\\n' "$DL10_VOLUME_ERROR"
"""
            proc = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", script], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("RC=2", proc.stdout)
            self.assertIn("VOLUME_DENIED", proc.stdout)
            self.assertIn("AppArmor denial", proc.stdout)

            empty = script.replace(
                'printf \'%s\\n\' \'{"error":{"code":"VOLUME_DENIED","message":"AppArmor denial"}}\' >&2\n  return 2',
                "cat >/dev/null\n  printf '%s\\n' '[]'",
            )
            self.assertNotEqual(empty, script)
            denied = subprocess.run([shutil.which("bash") or "/bin/bash", "-c", empty], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
            self.assertEqual(denied.returncode, 0, denied.stdout + denied.stderr)
            self.assertIn("RC=2", denied.stdout)
            self.assertIn("not probed", denied.stdout)

    def test_dl10_wizard_apply_stack_keeps_denial_reason(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            gw_dir = state_dir / "secrets" / "proj"
            gw_dir.mkdir(parents=True, mode=0o700)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            rustfs_dir = root / "rustfs-existing"
            rustfs_dir.mkdir()
            py_bin = shutil.which("python3")
            bash_bin = shutil.which("bash") or "/bin/bash"
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "wc"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            (bin_dir / "python3").symlink_to(py_bin)
            (bin_dir / "lsof").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (bin_dir / "lsof").chmod(0o755)
            (bin_dir / "docker").write_text(
                f"""#!{py_bin}
import json, sys
args = sys.argv[1:]
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
if args[:1] == ["context"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif args[:1] == ["info"]:
    print(json.dumps({{"ID": "d1", "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp"], "OSType": "linux", "OperatingSystem": "OrbStack", "MemTotal": 10**11}}))
elif args[:1] == ["version"]:
    print("27.0.0")
elif args[:2] == ["compose", "version"]:
    print("2.24.4")
elif "compose" in args and "config" in args and "--format" in args:
    print(json.dumps({{"services": {{
        "rustfs": {{"image": "rustfs/rustfs:1.0.7", "volumes": [{{"type": "bind", "source": {str(rustfs_dir)!r}, "target": "/data"}}]}},
        "mega2": {{"image": "genedna/mega2:latest", "volumes": [{{"type": "bind", "source": {str(root / "ca.crt")!r}, "target": "/etc/ssl/ca.crt", "read_only": True}}]}}
    }}}}))
elif "compose" in args and "--help" in args:
    print("--pull string always missing never --policy --no-deps --no-start")
else:
    print("")
""",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o755)
            script = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
: > "$TUI_LOG"
STATE_DIR="{state_dir}"
GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"
COMPOSE_FILE="{ROOT / 'linux-storage-only-compose.yml'}"
COMPOSE_DIR="{ROOT}"
PROJECT="proj"
AUTHORITY_ROOT="{gw_dir}"
RECREATE=0
PLATFORM="linux"
HOST_OS="linux"
MODE="storage"
ACCESS="local"
VOLUME_ACTION="keep"
VOL_DIR_RUSTFS="{rustfs_dir}"
ARTIFACTS_ENABLED="true"
OCI_ENABLED="true"
OCI_MAX_UPLOAD=1024
IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433
PORT_MEGA2=9000
PORT_WEB=7001
PORT_COLLAB=7002
PORT_REDIS=16380
PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
{engine_snapshot_exports()}
tui_keep_log() {{ :; }}
tui_stepper() {{ :; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
ui_warn() {{ :; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
run_py platform compose >/dev/null 2>&1 || true
run_python_code 'import json, sys; json.dump({{"services": {{"mega2": {{}}}}}}, open(sys.argv[1], "w"))' "$TMP_DIR/config.json"
run_builder() {{ echo "changed"; }}
cat >"$TMP_DIR/override.yml" <<'YAML'
services:
  mega2:
    environment: {{}}
YAML
dl29_resolve_tls() {{ return 0; }}
dl06_validate_scope_evidence() {{ return 0; }}
reset_builder_env() {{ :; }}
dl08_cedar_install_guard() {{ :; }}
dl06_stamp_scope_labels() {{ :; }}
dl06_verify_final_labels() {{ return 0; }}
dl06_orb_dns_probe() {{ return 0; }}
dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}
dl07_backup_publication() {{ :; }}
dl07_restore_publication() {{ :; }}
dl07_verify_compose_stage() {{ return 0; }}
remove_our_gateway() {{ :; }}
curl() {{ printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'; }}
eval "$(declare -f run_py | sed '1s/^run_py/_orig_run_py/')"
run_py() {{
  if [[ "${{1:-}}" == "gateway" ]]; then
    printf '{{"services":{{}}}}\\n' > "$3"
    return 0
  fi
  if [[ "${{1:-}}" == "audit-bindings" ]]; then
    return 0
  fi
  _orig_run_py "$@"
}}
dl_compose_caps() {{ printf '%s\\n' '{{"version":"2.24.4","override":true,"pull_policy":"never","policy":true,"up":{{"pull":true}},"run":{{"pull":true}}}}'; }}
dl_engine_check() {{ return 0; }}
dl_assert_engine_pin() {{ return 0; }}
dl_resources() {{
  cat >/dev/null
  printf '%s\\n' '{{"warnings":[],"compose":{{"up":{{"pull":true}},"run":{{"pull":true}}}},"digests":{{}}}}'
}}
dl_volumes() {{
  printf '%s\\n' '{{"error":{{"code":"VOLUME_DENIED","message":"AppArmor denial confirmed"}}}}' >&2
  return 2
}}
dl_credentials() {{ return 0; }}
start_gateway() {{ echo STARTED; }}
check_health() {{ :; }}
print_install_summary() {{ :; }}
# Simulated engine without a manifest or authority container.
dl15_precheck_write() {{ return 0; }}
dl15_run_guarded() {{ shift; "$@"; }}
dl15_authority_override_path() {{ return 1; }}
apply_stack
"""
            env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                       DL_WORKING_BYTES="10", DL_GENERATION_BYTES="30")
            proc = subprocess.run([bash_bin, "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45)
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("VOLUME_DENIED", proc.stderr)
            self.assertIn("AppArmor denial confirmed", proc.stderr)
            self.assertNotIn("STARTED", proc.stdout)
            self.assertFalse((gw_dir / "deploy-local.compose.yml").exists())

    def test_dl10_traces_rerender_reapplies_volume_labels(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            state_dir = root / "state"
            state_dir.mkdir()
            gw_dir = state_dir / "secrets" / "proj"
            gw_dir.mkdir(parents=True, mode=0o700)
            tmp_work = root / "tmpwork"
            tmp_work.mkdir(mode=0o700)
            rustfs_dir = root / "rustfs-existing"
            rustfs_dir.mkdir()
            (tmp_work / "dlwb-state.json").write_text(json.dumps({
                "values": {"traces.enabled": False, "traces.server_id": "", "traces.scope": "local"}
            }), encoding="utf-8")
            py_bin = shutil.which("python3")
            bash_bin = shutil.which("bash") or "/bin/bash"
            for sys_tool in ("awk", "basename", "bash", "cat", "chmod", "cp", "curl", "date", "dirname", "env", "grep", "head", "id", "mkdir", "mktemp", "mv", "openssl", "printf", "rm", "sed", "sh", "sleep", "sort", "stat", "tail", "touch", "tr", "uname", "uniq", "wc"):
                found = shutil.which(sys_tool)
                if found and not (bin_dir / sys_tool).exists():
                    (bin_dir / sys_tool).symlink_to(found)
            (bin_dir / "python3").symlink_to(py_bin)
            (bin_dir / "lsof").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (bin_dir / "lsof").chmod(0o755)
            (bin_dir / "docker").write_text(
                f"""#!{py_bin}
import json, sys
args = sys.argv[1:]
if "--host" in args:
    i = args.index("--host")
    args = args[:i] + args[i+2:]
if args[:1] == ["context"]:
    print(json.dumps([{{"Name": "default", "Endpoints": {{"docker": {{"Host": "unix:///var/run/docker.sock"}}}}}}]))
elif args[:1] == ["info"]:
    print(json.dumps({{"ID": "d1", "ServerAPIVersion": "1.47", "SecurityOptions": ["name=seccomp", "name=selinux"], "OSType": "linux", "OperatingSystem": "OrbStack", "MemTotal": 10**11}}))
elif args[:1] == ["version"]:
    print("27.0.0")
elif args[:2] == ["compose", "version"]:
    print("2.24.4")
elif "compose" in args and "config" in args and "--format" in args:
    print(json.dumps({{"services": {{
        "rustfs": {{"image": "rustfs/rustfs:1.0.7", "volumes": [{{"type": "bind", "source": {str(rustfs_dir)!r}, "target": "/data"}}]}},
        "mega2": {{"image": "genedna/mega2:latest", "volumes": [{{"type": "bind", "source": {str(root / "ca.crt")!r}, "target": "/etc/ssl/ca.crt", "read_only": True}}]}}
    }}}}))
elif "compose" in args and "--help" in args:
    print("--pull string always missing never --policy --no-deps --no-start")
else:
    print("")
""",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o755)
            script = f"""
set -euo pipefail
source "{ROOT / 'deploy-local.sh'}"
TMP_DIR="{tmp_work}"
TUI_LOG="{tmp_work}/tui.log"
: > "$TUI_LOG"
STATE_DIR="{state_dir}"
GATEWAY_DIR="{gw_dir}"
OVERRIDE_FILE="{gw_dir}/deploy-local.compose.yml"
COMPOSE_FILE="{ROOT / 'linux-storage-only-compose.yml'}"
COMPOSE_DIR="{ROOT}"
PROJECT="proj"
AUTHORITY_ROOT="{gw_dir}"
RECREATE=0
PLATFORM="linux"
HOST_OS="linux"
MODE="storage"
ACCESS="local"
VOLUME_ACTION="keep"
VOL_DIR_RUSTFS="{rustfs_dir}"
ARTIFACTS_ENABLED="true"
OCI_ENABLED="true"
OCI_MAX_UPLOAD=1024
IMAGE_MEGA2="genedna/mega2:latest"
PORT_POSTGRES=15433
PORT_MEGA2=9000
PORT_WEB=7001
PORT_COLLAB=7002
PORT_REDIS=16380
PORT_RUSTFS=29000
DEPLOY_PULL_POLICY="never"
DLWB_STATE_FILE="$TMP_DIR/dlwb-state.json"
{engine_snapshot_exports()}
tui_keep_log() {{ :; }}
tui_stepper() {{ :; }}
tui_task_start() {{ :; }}
tui_task_end() {{ :; }}
tui_run() {{ "$@"; }}
ui_warn() {{ :; }}
die() {{ echo "DIED:$1" >&2; exit 2; }}
make_py_runtime
run_py platform compose >/dev/null 2>&1 || true
run_python_code 'import json, sys; json.dump({{"services": {{"mega2": {{}}}}}}, open(sys.argv[1], "w"))' "$TMP_DIR/config.json"
run_builder() {{ echo "changed"; }}
cat >"$TMP_DIR/override.yml" <<'YAML'
services:
  mega2:
    environment: {{}}
YAML
dl29_resolve_tls() {{ return 0; }}
dl06_validate_scope_evidence() {{ return 0; }}
reset_builder_env() {{ :; }}
dl08_cedar_install_guard() {{ :; }}
dl06_stamp_scope_labels() {{ :; }}
dl06_verify_final_labels() {{ return 0; }}
dl06_orb_dns_probe() {{ return 0; }}
dl06_write_scope_evidence() {{ :; }}
dlwb_prepare_override() {{ DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; printf 'services: {{}}\\n' > "$DLWB_OVERRIDE_FILE"; }}
dl07_backup_publication() {{ :; }}
dl07_restore_publication() {{ :; }}
dl07_arm_rollback_traps() {{ :; }}
dl07_verify_compose_stage() {{ return 0; }}
dl07_die_pub() {{ shift; die "$2"; }}
dl28_snapshot_otp_pre_bak() {{ return 0; }}
remove_our_gateway() {{ :; }}
curl() {{ printf '%s\\n' '{{"paths":{{"/api/v1/repos/{{repo}}/artifacts/":{{}}}}}}'; }}
eval "$(declare -f run_py | sed '1s/^run_py/_orig_run_py/')"
run_py() {{
  if [[ "${{1:-}}" == "gateway" ]]; then
    printf '{{"services":{{}}}}\\n' > "$3"
    return 0
  fi
  if [[ "${{1:-}}" == "audit-bindings" ]]; then
    return 0
  fi
  _orig_run_py "$@"
}}
eval "$(declare -f dl06_run_compose_gen | sed '1s/^dl06_run_compose_gen/_orig_dl06_run_compose_gen/')"
dl06_run_compose_gen() {{
  if [[ "${{1:-}}" == "commit-traces-identity" ]]; then
    local meta=""
    while [[ $# -gt 0 ]]; do
      if [[ "$1" == "--meta-out" ]]; then meta="$2"; shift 2; continue; fi
      shift
    done
    printf '%s\\n' '{{"values":{{"traces.enabled":true,"traces.server_id":"550e8400-e29b-41d4-a716-446655440000","traces.scope":"local"}}}}' > "$TMP_DIR/dlwb-state.json"
    printf '%s\\n' '{{"path":"x","changed":1,"pre_exists":0,"post_exists":1,"post_gen":1,"post_sha256":"aa","pre_sha256":"","pre_gen_exists":0,"pre_gen":0}}' > "$meta"
    return 0
  fi
  if [[ "${{1:-}}" == "dl08-state-check" ]]; then
    return 0
  fi
  if [[ "${{1:-}}" == "dl08-publish-override" ]]; then
    cp "$5" "$6"
    printf 'PUBLISHED\\n'
    return 0
  fi
  _orig_dl06_run_compose_gen "$@"
}}
dl_compose_caps() {{ printf '%s\\n' '{{"version":"2.24.4","override":true,"pull_policy":"never","policy":true,"up":{{"pull":true}},"run":{{"pull":true}}}}'; }}
dl_engine_check() {{ return 0; }}
dl_assert_engine_pin() {{ return 0; }}
dl_resources() {{
  cat >/dev/null
  printf '%s\\n' '{{"warnings":[],"compose":{{"up":{{"pull":true}},"run":{{"pull":true}}}},"digests":{{}}}}'
}}
dl_volumes() {{
  cat >/dev/null
  printf '%s\\n' '[{{"role":"rustfs","target":"/data","suffix":":Z","mount":"{rustfs_dir}:/data:Z"}},{{"role":"mega2","target":"/etc/ssl/ca.crt","suffix":":ro","mount":"{root / "ca.crt"}:/etc/ssl/ca.crt:ro"}}]'
}}
dl_credentials() {{
  local dest=""
  if [[ "${{1:-}}" == wizard || "${{1:-}}" == stage || "${{1:-}}" == stage-candidate || "${{1:-}}" == commit-staged ]]; then
    dest="${{9:-}}"
  fi
  [[ -n "$dest" ]] || return 0
  cp "$TMP_DIR/final.json" "$dest"
  chmod 600 "$dest"
}}
start_gateway() {{ :; }}
check_health() {{ :; }}
print_install_summary() {{ :; }}
# Simulated engine without a manifest or authority container.
dl15_precheck_write() {{ return 0; }}
dl15_run_guarded() {{ shift; "$@"; }}
dl15_authority_override_path() {{ return 1; }}
apply_stack
"""
            env = dict(os.environ, PATH=str(bin_dir), TMPDIR=str(tmp_work), MEGA2_DEPLOY_LANG="en",
                       DL_WORKING_BYTES="10", DL_GENERATION_BYTES="30")
            proc = subprocess.run([bash_bin, "-c", script], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            deployed = json.loads((gw_dir / "deploy-local.compose.yml").read_text(encoding="utf-8"))
            self.assertEqual(deployed["services"]["rustfs"]["volumes"][0]["bind"]["selinux"], "Z")
            self.assertTrue(deployed["services"]["mega2"]["volumes"][0]["read_only"])

    def test_dl10_mega2_data_migrate_identity_and_o_path_fallback(self):
        official_cmd = ["-ec", "find /var/lib/mega2 -uid 0 -exec chown -h 10001:10001 {} +"]
        self.assertEqual(
            p.identity(
                "mega2-data-migrate",
                {"user": "0:0", "entrypoint": ["/bin/sh"], "command": official_cmd},
                {},
                None,
            ),
            (0, 0, ()),
        )
        for bad_service in (
            {"user": "0:0", "entrypoint": ["/bin/sh"], "command": ["-ec", "id"]},
            {"user": "0:0", "entrypoint": ["/bin/bash"], "command": official_cmd},
            {"user": "0:0", "entrypoint": ["/bin/sh"], "command": official_cmd + ["extra"]},
        ):
            err = self.refuse("PLATFORM_PREFLIGHT", p.identity, "mega2-data-migrate", bad_service, {}, None)
            self.assertIn("unknown root entrypoint", str(err))

        snap = p.Snapshot("unix:///test", "demo", "1.47", "rootful")
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            existing = (Path(tmp) / "existing-mega2").resolve()
            existing.mkdir(mode=0o700)
            fresh = (Path(tmp) / "fresh-mega2").resolve()
            fake_o_path = 0x200000
            real_open = os.open
            o_path_calls = []

            def wrapped_open(path, flags, *args, **kwargs):
                target = Path(path)
                if target == existing and (flags & fake_o_path):
                    o_path_calls.append(flags)
                    clean_flags = (flags & ~fake_o_path) | os.O_RDONLY
                    return real_open(path, clean_flags, *args, **kwargs)
                if target in (existing, fresh):
                    raise PermissionError(13, "Permission denied", str(path))
                return real_open(path, flags, *args, **kwargs)

            engine = self._redis_engine(snap, user="10001:10001")
            req_existing = {
                "engine": p.asdict(snap),
                "services": {
                    "mega2": {
                        "image": "mega2:local",
                        "volumes": [{"type": "bind", "source": str(existing), "target": "/var/lib/mega2"}],
                    },
                },
            }
            with patch.object(os, "O_PATH", fake_o_path, create=True), patch.object(os, "open", side_effect=wrapped_open):
                rows = p.volumes(engine, req_existing)
            self.assertEqual(len(o_path_calls), 1)
            self.assertEqual(rows[0]["role"], "mega2")

            req_fresh = {
                "engine": p.asdict(snap),
                "services": {
                    "mega2": {
                        "image": "mega2:local",
                        "volumes": [{"type": "bind", "source": str(fresh), "target": "/var/lib/mega2"}],
                    },
                },
            }
            with patch.object(os, "O_PATH", fake_o_path, create=True), patch.object(os, "open", side_effect=wrapped_open):
                with self.assertRaises(PermissionError):
                    p.volumes(engine, req_fresh)
            self.assertEqual(len(o_path_calls), 1)
