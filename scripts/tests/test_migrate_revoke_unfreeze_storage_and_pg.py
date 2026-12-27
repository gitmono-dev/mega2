"""Wave 5D Part 2: DL-111 / DL-148 revoke unfreeze storage restore and rebuild."""
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import threading
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import backup_restore as br
from deploy_local.py import migrator as mg
import hashlib




def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def _split_acl_item(item):
    """One `grantee=privs/grantor` item -> `(grantee, {priv: grant_option})`."""
    grantee, _, rest = str(item).partition("=")
    privileges, _, _grantor = rest.partition("/")
    grants = {}
    pending = None
    for char in privileges:
        if char == "*":
            grants[pending] = True
            pending = None
            continue
        pending = char
        grants.setdefault(char, False)
    return grantee, grants


def _render_privileges(grants):
    return "".join(letter + ("*" if grants[letter] else "") for letter in grants)


def freeze_document(**overrides):
    """A `pre_freeze_state.json` document that passes `validate_pre_freeze_state`."""
    document = {
        "schema": mg.FREEZE_STATE_SCHEMA,
        "tx_id": "t1",
        "project": "mega2",
        "created_at": "2026-12-26T00:00:00Z",
        "stage": "prepared",
        "freeze_seq": 1,
        "services": {
            "mega2": {
                "service": "mega2",
                "existed": True,
                "cid": "c1",
                "image_ref": "mega2:latest",
                "image_id": "sha256:aa",
                "repo_digests": [],
                "rollback_tag": "mega2-rollback-migrate:t1-mega2",
                "rendered_compose_sha256": "0" * 64,
                "was_running": True,
                "restart_policy": "unless-stopped",
                "max_retry_count": 0,
            },
        },
        "absent_services": [],
        "external_pg_lock_state": lock_state(),
        "mount_groups": {},
        "binds": [],
        "ports": {},
        "fstab": {},
        "systemd": {},
        "lvm": {},
        "freeze_manifest_sha256": "0" * 64,
    }
    document.update(overrides)
    return document


def frozen_runtime(name):
    """The freeze-time runtime configuration of one service container."""
    return {
        "env": ["MEGA2_SERVICE=%s" % name, "PATH=/usr/bin"],
        "cmd": ["/bin/%s" % name, "--serve"],
        "entrypoint": ["/entrypoint.sh"],
        "mounts": [("/srv/mega2/%s" % name, "/data")],
        "network_mode": "host",
    }


def stripped_runtime():
    """What the image-only rollback file alone would produce."""
    return {"env": [], "cmd": [], "entrypoint": [], "mounts": [], "network_mode": ""}


class ManagedPg:
    """Managed-database session: drain, ACL writes, and datacl readback.

    The model keeps the owner entry, every privilege letter and the
    privilege-specific grant options that a real `pg_database.datacl` carries.
    """

    OWNER = "postgres"

    def __init__(self, databases, *, terminate=True, fail_statement=None, remaining=(),
                 remaining_sequence=None, fail_readback=None, instance="7001",
                 autocommit=True):
        self.databases = {
            name: (None if acl is None else list(acl)) for name, acl in databases.items()
        }
        self.terminate = terminate
        self.fail_statement = fail_statement
        self.remaining = list(remaining)
        self.remaining_sequence = None if remaining_sequence is None else [list(item) for item in remaining_sequence]
        self.fail_readback = fail_readback
        self.instance = instance
        self.autocommit = autocommit
        self.queries = []
        self.executed = []
        self.events = []
        self.polls = 0

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        self.events.append(("query", sql))
        if "pg_terminate_backend" in sql:
            return [{"pg_terminate_backend": self.terminate}]
        if "FROM pg_stat_activity" in sql:
            self.polls += 1
            if self.remaining_sequence is not None:
                index = min(self.polls, len(self.remaining_sequence)) - 1
                return list(self.remaining_sequence[index])
            return list(self.remaining)
        if "SELECT datname, datacl FROM pg_database" in sql:
            name = params[0]
            if self.fail_readback and self.fail_readback == name:
                raise RuntimeError("datacl readback failed for %s" % name)
            if name not in self.databases:
                return []
            return [{"datname": name, "datacl": self.databases[name]}]
        if "pg_control_system" in sql:
            return [{"system_identifier": self.instance}]
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        self.events.append(("execute", sql))
        if self.fail_statement and self.fail_statement in sql:
            raise RuntimeError("acl statement failed")
        self._apply(sql)
        return 1

    def _apply(self, sql):
        tokens = sql.split()
        if len(tokens) < 7 or tokens[0] not in ("GRANT", "REVOKE") or tokens[3] != "DATABASE":
            return
        verb, database, grantee = tokens[0], tokens[4], tokens[6]
        grant_option = sql.endswith("WITH GRANT OPTION")
        acl = self.databases.get(database)
        if acl is None:
            # PostgreSQL 16 materialises NULL as `{=Tc/owner,owner=CTc/owner}`: no owner grant options.
            acl = ["=Tc/%s" % self.OWNER, "%s=CTc/%s" % (self.OWNER, self.OWNER)]
        entries = {}
        order = []
        for item in acl:
            name, grants = _split_acl_item(item)
            entries[name] = dict(grants)
            if name not in order:
                order.append(name)
        name = "" if grantee == "PUBLIC" else grantee
        current = dict(entries.get(name) or {})
        if verb == "GRANT":
            current["c"] = bool(grant_option)
        else:
            current.pop("c", None)
        if current:
            entries[name] = current
            if name not in order:
                order.append(name)
        else:
            entries.pop(name, None)
            order = [item for item in order if item != name]
        self.databases[database] = [
            "%s=%s/%s" % (item, _render_privileges(entries[item]), self.OWNER) for item in order
        ]


class ResiduePg:
    """Answers the residue query for one database `m`."""

    def __init__(self, datacl):
        self.datacl = datacl

    def query(self, sql, params=()):
        assert sql == mg.PG_DATACL_SQL and params == (["m"],)
        return [{"datname": "m", "datacl": self.datacl}]


class UnrelatedPg:
    """Session connected to unrelated database B. A second plain CREATE fails."""

    def __init__(self, database="unrelated", *, instance="7001", stale_after=0):
        self.database = database
        self.instance = instance
        self.created = False
        self.temp_rows = []
        self.queries = []
        self.executed = []
        self.writes = 0
        self.stale_after = int(stale_after)

    @staticmethod
    def _unqualified(sql):
        # A temp table always lives in pg_temp, so the schema-qualified and the
        # bare spelling name the same session-local relation.
        return sql.replace("pg_temp.mega2_freeze_live", "mega2_freeze_live")

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        sql = self._unqualified(sql)
        if "current_database()" in sql:
            return [{"db": self.database}]
        if "pg_control_system" in sql:
            return [{"system_identifier": self.instance}]
        if "pg_database WHERE datname = %s" in sql:
            return [{"datname": params[0]}] if params and params[0] == self.database else []
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        if "SELECT token FROM mega2_freeze_live" in sql:
            return [{"token": token} for token in self.temp_rows]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        sql = self._unqualified(sql)
        if "CREATE TEMP TABLE" in sql and "mega2_freeze_live" in sql:
            if self.created and "IF NOT EXISTS" not in sql:
                raise RuntimeError('relation "mega2_freeze_live" already exists')
            self.created = True
            return 1
        if "INSERT INTO mega2_freeze_live" in sql:
            self.writes += 1
            if self.stale_after and self.writes > self.stale_after:
                return 0
            self.temp_rows.append(params[0])
            return 1
        return 1


def lock_state(**overrides):
    state = {
        "apply_order": ["mega2", "views"],
        "maintenance_db": "postgres",
        "roles": ["mega2_app"],
        "databases": {
            "mega2": {
                "public_connect": False,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": ["mega2_app=c/postgres"],
                "orig_managed_db_settings": {},
            },
            "views": {
                "public_connect": True,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": ["=c/postgres"],
                "orig_managed_db_settings": {},
            },
        },
    }
    state.update(overrides)
    return state


def write_group(root, name, marker_names):
    frozen = Path(root) / ("frozen-" + name)
    frozen.mkdir()
    payload = frozen / "data.txt"
    payload.write_text(name, encoding="utf-8")
    for marker in marker_names:
        (frozen / marker).write_text("owner", encoding="utf-8")
    src = Path(root) / ("live-" + name)
    return frozen, src


