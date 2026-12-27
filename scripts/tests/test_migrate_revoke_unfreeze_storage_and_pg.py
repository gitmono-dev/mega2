"""Wave 5D Part 2: DL-111 revoke unfreeze storage restore and PG return."""
import io
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import migrator as mg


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


class ManagedPg:
    """Managed-database session: drain, ACL writes, and datacl readback.

    The model keeps the owner entry, every privilege letter and the
    privilege-specific grant options that a real `pg_database.datacl` carries.
    """

    OWNER = "postgres"

    def __init__(self, databases, *, terminate=True, fail_statement=None, remaining=(),
                 remaining_sequence=None, fail_readback=None, instance="7001",
                 autocommit=True, materialize_owner=False):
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
        self.materialize_owner = bool(materialize_owner)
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
            acl = ["%s=C*T*c*/%s" % (self.OWNER, self.OWNER), "=c/%s" % self.OWNER]
        entries = {}
        order = []
        for item in acl:
            name, grants = _split_acl_item(item)
            entries[name] = dict(grants)
            if name not in order:
                order.append(name)
        if self.materialize_owner and self.OWNER not in entries:
            entries[self.OWNER] = dict(mg.OWNER_DEFAULT_GRANTS)
            order.insert(0, self.OWNER)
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

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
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


class IdentityPg:
    """Read-only session answering the physical identity catalog queries."""

    def __init__(self, system_identifier="7001"):
        self.system_identifier = system_identifier
        self.queries = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "binding_triggers" in sql:
            return [{
                "datname": params[0],
                "oid": 16384,
                "system_identifier": self.system_identifier,
                "binding_triggers": 1,
                "metadata_namespaces": 1,
            }]
        if "pg_control_system" in sql:
            return [{"system_identifier": self.system_identifier}]
        return []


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
            authority.mkdir()
            frozen, src = write_group(tmp, "one", [".mega2-owner-mega2"])
            payload = frozen / "data.txt"
            os.chmod(payload, 0o644)
            original = stat.S_IMODE(os.lstat(payload).st_mode)
            renamed = [{"src": str(src), "frozen": str(frozen), "owner_markers": [".mega2-owner-mega2"]}]
            identity = str(Path(tmp) / "pg-physical-identity.json")

            with self.assertRaises(mg.MigrateError) as required:
                mg.export_identity_and_seal(
                    pg=IdentityPg(), managed_dbs=["mega2"], renamed=renamed, identity_path=identity,
                )
            self.assertEqual(required.exception.code, "FREEZE_STATE_MODES")

            def refusing_chmod(path, mode):
                raise OSError("chmod refused")

            with self.assertRaises(OSError):
                mg.export_identity_and_seal(
                    pg=IdentityPg(), managed_dbs=["mega2"], renamed=renamed, identity_path=identity,
                    chmod=refusing_chmod, freeze_document=freeze_document(),
                    authority_root=str(authority),
                )
            persisted = mg.read_pre_freeze_state(str(authority))
            self.assertEqual(persisted["sealed_modes"][str(frozen)]["data.txt"], original)
            self.assertEqual(stat.S_IMODE(os.lstat(payload).st_mode), original)

            os.chmod(payload, 0o444)
            result = mg.export_identity_and_seal(
                pg=IdentityPg(), managed_dbs=["mega2"], renamed=renamed, identity_path=identity,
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
            ["mega2_app=c/postgres"], pg.databases["mega2"], ["mega2_app"],
        ))
        self.assertGreaterEqual(len(result["unrelated_samples"]), 4)
        self.assertTrue(all(sample["write"] for sample in result["unrelated_samples"]))
        self.assertEqual(len(set(result["unrelated_tokens"])), len(result["unrelated_samples"]))
        self.assertTrue(any("INSERT INTO mega2_freeze_live" in sql for sql, _params in unrelated.executed))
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
        null_preimage = ManagedPg({"mega2": [], "views": ["=c/postgres"]})
        result = mg.return_external_pg_after_revoke(
            null_preimage, document, maintenance_db="postgres",
            unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
        )
        self.assertEqual(result["restored"]["order"], ["views", "mega2"])
        self.assertEqual(null_preimage.databases["mega2"], ["=c/postgres"])

        materialized = ManagedPg({"mega2": None, "views": ["=c/postgres"]}, materialize_owner=True)
        mg.return_external_pg_after_revoke(
            materialized, document, maintenance_db="postgres",
            unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
        )
        self.assertIn("postgres=C*T*c*/postgres", materialized.databases["mega2"])

        explicit_public = lock_state()
        explicit_public["databases"]["views"]["orig_managed_db_acl"] = ["=c/postgres"]
        owner_materialized = ManagedPg(
            {"mega2": ["mega2_app=c/postgres"], "views": ["=c/postgres"]}, materialize_owner=True,
        )
        mg.return_external_pg_after_revoke(
            owner_materialized, {"external_pg_lock_state": explicit_public},
            maintenance_db="postgres", unrelated_db="unrelated", unrelated_pg=UnrelatedPg(),
        )
        self.assertIn("postgres=C*T*c*/postgres", owner_materialized.databases["views"])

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

    def test_dl111_revoke_receipt_cli_stays_closed(self):
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, False)
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        self.assertNotIn("REVOKE_RECEIPT_REQUIRED", err.getvalue())