class D111RevokeStorageTests(unittest.TestCase):
    def test_dl111_remount_groups_rw_reports_zero_st_rdonly(self):
        flags = {"/mnt/one": int(getattr(os, "ST_RDONLY", 1)), "/mnt/two": int(getattr(os, "ST_RDONLY", 1))}
        calls = []

        def statvfs(path):
            return type("StatVfs", (), {"f_flag": flags[str(path)]})()

        class Host:
            def run(self, argv):
                calls.append([str(part) for part in argv])
                flags[str(argv[-1])] = 0
                return 0, "", ""

        document = {"mount_groups": {"/mnt/one": {}, "/mnt/two": {}}}
        result = mg.remount_groups_after_revoke(document, host=Host(), statvfs=statvfs)
        self.assertEqual(result["count"], 2)
        self.assertEqual([item["st_rdonly"] for item in result["mounts"]], [0, 0])
        self.assertEqual(result["st_rdonly_total"], 0)
        self.assertEqual([call[-1] for call in calls], ["/mnt/one", "/mnt/two"])
        self.assertTrue(all(call[:3] == ["mount", "-o", "remount,rw"] for call in calls))

        class FailingHost:
            def run(self, argv):
                return 1, "", "remount refused"

        with self.assertRaises(mg.MigrateError) as failed:
            mg.remount_groups_after_revoke(document, host=FailingHost(), statvfs=statvfs)
        self.assertEqual(failed.exception.code, "STORAGE_FENCE_UNPROVABLE")

        flags["/mnt/two"] = int(getattr(os, "ST_RDONLY", 1))

        class PartialHost:
            def run(self, argv):
                if str(argv[-1]) == "/mnt/one":
                    flags["/mnt/one"] = 0
                return 0, "", ""

        with self.assertRaises(mg.MigrateError) as stubborn:
            mg.remount_groups_after_revoke(document, host=PartialHost(), statvfs=statvfs)
        self.assertEqual(stubborn.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertEqual(mg.measure_st_rdonly("/mnt/two", statvfs=statvfs), 1)

    def test_dl111_mount_group_evidence_must_cover_every_renamed_group(self):
        flags = {"/mnt/one": 0}

        def statvfs(path):
            return type("StatVfs", (), {"f_flag": flags[str(path)]})()

        class Host:
            def run(self, argv):
                flags[str(argv[-1])] = 0
                return 0, "", ""

        for missing in ({}, None):
            with self.assertRaises(mg.MigrateError) as empty:
                mg.remount_groups_after_revoke(
                    {"mount_groups": missing, "renamed": [{"src": "/mnt/one/data", "frozen": "/mnt/one/f"}]},
                    host=Host(), statvfs=statvfs,
                )
            self.assertEqual(empty.exception.code, "STORAGE_FENCE_UNPROVABLE")

        with self.assertRaises(mg.MigrateError) as uncovered:
            mg.remount_groups_after_revoke(
                {
                    "mount_groups": {"/mnt/one": {}},
                    "renamed": [{"src": "/srv/other/data", "frozen": "/srv/other/f"}],
                },
                host=Host(), statvfs=statvfs,
            )
        self.assertEqual(uncovered.exception.code, "STORAGE_FENCE_UNPROVABLE")

        with self.assertRaises(mg.MigrateError) as nameless:
            mg.remount_groups_after_revoke(
                {"mount_groups": {"/mnt/one": {}}, "renamed": [{"frozen": "/mnt/one/f"}]},
                host=Host(), statvfs=statvfs,
            )
        self.assertEqual(nameless.exception.code, "STORAGE_FENCE_UNPROVABLE")

        covered = mg.remount_groups_after_revoke(
            {
                "mount_groups": {"/mnt/one": {}},
                "renamed": [{"src": "/mnt/one/data", "frozen": "/mnt/one/f"}],
            },
            host=Host(), statvfs=statvfs,
        )
        self.assertEqual(covered["count"], 1)

    def test_dl111_posix_bits_and_reverse_rename_keep_owner_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            first, first_src = write_group(tmp, "one", [".mega2-owner-mega2"])
            second, second_src = write_group(tmp, "two", [".mega2-owner-mega2", ".mega2-owner-views"])
            renamed = [
                {"src": str(first_src), "frozen": str(first), "owner_markers": [".mega2-owner-mega2"]},
                {"src": str(second_src), "frozen": str(second),
                 "owner_markers": [".mega2-owner-mega2", ".mega2-owner-views"]},
            ]
            before = stat.S_IMODE(os.stat(first / "data.txt").st_mode)
            seal = mg.seal_frozen_groups(renamed)
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, seal)
            self.assertEqual(stat.S_IMODE(os.stat(first / "data.txt").st_mode) & 0o222, 0)
            result = mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(
                result["events"],
                [("posix", str(first)), ("posix", str(second)),
                 ("rename", str(second_src)), ("rename", str(first_src))],
            )
            self.assertTrue(result["reverse"])
            self.assertTrue(first_src.is_dir())
            self.assertTrue(second_src.is_dir())
            self.assertFalse(first.exists())
            self.assertEqual(stat.S_IMODE(os.stat(first_src / "data.txt").st_mode), before)
            self.assertEqual(
                result["owner_markers"][str(second_src)],
                [".mega2-owner-mega2", ".mega2-owner-views"],
            )
            self.assertEqual(result["owner_marker_count"], 3)

    def test_dl111_symlinks_are_never_captured_sealed_or_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2"])
            secret = frozen / "a-secret"
            secret.write_text("secret", encoding="utf-8")
            os.chmod(secret, 0o600)
            outside = Path(tmp) / "outside"
            outside.write_text("outside", encoding="utf-8")
            os.chmod(outside, 0o600)
            (frozen / "z-link").symlink_to(secret)
            (frozen / "ext").symlink_to(outside)
            renamed = [{"src": str(src), "frozen": str(frozen), "owner_markers": [".mega2-owner-mega2"]}]
            seal = mg.seal_frozen_groups(renamed)
            self.assertNotIn("z-link", seal["modes"][str(frozen)])
            self.assertNotIn("ext", seal["modes"][str(frozen)])
            self.assertEqual(stat.S_IMODE(os.lstat(secret).st_mode), 0o400)
            self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o600)
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, seal)
            mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(stat.S_IMODE(os.lstat(src / "a-secret").st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o600)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "frozen"
            root.mkdir()
            target = root / "a-secret"
            target.write_text("secret", encoding="utf-8")
            os.chmod(target, 0o600)
            (root / "z-link").symlink_to(target)
            applied = mg.restore_posix_modes(
                str(root), {".": 0o755, "a-secret": 0o600, "z-link": 0o777},
            )
            self.assertEqual(applied["applied"], 2)
            self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o600)

    def test_dl111_mode_readback_and_post_rename_markers_are_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2", ".mega2-owner-views"])
            renamed = [{"src": str(src), "frozen": str(frozen),
                        "owner_markers": [".mega2-owner-mega2", ".mega2-owner-views"]}]
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, mg.seal_frozen_groups(renamed))

            def noop_chmod(path, mode):
                return None

            with self.assertRaises(mg.MigrateError) as readback:
                mg.restore_posix_and_renames_after_revoke(document, chmod=noop_chmod)
            self.assertEqual(readback.exception.code, "STORAGE_FENCE_UNPROVABLE")
            self.assertTrue(frozen.exists())
            self.assertFalse(src.exists())

        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2", ".mega2-owner-views"])
            renamed = [{"src": str(src), "frozen": str(frozen),
                        "owner_markers": [".mega2-owner-mega2", ".mega2-owner-views"]}]
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, mg.seal_frozen_groups(renamed))

            def marker_dropping_rename(source, target):
                os.rename(source, target)
                os.unlink(str(Path(target) / ".mega2-owner-views"))

            with self.assertRaises(mg.MigrateError) as lost:
                mg.restore_posix_and_renames_after_revoke(document, rename=marker_dropping_rename)
            self.assertEqual(lost.exception.code, "UNFREEZE_OWNER_MARKER_MISSING")
            self.assertIn("after the reverse rename", lost.exception.message)

    def test_dl111_missing_modes_markers_and_collisions_refuse_before_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2", ".mega2-owner-views"])
            other, other_src = write_group(tmp, "two", [".mega2-owner-mega2"])
            renamed = [
                {"src": str(src), "frozen": str(frozen),
                 "owner_markers": [".mega2-owner-mega2", ".mega2-owner-views"]},
                {"src": str(other_src), "frozen": str(other), "owner_markers": [".mega2-owner-mega2"]},
            ]
            (frozen / ".mega2-owner-views").unlink()
            seal = mg.seal_frozen_groups(renamed)
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, seal)
            bare = {"renamed": renamed}
            with self.assertRaises(mg.MigrateError) as missing_modes:
                mg.restore_posix_and_renames_after_revoke(bare)
            self.assertEqual(missing_modes.exception.code, "FREEZE_STATE_MODES")
            self.assertTrue(frozen.exists())
            self.assertFalse(src.exists())
            self.assertEqual(stat.S_IMODE(os.stat(frozen / "data.txt").st_mode) & 0o222, 0)

            with self.assertRaises(mg.MigrateError) as missing_marker:
                mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(missing_marker.exception.code, "UNFREEZE_OWNER_MARKER_MISSING")
            self.assertTrue(frozen.exists())
            self.assertTrue(other.exists())
            self.assertFalse(src.exists())
            self.assertFalse(other_src.exists())

        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2"])
            other, other_src = write_group(tmp, "two", [".mega2-owner-mega2"])
            renamed = [
                {"src": str(src), "frozen": str(frozen), "owner_markers": [".mega2-owner-mega2"]},
                {"src": str(other_src), "frozen": str(other), "owner_markers": [".mega2-owner-mega2"]},
            ]
            document = {"renamed": renamed}
            mg.bind_sealed_modes(document, mg.seal_frozen_groups(renamed))
            other_src.mkdir()
            with self.assertRaises(mg.MigrateError) as collision:
                mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(collision.exception.code, "UNFREEZE_RENAME_COLLISION")
            self.assertTrue(frozen.exists())
            self.assertTrue(other.exists())
            self.assertFalse(src.exists())

    def test_dl111_partial_mode_maps_refuse_before_any_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2"])
            renamed = [{"src": str(src), "frozen": str(frozen), "owner_markers": [".mega2-owner-mega2"]}]
            seal = mg.seal_frozen_groups(renamed)
            complete = dict(seal["modes"][str(frozen)])

            for broken in ({}, {".mega2-owner-mega2": complete[".mega2-owner-mega2"]},
                           dict(complete, **{"ghost.txt": 0o644})):
                document = {"renamed": renamed, "sealed_modes": {str(frozen): broken}}
                with self.assertRaises(mg.MigrateError) as partial:
                    mg.restore_posix_and_renames_after_revoke(document)
                self.assertEqual(partial.exception.code, "FREEZE_STATE_MODES")
                self.assertTrue(frozen.exists())
                self.assertFalse(src.exists())

            without_root = dict(complete)
            without_root.pop(".")
            document = {"renamed": renamed, "sealed_modes": {str(frozen): without_root}}
            with self.assertRaises(mg.MigrateError) as rootless:
                mg.restore_posix_and_renames_after_revoke(document)
            self.assertEqual(rootless.exception.code, "FREEZE_STATE_MODES")

            with self.assertRaises(mg.MigrateError) as unbound:
                mg.bind_sealed_modes({"renamed": renamed}, {"modes": {str(frozen): {}}})
            self.assertEqual(unbound.exception.code, "FREEZE_STATE_MODES")

    def test_dl111_sealed_modes_persist_before_the_first_chmod_and_survive_a_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = Path(tmp) / "authority"
            authority.mkdir(mode=0o700)  # authority roots are private (mf.ensure_authority_root)
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2"])
            payload = frozen / "data.txt"
            os.chmod(payload, 0o644)
            original = stat.S_IMODE(os.lstat(payload).st_mode)
            renamed = [{"src": str(src), "frozen": str(frozen), "owner_markers": [".mega2-owner-mega2"]}]
            identity = str(Path(tmp) / "pg-physical-identity.json")

            with self.assertRaises(mg.MigrateError) as required:
                mg.export_identity_and_seal(
                    pg=Mst2IdentityPg(), managed_dbs=["mega2"], renamed=renamed, identity_path=identity,
                )
            self.assertEqual(required.exception.code, "FREEZE_STATE_MODES")

            def refusing_chmod(path, mode):
                raise OSError("chmod refused")

            with self.assertRaises(OSError):
                mg.export_identity_and_seal(
                    pg=Mst2IdentityPg(), managed_dbs=["mega2"], renamed=renamed, identity_path=identity,
                    dump_result=completed_dumps(tmp, ["mega2"]),
                    chmod=refusing_chmod, freeze_document=freeze_document(),
                    authority_root=str(authority),
                )
            persisted = mg.read_pre_freeze_state(str(authority))
            self.assertEqual(persisted["sealed_modes"][str(frozen)]["data.txt"], original)
            self.assertEqual(stat.S_IMODE(os.lstat(payload).st_mode), original)

            os.chmod(payload, 0o444)
            result = mg.export_identity_and_seal(
                pg=Mst2IdentityPg(), managed_dbs=["mega2"], renamed=renamed, identity_path=identity,
                dump_result=completed_dumps(tmp, ["mega2"]),
                freeze_document=freeze_document(), authority_root=str(authority),
            )
            self.assertEqual(result["seal"]["modes"][str(frozen)]["data.txt"], original)
            reread = mg.read_pre_freeze_state(str(authority))
            self.assertEqual(reread["sealed_modes"][str(frozen)]["data.txt"], original)
            mg.restore_posix_and_renames_after_revoke(
                {"renamed": renamed, "sealed_modes": reread["sealed_modes"]}
            )
            self.assertEqual(stat.S_IMODE(os.lstat(src / "data.txt").st_mode), original)

    def test_dl111_scoped_pg_terminate_polls_to_a_bounded_deadline(self):
        initial = {"mega2": ["mega2_app=c/postgres"], "views": ["=c/postgres"]}
        document = {"external_pg_lock_state": lock_state()}

        late = ManagedPg(initial, remaining_sequence=[[{"pid": 42}], []])
        result = mg.return_external_pg_after_revoke(
            late, document, maintenance_db="postgres",
            unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            poll_attempts=4, poll_delay=0, sleep=lambda _seconds: None,
        )
        self.assertEqual(result["terminated"]["polls"], 2)
        self.assertGreaterEqual(len(result["unrelated_samples"]), mg.MIN_UNRELATED_PROBES)
        self.assertEqual(len(set(result["unrelated_tokens"])), len(result["unrelated_samples"]))

        never = ManagedPg(initial, remaining=[[{"pid": 42}]])
        with self.assertRaises(mg.MigrateError) as stuck:
            mg.return_external_pg_after_revoke(
                never, document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
                poll_attempts=3, poll_delay=0, sleep=lambda _seconds: None,
            )
        self.assertEqual(stuck.exception.code, "EXTERNAL_PG_DRAIN_INCOMPLETE")
        self.assertEqual(never.executed, [])
        self.assertGreaterEqual(len(never.queries), 3)

        blocked = ManagedPg(initial, terminate=False)
        with self.assertRaises(mg.MigrateError) as drained:
            mg.return_external_pg_after_revoke(
                blocked, document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
                poll_attempts=3, poll_delay=0, sleep=lambda _seconds: None,
            )
        self.assertEqual(drained.exception.code, "EXTERNAL_PG_DRAIN_INCOMPLETE")
        self.assertEqual(blocked.executed, [])

    def test_dl111_scoped_pg_terminate_then_reverse_apply_order_keeps_db_b_writable(self):
        initial = {
            "mega2": ["mega2_app=c/postgres"],
            "views": ["=c/postgres"],
        }
        pg = ManagedPg(initial)
        unrelated = UnrelatedPg()
        document = {"external_pg_lock_state": lock_state()}
        result = mg.return_external_pg_after_revoke(
            pg, document, maintenance_db="postgres",
            unrelated_db="unrelated", unrelated_pg=unrelated,
        )
        drain = [item for item in pg.queries if "pg_terminate_backend" in item[0]]
        self.assertEqual(len(drain), 1)
        self.assertIn("datname = ANY(%s)", drain[0][0])
        self.assertIn("usename = ANY(%s)", drain[0][0])
        self.assertEqual(drain[0][1][0], ["mega2", "views"])
        self.assertEqual(drain[0][1][1], ["mega2_app"])
        statements = [sql for sql, _params in pg.executed]
        self.assertEqual(statements, [
            "GRANT CONNECT ON DATABASE views TO PUBLIC",
            "REVOKE CONNECT ON DATABASE views FROM mega2_app",
            "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
            "GRANT CONNECT ON DATABASE mega2 TO mega2_app",
        ])
        self.assertEqual(pg.databases["views"], ["=c/postgres"])
        self.assertEqual(pg.databases["mega2"], ["mega2_app=c/postgres"])
        self.assertIsNone(mg.datacl_restore_mismatch(
            ["mega2_app=c/postgres"], pg.databases["mega2"],
        ))
        self.assertGreaterEqual(len(result["unrelated_samples"]), 4)
        self.assertTrue(all(sample["write"] for sample in result["unrelated_samples"]))
        self.assertEqual(len(set(result["unrelated_tokens"])), len(result["unrelated_samples"]))
        self.assertTrue(any(
            "INSERT INTO mega2_freeze_live" in UnrelatedPg._unqualified(sql) for sql, _params in unrelated.executed
        ))
        self.assertTrue(any("IF NOT EXISTS" in sql for sql, _params in unrelated.executed))
        self.assertFalse(any("mega2_freeze_live" in sql for sql, _params in pg.executed))
        event_kinds = [kind for kind, _sql in pg.events]
        self.assertLess(event_kinds.index("query"), event_kinds.index("execute"))

        partial = lock_state(apply_order=["views"])
        skipped = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as coverage:
            mg.return_external_pg_after_revoke(
                skipped, {"external_pg_lock_state": partial},
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(coverage.exception.code, "EXTERNAL_PG_LOCK_STATE")
        self.assertEqual(skipped.queries, [])

        failing = ManagedPg(initial, fail_statement="DATABASE views FROM mega2_app")
        with self.assertRaises(mg.MigrateError) as continued:
            mg.return_external_pg_after_revoke(
                failing, document, unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(continued.exception.code, "EXTERNAL_PG_RESTORE_INCOMPLETE")
        self.assertTrue(any("DATABASE mega2 TO mega2_app" in sql for sql, _params in failing.executed))

        wrong = UnrelatedPg(database="postgres")
        with self.assertRaises(mg.MigrateError) as target:
            mg.return_external_pg_after_revoke(
                ManagedPg(initial), document, unrelated_db="unrelated", unrelated_pg=wrong,
            )
        self.assertEqual(target.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")

    def test_dl111_unrelated_database_b_is_required_distinct_and_on_the_same_instance(self):
        initial = {"mega2": ["mega2_app=c/postgres"], "views": ["=c/postgres"]}
        document = {"external_pg_lock_state": lock_state()}

        omitted = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as missing:
            mg.return_external_pg_after_revoke(omitted, document, maintenance_db="postgres")
        self.assertEqual(missing.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")
        self.assertEqual(omitted.queries, [])
        self.assertEqual(omitted.executed, [])

        with self.assertRaises(mg.MigrateError) as no_connection:
            mg.return_external_pg_after_revoke(
                ManagedPg(initial), document, maintenance_db="postgres", unrelated_db="unrelated",
            )
        self.assertEqual(no_connection.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")

        managed = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as overlap:
            mg.return_external_pg_after_revoke(
                managed, document, maintenance_db="postgres",
                unrelated_db="views", unrelated_pg=UnrelatedPg("views"),
            )
        self.assertEqual(overlap.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")
        self.assertEqual(managed.queries, [])
        self.assertEqual(managed.executed, [])

        maintenance = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as shared:
            mg.return_external_pg_after_revoke(
                maintenance, document, maintenance_db="postgres",
                unrelated_db="postgres", unrelated_pg=UnrelatedPg("postgres"),
            )
        self.assertEqual(shared.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")
        self.assertEqual(maintenance.queries, [])

        other_cluster = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as cluster:
            mg.return_external_pg_after_revoke(
                other_cluster, document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(instance="9999"),
            )
        self.assertEqual(cluster.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")
        self.assertEqual(other_cluster.executed, [])

        stale = UnrelatedPg(stale_after=1)
        with self.assertRaises(mg.MigrateError) as not_fresh:
            mg.return_external_pg_after_revoke(
                ManagedPg(initial), document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=stale,
            )
        self.assertEqual(not_fresh.exception.code, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED")
        self.assertGreaterEqual(stale.writes, 2)

    def test_dl111_acl_grant_options_are_privilege_specific_and_defaults_compare(self):
        self.assertEqual(mg._direct_connect_grant(["mega2_app=C*c/postgres"], "mega2_app"), (True, False))
        self.assertEqual(mg._direct_connect_grant(["mega2_app=C*c*/postgres"], "mega2_app"), (True, True))
        self.assertEqual(mg._direct_connect_grant(["mega2_app=T*c/postgres"], "mega2_app"), (True, False))
        self.assertEqual(mg._direct_connect_grant(["mega2_app=C*T*c*/postgres"], "mega2_app"), (True, True))
        self.assertEqual(mg._direct_connect_grant("{mega2_app=c/postgres}", "mega2_app"), (True, False))
        self.assertEqual(mg._direct_connect_grant(["=c*/postgres"], ""), (True, True))
        self.assertEqual(mg._direct_connect_grant(None, ""), (True, False))
        self.assertEqual(mg._direct_connect_grant(None, "mega2_app"), (False, False))
        self.assertEqual(mg.acl_role_privileges(["mega2_app=T/a", "mega2_app=c/b"], "mega2_app"), "Tc")
        self.assertIn("c", mg.acl_role_privileges('{"mega2-app"=c/b}', "mega2-app"))
        with self.assertRaises(mg.MigrateError) as unparsable:
            mg.parse_datacl(["not-an-acl-item"])
        self.assertEqual(unparsable.exception.code, "EXTERNAL_PG_ACL_UNSUPPORTED")

        optioned = lock_state()
        optioned["databases"]["mega2"]["orig_managed_db_acl"] = ["mega2_app=c*/postgres"]
        optioned["databases"]["views"]["orig_managed_db_acl"] = ["=c*/postgres"]
        optioned_pg = ManagedPg({"mega2": [], "views": []})
        mg.return_external_pg_after_revoke(
            optioned_pg, {"external_pg_lock_state": optioned}, maintenance_db="postgres",
            unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
        )
        emitted = [sql for sql, _params in optioned_pg.executed]
        self.assertIn("GRANT CONNECT ON DATABASE views TO PUBLIC WITH GRANT OPTION", emitted)
        self.assertIn("GRANT CONNECT ON DATABASE mega2 TO mega2_app WITH GRANT OPTION", emitted)
        self.assertEqual(optioned_pg.databases["views"], ["=c*/postgres"])
        self.assertEqual(optioned_pg.databases["mega2"], ["mega2_app=c*/postgres"])

        state = lock_state()
        state["databases"]["mega2"]["orig_managed_db_acl"] = None
        document = {"external_pg_lock_state": state}
        # A NULL (default) preimage frozen by `REVOKE CONNECT ... FROM PUBLIC`
        # reads back as PUBLIC TEMP plus the materialized owner entry.
        class OwnedPg(ManagedPg):
            OWNER = "own"

        def returned(live, roles=("mega2_app",)):
            session = OwnedPg({"mega2": live, "views": ["=c/own"]})
            result = mg.return_external_pg_after_revoke(
                session, dict(document, external_pg_lock_state=dict(state, roles=list(roles))),
                maintenance_db="postgres", unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
            self.assertEqual(result["restored"]["order"], ["views", "mega2"])
            return session

        # The default ACL is returned in full: PUBLIC holds CONNECT and TEMP again.
        null_preimage = returned(["=T/own", "own=CTc/own"])
        self.assertEqual(sorted(null_preimage.databases["mega2"]), ["=Tc/own", "own=CTc/own"])
        self.assertIsNone(mg.datacl_restore_mismatch(None, null_preimage.databases["mega2"]))
        # The database owner is a managed role: the freeze took its CONNECT, the return gives it back.
        owner = returned(["=T/own", "own=CT/own"], roles=("own",))
        self.assertEqual(
            {name: "".join(sorted(grants)) for name, grants in map(_split_acl_item, owner.databases["mega2"])},
            {"": "Tc", "own": "CTc"})
        self.assertIn(("GRANT CONNECT ON DATABASE mega2 TO own", ()), owner.executed)
        # A database the freeze never changed still has NULL and receives no statement.
        untouched = returned(None, roles=("own",))
        self.assertIsNone(untouched.databases["mega2"])
        self.assertFalse([sql for sql, _params in untouched.executed if " mega2 " in sql])

    def test_dl111_one_owner_aware_comparison_serves_every_reader(self):
        default = ["=Tc/own", "own=CTc/own"]
        same = (
            (None, None), (None, default), (default, None), (default, list(reversed(default))),
            (None, "{=Tc/own,own=CTc/own}"),
            (default + ["app=c*/own", "ro=c/app"], ["ro=c/app", "app=c*/own"] + default),
        )
        different = (
            (None, ["=Tc/own"]), (None, ["=Tc/own", "own=CT/own"]), (None, ["=T/own", "own=CTc/own"]),
            (None, ["=Tc/own", "own=C*T*c*/own"]), (None, default + ["rogue=c/own"]),
            (default, default + ["rogue=c/own"]), (["app=c/own"], ["app=c/own", "own=CTc/own"]),
            (default + ["app=c*/own"], default + ["app=c/own"]), (["app=c/own"], None),
        )
        for matches, pairs in ((True, same), (False, different)):
            for preimage, live in pairs:
                self.assertEqual(mg.datacl_restore_mismatch(preimage, live) is None, matches, (preimage, live))
                residue = mg.external_pg_preimage_residue(
                    ResiduePg(live), {"external_pg_lock_state": {"databases": {"m": {"orig_managed_db_acl": preimage}}}})
                self.assertEqual(residue["residue"], 0 if matches else 1, (preimage, live))
        self.assertEqual(mg.datacl_owner(["ro=c/app", "app=c*/own"]), "own")
        self.assertIsNone(mg.datacl_owner([]))

    def test_dl111_database_b_is_watched_while_each_statement_runs(self):
        document = {"external_pg_lock_state": lock_state()}
        initial = {"mega2": ["mega2_app=c/postgres"], "views": ["=c/postgres"]}

        class IndependentWriter(threading.Thread):
            """Another client of `B`: commits one row after another for the whole operation."""

            def __init__(self, unrelated):
                super().__init__(daemon=True)
                self.unrelated, self.committed, self.failed, self.done = unrelated, 0, 0, threading.Event()

            def run(self):
                while not self.done.wait(0.002):
                    if self.unrelated.down.is_set():
                        self.failed += 1
                    else:
                        self.committed += 1

        class SharedB(UnrelatedPg):
            def __init__(self):
                super().__init__()
                self.down = threading.Event()
                self.seen_down = threading.Event()

            def query(self, sql, params=()):
                if self.down.is_set():
                    self.seen_down.set()
                    raise mg.MigrateError("EXTERNAL_PG_UNREACHABLE", "B refused the connection")
                return super().query(sql, params)

        class BlockingPg(ManagedPg):
            """One statement blocks; `outage` closes B for that time only."""

            def __init__(self, unrelated, writer, outage):
                super().__init__(initial)
                self.unrelated, self.writer, self.outage, self.during = unrelated, writer, outage, []

            def execute(self, sql, params=()):
                if "DATABASE mega2 TO mega2_app" in sql:
                    before = self.writer.committed, self.unrelated.writes
                    if self.outage:
                        self.unrelated.down.set()
                        self.unrelated.seen_down.wait(5)
                        self.unrelated.down.clear()
                    else:
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline and (
                                self.unrelated.writes <= before[1] or self.writer.committed <= before[0]):
                            time.sleep(0.005)
                    self.during = [self.writer.committed - before[0], self.unrelated.writes - before[1]]
                return super().execute(sql, params)

        for outage in (False, True):
            unrelated = SharedB()
            writer = IndependentWriter(unrelated)
            writer.start()
            pg = BlockingPg(unrelated, writer, outage)
            try:
                with mock.patch.object(mg, "UNRELATED_WATCH_INTERVAL", 0.01):
                    if outage:
                        with self.assertRaises(mg.MigrateError) as caught:
                            mg.return_external_pg_after_revoke(
                                pg, document, unrelated_db="unrelated", unrelated_pg=unrelated)
                        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNREACHABLE")
                        self.assertIn("not continuously writable", caught.exception.message)
                    else:
                        result = mg.return_external_pg_after_revoke(
                            pg, document, unrelated_db="unrelated", unrelated_pg=unrelated)
                        self.assertEqual(len(set(result["unrelated_tokens"])), unrelated.writes)
                        self.assertGreater(min(pg.during), 0)
            finally:
                writer.done.set()
                writer.join()
            if not outage:
                self.assertEqual(writer.failed, 0)
            self.assertFalse([thread for thread in threading.enumerate() if thread.name == "mega2-unrelated-db"])
            # The managed databases are returned either way.
            self.assertEqual(pg.databases["mega2"], ["mega2_app=c/postgres"])

    def test_dl111_unexpected_grantee_is_refused(self):
        drifted = ManagedPg({"mega2": ["mega2_app=c/postgres"], "views": ["=c/postgres", "rogue=c/postgres"]})
        with self.assertRaises(mg.MigrateError) as rogue:
            mg.return_external_pg_after_revoke(
                drifted, {"external_pg_lock_state": lock_state()},
                maintenance_db="postgres", unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(rogue.exception.code, "EXTERNAL_PG_RESTORE_INCOMPLETE")
        self.assertIn("rogue", rogue.exception.message)

    def test_dl111_readback_and_probe_failures_still_verify_later_databases(self):
        initial = {"mega2": ["mega2_app=c/postgres"], "views": ["=c/postgres"]}
        document = {"external_pg_lock_state": lock_state()}

        readback = ManagedPg(initial, fail_readback="views")
        with self.assertRaises(mg.MigrateError) as broken:
            mg.return_external_pg_after_revoke(
                readback, document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(broken.exception.code, "EXTERNAL_PG_RESTORE_INCOMPLETE")
        self.assertIn("datacl readback failed", broken.exception.message)
        self.assertTrue(any("DATABASE mega2 TO mega2_app" in sql for sql, _params in readback.executed))

        both = ManagedPg(initial, fail_statement="DATABASE views FROM mega2_app", fail_readback="views")
        with self.assertRaises(mg.MigrateError) as double:
            mg.return_external_pg_after_revoke(
                both, document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(double.exception.code, "EXTERNAL_PG_RESTORE_INCOMPLETE")
        self.assertIn("datacl readback failed", double.exception.message)
        self.assertTrue(any("DATABASE mega2 TO mega2_app" in sql for sql, _params in both.executed))

        probe_error = UnrelatedPg(database="unrelated", stale_after=1)
        with self.assertRaises(mg.MigrateError) as probed:
            mg.return_external_pg_after_revoke(
                ManagedPg(initial), document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=probe_error,
            )
        self.assertEqual(probed.exception.code, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED")

        mid_loop = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as partial:
            mg.return_external_pg_after_revoke(
                mid_loop, document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(stale_after=2),
            )
        self.assertEqual(partial.exception.code, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED")
        self.assertEqual([sql for sql, _params in mid_loop.executed], [
            "GRANT CONNECT ON DATABASE views TO PUBLIC",
            "REVOKE CONNECT ON DATABASE views FROM mega2_app",
            "REVOKE CONNECT ON DATABASE mega2 FROM PUBLIC",
            "GRANT CONNECT ON DATABASE mega2 TO mega2_app",
        ])

        starved = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as thin:
            mg.return_external_pg_after_revoke(
                starved, document, maintenance_db="postgres",
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
                unrelated_probe_limit=2,
            )
        self.assertEqual(thin.exception.code, "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED")
        self.assertIn("are required", thin.exception.message)

    def test_dl111_lock_state_roles_and_autocommit_guards_refuse(self):
        initial = {"mega2": ["mega2_app=c/postgres"], "views": ["=c/postgres"]}
        document = {"external_pg_lock_state": lock_state()}

        with self.assertRaises(mg.MigrateError) as mismatch:
            mg.return_external_pg_after_revoke(
                ManagedPg(initial), document, managed_roles=["other_role"],
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(mismatch.exception.code, "EXTERNAL_PG_ROLES_MISSING")

        without_acl = lock_state()
        without_acl["databases"]["views"].pop("orig_managed_db_acl")
        no_acl = ManagedPg(initial)
        with self.assertRaises(mg.MigrateError) as missing:
            mg.return_external_pg_after_revoke(
                no_acl, {"external_pg_lock_state": without_acl},
                unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
            )
        self.assertEqual(missing.exception.code, "EXTERNAL_PG_LOCK_STATE")
        self.assertEqual(no_acl.queries, [])

        manual = ManagedPg(initial, autocommit=False)
        with self.assertRaises(mg.MigrateError) as autocommit:
            mg.restore_external_pg_preimages_continuing(
                manual, lock_state(), managed_roles=["mega2_app"], maintenance_db="postgres",
            )
        self.assertEqual(autocommit.exception.code, "EXTERNAL_PG_RESTORE_INCOMPLETE")
        self.assertEqual(manual.executed, [])

    def test_dl111_revoke_receipt_cli_is_open_post_127(self):
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
        self.assertTrue(mg.migrate_gate_state()["migrate unfreeze revoke-receipt"])
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        # The closed-gate mapping still holds when the gate is injected closed.
        closed = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            self.assertEqual(
                mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=io.StringIO(), err=closed), 2,
            )
        self.assertEqual(json.loads(closed.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
        self.assertNotIn("REVOKE_RECEIPT_REQUIRED", closed.getvalue())


def rollback_services_fixture(tx_id, *, rendered_digest="", retry=0, policy_overrides=None, project="mega2"):
    services = {}
    for name, image_id, running, policy in (
        ("mega2", "sha256:mega2-rollback", True, "unless-stopped"),
        ("megaui", "sha256:megaui-rollback", False, "no"),
    ):
        services[name] = {
            "service": name,
            "existed": True,
            "cid": "frozen-" + name,
            "image_ref": "mega2-" + name,
            "image_id": image_id,
            "repo_digests": ["registry/%s@sha256:aaa" % name],
            "rollback_tag": mg.freeze_rollback_tag(tx_id, name, project),
            "rendered_compose_sha256": rendered_digest,
            "was_running": running,
            "restart_policy": (policy_overrides or {}).get(name, policy),
            "max_retry_count": retry if name in (policy_overrides or {}) else 0,
        }
    return services


class RollbackDocker:
    """Compose creates project-scoped ids; a bare service name is a different stale container.

    The fake honours `--no-start`: a rebuild without it leaves the created
    container running, which is exactly what AC4 forbids.
    """

    def __init__(self, services, *, project="mega2", missing_images=(), image_overrides=None,
                 rendered_compose=None, drop_runtime=(), fail_tag=(), fail_start=(),
                 fail_compose=(), ps_extra=(), swap_staged_after=None, on_call=None,
                 ignore_update=False, rogue_latest_on=None):
        self.services = services
        self.project = project
        self.missing_images = set(missing_images)
        self.image_overrides = dict(image_overrides or {})
        self.rendered_compose = None if rendered_compose is None else str(rendered_compose)
        self.drop_runtime = set(drop_runtime)
        self.fail_tag = set(fail_tag)
        self.fail_start = set(fail_start)
        self.fail_compose = set(fail_compose)
        self.ps_extra = set(ps_extra)
        self.swap_staged_after = swap_staged_after
        self.on_call = on_call
        self.ignore_update = bool(ignore_update)
        self.rogue_latest_on = rogue_latest_on
        self.calls = []
        self.tags = {}
        self.started = []
        self.compose_argvs = []
        self.consumed = []
        self.containers = {}
        self.created = {}
        for name, snapshot in services.items():
            stale = "stale-" + name
            self.containers[stale] = self._container(
                stale, snapshot["image_id"], frozen_runtime(name), policy=snapshot["restart_policy"],
            )
            self.containers[name] = self.containers[stale]
            self.containers[snapshot["cid"]] = self._container(
                snapshot["cid"], snapshot["image_id"], frozen_runtime(name),
                policy=snapshot["restart_policy"],
            )

    @staticmethod
    def _container(cid, image, runtime, *, running=False, policy="no", retries=0):
        return {
            "Id": cid,
            "Image": image,
            "Config": {
                "Env": list(runtime["env"]),
                "Cmd": list(runtime["cmd"]),
                "Entrypoint": list(runtime["entrypoint"]),
            },
            "HostConfig": {
                "NetworkMode": runtime["network_mode"],
                "Binds": ["%s:%s" % (source, target) for source, target in runtime["mounts"]],
                "RestartPolicy": {"Name": policy, "MaximumRetryCount": retries},
            },
            "Mounts": [{"Source": source, "Destination": target} for source, target in runtime["mounts"]],
            "State": {"Running": running},
        }

    def run(self, argv):
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if self.on_call is not None:
            self.on_call(argv)
        if argv[:2] == ["image", "inspect"]:
            image = argv[2]
            if image in self.missing_images:
                return 1, "", "Error: No such image: %s" % image
            return 0, json.dumps([{"Id": image}]), ""
        if argv and argv[0] == "tag":
            if argv[2] in self.fail_tag:
                return 1, "", "tag failed for %s" % argv[2]
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if argv and argv[0] == "rmi":
            self.tags.pop(argv[1], None)
            return 0, "", ""
        if argv and argv[0] == "inspect" and "--format" in argv:
            tag = argv[-1]
            if tag in self.tags:
                return 0, self.tags[tag] + "\n", ""
            return 1, "", "no such image"
        if argv and argv[0] == "compose" and "up" in argv:
            return self._compose_up(argv)
        if argv and argv[0] == "compose" and "ps" in argv:
            name = argv[-1]
            cid = self.created.get(name)
            if cid is None:
                return 0, "", ""
            ids = [cid] + (["%s-extra" % cid] if name in self.ps_extra else [])
            return 0, "\n".join(ids) + "\n", ""
        if argv and argv[0] == "inspect":
            target = argv[1]
            payload = self.containers.get(target)
            if isinstance(payload, dict):
                return 0, json.dumps([payload]), ""
            return 1, "", "no such container"
        if argv and argv[0] == "update":
            target = argv[-1]
            value = argv[1].split("=", 1)[1]
            if self.ignore_update:
                return 0, "", ""
            name, _, count = value.partition(":")
            self.containers[target]["HostConfig"]["RestartPolicy"] = {
                "Name": name, "MaximumRetryCount": int(count or 0),
            }
            return 0, "", ""
        if argv and argv[0] == "start":
            target = argv[1]
            if target in self.fail_start:
                return 1, "", "start failed for %s" % target
            self.started.append(target)
            self.containers[target]["State"]["Running"] = True
            return 0, "", ""
        return 0, "", ""

    def _compose_up(self, argv):
        self.compose_argvs.append(list(argv))
        name = argv[-1]
        if name in self.fail_compose:
            return 1, "", "compose up failed for %s" % name
        files = [argv[index + 1] for index, part in enumerate(argv) if part == "-f"]
        image = None
        for path in files:
            parsed = mg.parse_rollback_compose_services(Path(path).read_text(encoding="utf-8"))
            if name in parsed and parsed[name].get("image"):
                image = parsed[name]["image"]
        self.consumed.append((name, files[-1], Path(files[-1]).read_bytes()))
        if name in self.image_overrides:
            image = self.image_overrides[name]
        elif image == self.services[name]["rollback_tag"]:
            image = self.services[name]["image_id"]
        has_rendered = self.rendered_compose is not None and self.rendered_compose in files
        runtime = frozen_runtime(name) if has_rendered else stripped_runtime()
        if name in self.drop_runtime:
            runtime = stripped_runtime()
        cid = "%s-%s-1" % (self.project, name)
        running = "--no-start" not in argv
        self.containers[cid] = self._container(cid, image, runtime, running=running)
        self.created[name] = cid
        if self.rogue_latest_on == name:
            self.calls.append(["tag", str(image), "mega2-%s:latest" % name])
        if self.swap_staged_after == name:
            Path(files[-1]).write_text("services:\n  %s:\n    image: %s\n" % (name, image or "x"), encoding="utf-8")
        return 0, "", ""


class D148RevokeRebuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.authority = self.root / "authority"
        self.authority.mkdir(mode=0o700)
        self.tx_id = "tx-148"
        self.rendered = self.root / "rendered-compose.yml"
        self.rendered.write_text(
            "name: mega2\nservices:\n  mega2:\n    image: mega2:latest\n"
            "    volumes:\n      - /srv/mega2/mega2:/data\n"
            "  megaui:\n    image: megaui:latest\n    volumes:\n      - /srv/mega2/megaui:/data\n",
            encoding="utf-8",
        )
        self.rendered_digest = hashlib.sha256(self.rendered.read_bytes()).hexdigest()
        self.services = rollback_services_fixture(self.tx_id, rendered_digest=self.rendered_digest)
        self.compose_path = mg.write_freeze_rollback_compose(self.authority, self.services, self.tx_id)

    def rebuild(self, docker, services=None, **kwargs):
        document = {"services": services or self.services}
        return mg.rebuild_services_after_revoke(
            docker, self.authority, document, self.tx_id, project=kwargs.pop("project", "mega2"),
            rendered_compose=kwargs.pop("rendered_compose", self.rendered),
            **kwargs
        )

    def test_dl148_rebuild_verifies_image_runtime_starts_only_was_running_and_refreshes_pins(self):
        docker = RollbackDocker(self.services, rendered_compose=self.rendered)
        result = self.rebuild(docker)
        self.assertEqual(sorted(result["rebuilt"]), ["mega2", "megaui"])
        self.assertEqual(result["started"], ["mega2"])
        self.assertEqual(result["left_stopped"], ["megaui"])
        self.assertEqual(docker.started, ["mega2-mega2-1"])
        self.assertEqual(docker.containers["mega2-mega2-1"]["Image"], "sha256:mega2-rollback")
        self.assertEqual(docker.containers["mega2-megaui-1"]["Image"], "sha256:megaui-rollback")
        self.assertFalse(docker.containers["stale-mega2"]["State"]["Running"])
        self.assertFalse(docker.containers["mega2-megaui-1"]["State"]["Running"])
        self.assertTrue(docker.containers["mega2-mega2-1"]["State"]["Running"])
        self.assertEqual(
            docker.containers["mega2-mega2-1"]["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped",
        )
        self.assertEqual(
            docker.containers["mega2-megaui-1"]["HostConfig"]["RestartPolicy"]["Name"], "no",
        )
        self.assertEqual(sorted(docker.tags), [
            "mega2-active/mega2/mega2:current", "mega2-active/mega2/megaui:current",
        ])
        self.assertEqual(docker.tags["mega2-active/mega2/mega2:current"], "sha256:mega2-rollback")
        self.assertEqual(docker.tags["mega2-active/mega2/megaui:current"], "sha256:megaui-rollback")
        self.assertEqual(result["verified"]["mega2"]["container_id"], "mega2-mega2-1")
        self.assertEqual(result["restart_policies"]["mega2"], "unless-stopped")
        override = Path(result["override"]["path"])
        self.assertEqual(stat.S_IMODE(os.stat(override).st_mode), 0o600)
        text = override.read_text(encoding="utf-8")
        # The override pins mega2 either by the recorded image id or by the
        # dedicated active tag that was just pointed at that id; both resolve
        # to exactly the rollback image and never to a floating tag.
        pinned = mg.parse_rollback_compose_services(text)["mega2"]["image"]
        self.assertEqual(docker.tags.get(pinned, pinned), "sha256:mega2-rollback")
        self.assertIn("pull_policy: never", text)
        self.assertNotIn(":latest", text)
        self.assertGreater(result["latest"]["calls"], 0)
        self.assertFalse(any(":latest" in part for call in docker.calls for part in call))
        self.assertEqual(result["compose_files"][0], str(self.rendered))
        self.assertEqual(result["compose_files"][-1], str(self.authority / result["staged_compose"]))
        for argv in docker.compose_argvs:
            self.assertIn("up", argv)
            self.assertIn("--no-start", argv)
            self.assertIn("--no-deps", argv)
            files = [argv[index + 1] for index, part in enumerate(argv) if part == "-f"]
            self.assertEqual(files[0], str(self.rendered))
            self.assertEqual(files[-1], str(self.authority / result["staged_compose"]))
        staged_bytes = (self.authority / result["staged_compose"]).read_bytes()
        for name, path, consumed in docker.consumed:
            self.assertEqual(path, str(self.authority / result["staged_compose"]))
            self.assertEqual(consumed, staged_bytes)

    def test_dl148_rebuild_requires_the_rendered_compose_and_its_freeze_digest(self):
        missing = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as absent:
            self.rebuild(missing, rendered_compose=None)
        self.assertEqual(absent.exception.code, "ROLLBACK_RENDERED_COMPOSE_MISSING")
        self.assertIn("is required", absent.exception.message)
        self.assertEqual(missing.calls, [])

        drifted = RollbackDocker(self.services, rendered_compose=self.rendered)
        bad = rollback_services_fixture(self.tx_id, rendered_digest="0" * 64)
        with self.assertRaises(mg.MigrateError) as digest:
            self.rebuild(drifted, services=bad)
        self.assertEqual(digest.exception.code, "ROLLBACK_RENDERED_COMPOSE_DRIFT")
        self.assertEqual(drifted.calls, [])

        self.rendered.write_text("name: mega2\nservices:\n  mega2:\n    image: mega2:other\n", encoding="utf-8")
        swapped = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as changed:
            self.rebuild(swapped)
        self.assertEqual(changed.exception.code, "ROLLBACK_RENDERED_COMPOSE_DRIFT")
        self.assertEqual(swapped.calls, [])

    def test_dl148_rebuild_refuses_a_runtime_that_lost_its_data_mount(self):
        docker = RollbackDocker(self.services, rendered_compose=self.rendered, drop_runtime={"mega2"})
        with self.assertRaises(mg.MigrateError) as drift:
            self.rebuild(docker)
        self.assertEqual(drift.exception.code, "ROLLBACK_RUNTIME_DRIFT")
        self.assertIn("after the rebuild", drift.exception.message)
        self.assertEqual(docker.started, [])
        self.assertFalse(docker.containers["mega2-mega2-1"]["State"]["Running"])

    def test_dl148_missing_image_and_service_set_refuse_before_rebuild(self):
        docker = RollbackDocker(
            self.services, rendered_compose=self.rendered, missing_images={"sha256:megaui-rollback"},
        )
        with self.assertRaises(mg.MigrateError) as missing:
            self.rebuild(docker)
        self.assertEqual(missing.exception.code, "ROLLBACK_IMAGE_MISSING")
        self.assertFalse(any(call and call[0] == "compose" for call in docker.calls))
        self.assertEqual(docker.started, [])

        self.compose_path.write_text(
            "services:\n  megaui:\n    image: %s\n    pull_policy: never\n"
            % self.services["megaui"]["rollback_tag"],
            encoding="utf-8",
        )
        omitted = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as partial:
            self.rebuild(omitted)
        self.assertEqual(partial.exception.code, "ROLLBACK_SERVICE_SET")
        self.assertEqual(omitted.calls, [])

        self.compose_path.write_text("services:\n", encoding="utf-8")
        empty = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as blank:
            self.rebuild(empty)
        self.assertEqual(blank.exception.code, "ROLLBACK_SERVICE_SET")
        self.assertEqual(empty.started, [])

    def test_dl148_pull_policy_drift_and_symlinked_rollback_compose_are_refused(self):
        self.compose_path.write_text(
            self.compose_path.read_text(encoding="utf-8").replace("pull_policy: never", "pull_policy: always"),
            encoding="utf-8",
        )
        drifted = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as policy:
            self.rebuild(drifted)
        self.assertEqual(policy.exception.code, "ROLLBACK_PULL_POLICY")
        self.assertEqual(drifted.calls, [])

        real = self.root / "real-rollback.yml"
        mg.write_freeze_rollback_compose(self.root, self.services, self.tx_id)
        real.write_text((self.root / ("rollback-compose-%s.yml" % self.tx_id)).read_text(encoding="utf-8"), encoding="utf-8")
        self.compose_path.unlink()
        self.compose_path.symlink_to(real)
        linked = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as symlink:
            self.rebuild(linked)
        self.assertEqual(symlink.exception.code, "ROLLBACK_COMPOSE_MISSING")
        self.assertEqual(linked.calls, [])

    def test_dl148_staged_rollback_compose_swap_is_detected_before_compose_consumes_it(self):
        docker = RollbackDocker(
            self.services, rendered_compose=self.rendered, swap_staged_after="mega2",
        )
        with self.assertRaises(mg.MigrateError) as swapped:
            self.rebuild(docker)
        self.assertEqual(swapped.exception.code, "ROLLBACK_COMPOSE_MISSING")
        self.assertEqual(docker.started, [])
        self.assertEqual([name for name, _path, _bytes in docker.consumed], ["mega2"])

    def test_dl148_image_drift_unqualified_tag_and_non_boolean_restart_are_refused(self):
        drifted = RollbackDocker(
            self.services, rendered_compose=self.rendered, image_overrides={"mega2": "sha256:other"},
        )
        with self.assertRaises(mg.MigrateError) as drift:
            self.rebuild(drifted)
        self.assertEqual(drift.exception.code, "ROLLBACK_IMAGE_DRIFT")
        self.assertEqual(drifted.started, [])

        self.compose_path.write_text(
            "services:\n  mega2:\n    image: registry/team/mega2\n    pull_policy: never\n"
            "  megaui:\n    image: %s\n    pull_policy: never\n" % self.services["megaui"]["rollback_tag"],
            encoding="utf-8",
        )
        unqualified = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as floating:
            self.rebuild(unqualified)
        self.assertEqual(floating.exception.code, "SHARED_LATEST_MUTATION")
        self.assertFalse(any(call[:1] == ["tag"] for call in unqualified.calls))

        class LatestClient:
            def run(self, argv):
                return 0, "", ""

        with self.assertRaises(mg.MigrateError) as latest:
            mg.guarded_revoke_docker_run(LatestClient(), ["tag", "sha256:x", "mega2:latest"])
        self.assertEqual(latest.exception.code, "SHARED_LATEST_MUTATION")
        with self.assertRaises(mg.MigrateError) as bare:
            mg.guarded_revoke_docker_run(LatestClient(), ["tag", "sha256:x", "registry/team/mega2"])
        self.assertEqual(bare.exception.code, "SHARED_LATEST_MUTATION")

        mg.write_freeze_rollback_compose(self.authority, self.services, self.tx_id)
        bad = rollback_services_fixture(self.tx_id, rendered_digest=self.rendered_digest)
        bad["megaui"]["was_running"] = "false"
        flagged = RollbackDocker(bad, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as flag:
            self.rebuild(flagged, services=bad)
        self.assertEqual(flag.exception.code, "ROLLBACK_SERVICE_SET")
        self.assertEqual(flagged.calls, [])

    def test_dl148_missing_rollback_compose_and_unsafe_tx_id_are_refused(self):
        docker = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.rebuild_services_after_revoke(
                docker, self.authority, {"services": self.services}, "missing-tx",
                rendered_compose=self.rendered,
            )
        self.assertEqual(caught.exception.code, "ROLLBACK_COMPOSE_MISSING")
        self.assertEqual(docker.calls, [])

        unsafe = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as traversal:
            mg.rebuild_services_after_revoke(
                unsafe, self.authority, {"services": self.services}, "../evil",
                rendered_compose=self.rendered,
            )
        self.assertEqual(traversal.exception.code, "ROLLBACK_COMPOSE_MISSING")
        self.assertEqual(unsafe.calls, [])

        (self.authority / "rollback-compose-x").mkdir()
        (self.authority / "tx-148.yml").write_text(
            self.compose_path.read_text(encoding="utf-8"), encoding="utf-8",
        )
        sneaky = RollbackDocker(self.services, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as unsafe_name:
            mg.rebuild_services_after_revoke(
                sneaky, self.authority, {"services": self.services}, "x/../tx-148",
                rendered_compose=self.rendered,
            )
        self.assertEqual(unsafe_name.exception.code, "ROLLBACK_COMPOSE_MISSING")
        self.assertIn("not a safe name", unsafe_name.exception.message)
        self.assertEqual(sneaky.calls, [])

    def test_dl148_restart_readback_override_mode_and_shared_latest_guard(self):
        silent = RollbackDocker(self.services, rendered_compose=self.rendered, ignore_update=True)
        with self.assertRaises(mg.MigrateError) as readback:
            self.rebuild(silent)
        self.assertEqual(readback.exception.code, "UNFREEZE_RESTART_FAILED")
        self.assertIn("read back as", readback.exception.message)
        self.assertEqual(silent.started, [])

        loose = RollbackDocker(self.services, rendered_compose=self.rendered)
        original = mg.br.write_pinned_images_override
        try:
            def world_readable(authority_root, image_ids, *, project="mega2"):
                path = Path(authority_root) / "pinned-images-override.yml"
                lines = ["services:"]
                for service, image_id in sorted(image_ids.items()):
                    lines.append("  %s:" % service)
                    lines.append("    image: %s" % image_id)
                    lines.append("    pull_policy: never")
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.chmod(path, 0o644)
                return {"path": str(path), "pull_policy": "never", "services": sorted(image_ids)}

            mg.br.write_pinned_images_override = world_readable
            with self.assertRaises(mg.MigrateError) as mode:
                self.rebuild(loose)
        finally:
            mg.br.write_pinned_images_override = original
        self.assertEqual(mode.exception.code, "ROLLBACK_OVERRIDE_MODE")
        self.assertEqual(loose.started, [])

        rogue = RollbackDocker(self.services, rendered_compose=self.rendered, rogue_latest_on="mega2")
        with self.assertRaises(mg.MigrateError) as latest:
            self.rebuild(rogue)
        self.assertEqual(latest.exception.code, "SHARED_LATEST_MUTATION")

    def test_dl148_bounded_restart_policy_is_validated_restored_and_read_back(self):
        bounded = rollback_services_fixture(
            self.tx_id, rendered_digest=self.rendered_digest, retry=3,
            policy_overrides={"mega2": "on-failure"},
        )
        docker = RollbackDocker(bounded, rendered_compose=self.rendered)
        result = self.rebuild(docker, services=bounded)
        self.assertEqual(result["restart_policies"]["mega2"], "on-failure:3")
        self.assertEqual(
            docker.containers["mega2-mega2-1"]["HostConfig"]["RestartPolicy"],
            {"Name": "on-failure", "MaximumRetryCount": 3},
        )

        invalid = rollback_services_fixture(
            self.tx_id, rendered_digest=self.rendered_digest, retry=3,
            policy_overrides={"mega2": "unless-stopped"},
        )
        refused = RollbackDocker(invalid, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as unbounded:
            self.rebuild(refused, services=invalid)
        self.assertEqual(unbounded.exception.code, "UNFREEZE_RESTART_FAILED")
        self.assertEqual(refused.calls, [])

        blank = rollback_services_fixture(self.tx_id, rendered_digest=self.rendered_digest)
        blank["megaui"]["restart_policy"] = ""
        empty = RollbackDocker(blank, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as policy:
            self.rebuild(empty, services=blank)
        self.assertEqual(policy.exception.code, "UNFREEZE_RESTART_FAILED")
        self.assertEqual(empty.calls, [])

        counted = rollback_services_fixture(self.tx_id, rendered_digest=self.rendered_digest)
        counted["megaui"]["max_retry_count"] = -1
        negative = RollbackDocker(counted, rendered_compose=self.rendered)
        with self.assertRaises(mg.MigrateError) as bad_count:
            self.rebuild(negative, services=counted)
        self.assertEqual(bad_count.exception.code, "UNFREEZE_RESTART_FAILED")
        self.assertEqual(negative.calls, [])

    def test_dl148_compose_container_count_start_failure_and_tag_recreation(self):
        duplicated = RollbackDocker(self.services, rendered_compose=self.rendered, ps_extra={"mega2"})
        with self.assertRaises(mg.MigrateError) as count:
            self.rebuild(duplicated)
        self.assertEqual(count.exception.code, "ROLLBACK_IMAGE_INSPECT_FAILED")
        self.assertEqual(duplicated.started, [])

        failed_compose = RollbackDocker(
            self.services, rendered_compose=self.rendered, fail_compose={"megaui"},
        )
        with self.assertRaises(mg.MigrateError) as compose:
            self.rebuild(failed_compose)
        self.assertEqual(compose.exception.code, "ROLLBACK_REBUILD_FAILED")
        self.assertEqual(failed_compose.started, [])

        failed_start = RollbackDocker(
            self.services, rendered_compose=self.rendered, fail_start={"mega2-mega2-1"},
        )
        with self.assertRaises(mg.MigrateError) as start:
            self.rebuild(failed_start)
        self.assertEqual(start.exception.code, "UNFREEZE_RESTART_FAILED")

        missing_tag = RollbackDocker(
            self.services, rendered_compose=self.rendered,
            missing_images={self.services["mega2"]["rollback_tag"]},
        )
        result = self.rebuild(missing_tag)
        self.assertEqual(result["rebuilt"], ["mega2", "megaui"])
        self.assertTrue(any(
            call[:1] == ["tag"] and call[2] == self.services["mega2"]["rollback_tag"]
            for call in missing_tag.calls
        ))

    def test_dl148_project_name_reaches_compose_and_the_current_tag(self):
        self.services = rollback_services_fixture(
            self.tx_id, rendered_digest=self.rendered_digest, project="custom")
        mg.write_freeze_rollback_compose(self.authority, self.services, self.tx_id)
        docker = RollbackDocker(self.services, project="custom", rendered_compose=self.rendered)
        result = self.rebuild(docker, project="custom")
        self.assertEqual(sorted(docker.tags), [
            "mega2-active/custom/mega2:current", "mega2-active/custom/megaui:current",
        ])
        self.assertEqual(result["container_ids"]["mega2"], "custom-mega2-1")
        for argv in docker.compose_argvs:
            self.assertEqual(argv[argv.index("-p") + 1], "custom")

    def test_dl148_pin_publication_completes_before_start_and_rolls_back_on_failure(self):
        docker = RollbackDocker(
            self.services, rendered_compose=self.rendered,
            fail_tag={"mega2-active/mega2/megaui:current"},
        )
        docker.tags["mega2-active/mega2/mega2:current"] = "sha256:previous-mega2"
        with self.assertRaises(mg.MigrateError) as second:
            self.rebuild(docker)
        self.assertEqual(second.exception.code, "ACTIVE_TAG_FAILED")
        self.assertEqual(docker.started, [])
        self.assertEqual(docker.tags["mega2-active/mega2/mega2:current"], "sha256:previous-mega2")
        self.assertFalse((self.authority / "pinned-images-override.yml").exists())

        broken = RollbackDocker(self.services, rendered_compose=self.rendered)
        original = mg.br.write_pinned_images_override
        previous_override = self.authority / "pinned-images-override.yml"
        previous_override.write_text("services: {}\n", encoding="utf-8")
        previous_bytes = previous_override.read_bytes()
        try:
            def failing(*args, **kwargs):
                raise OSError("override write refused")

            mg.br.write_pinned_images_override = failing
            with self.assertRaises(OSError):
                self.rebuild(broken)
        finally:
            mg.br.write_pinned_images_override = original
        self.assertEqual(broken.started, [])
        self.assertEqual(previous_override.read_bytes(), previous_bytes)
        self.assertEqual(broken.tags, {})

    def test_dl148_revoke_receipt_cli_is_open_post_127(self):
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
        self.assertTrue(mg.migrate_gate_state()["migrate unfreeze revoke-receipt"])
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        # The closed-gate mapping still holds when the gate is injected closed.
        closed = io.StringIO()
        with mock.patch.object(mg, "MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False):
            self.assertEqual(
                mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=io.StringIO(), err=closed), 2,
            )
        self.assertEqual(json.loads(closed.getvalue())["error"]["code"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
        self.assertNotIn("REVOKE_RECEIPT_REQUIRED", closed.getvalue())


def mst2_identity_answer(sql, params, database, *, oid=16391, system_id="7300000000000000001", triggers=1):
    """Catalog answers of one database that carries the real mst2 metadata family."""
    if sql == br.PG_CONTROL_SQL:
        return [{"system_identifier": system_id}]
    if sql == br.PG_CURRENT_DATABASE_SQL:
        return [{"datname": database}]
    if sql == br.PG_DATABASE_OID_SQL:
        return [{"oid": oid}] if params == (database,) else []
    if sql == br.PG_RELATION_SCHEMA_SQL:
        return [{"schema_name": {"mst2_metadata_namespace": "public",
                                 "mst2_metadata_family_identity": "mst2_meta"}[params[0]]}]
    if sql == br.PG_NAMESPACE_SQL % '"public"':
        return [{"database_name": database, "database_oid": oid, "core_schema_oid": 2200, "storage_uuid": "s-1",
                 "metadata_schema": "mst2_meta", "graph_domain": "qualified-v1", "namespace_uuid": "n-1"}]
    if sql == br.PG_FAMILY_SQL % '"mst2_meta"':
        return [{"namespace_uuid": "n-1", "storage_uuid": "s-1", "core_schema_oid": 2200, "metadata_schema_oid": 9}]
    if sql == mg.QUALIFIED_FAMILY_TRIGGER_SQL:
        return [{"triggers": triggers}] if params == (
            "mst2_metadata_family_identity", "mst2_metadata_identity_immutable") else [{"triggers": 0}]
    return None


class Mst2IdentityPg:
    """An instance whose managed databases carry the mst2 metadata family."""

    def __init__(self, database="postgres", *, system_identifier="7300000000000000001", triggers=1, queries=None):
        self.database = database
        self.system_identifier = system_identifier
        self.triggers = triggers
        self.queries = [] if queries is None else queries

    def for_database(self, database):
        return Mst2IdentityPg(database, system_identifier=self.system_identifier,
                              triggers=self.triggers, queries=self.queries)

    def query(self, sql, params=()):
        self.queries.append((self.database, sql, tuple(params)))
        answer = mst2_identity_answer(sql, tuple(params), self.database,
                                      system_id=self.system_identifier, triggers=self.triggers)
        if answer is None:
            raise AssertionError("unexpected identity SQL: %s" % sql)
        return answer


def completed_dumps(root, databases):
    """The dump record a finished Phase 1 hands to the seal."""
    dumps = []
    for database in databases:
        path = Path(str(root)) / ("%s.dump" % database)
        path.write_bytes(b"PGDMP-custom-format")
        dumps.append({"database": database, "dump": str(path)})
    return {"dumps": dumps}
