"""Wave 5D Part 2: DL-94 revoke_unfreezing roll-forward and CLI unlock."""
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import app
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from deploy_local.py import updater as upd


def setUpModule():
    """No test may resolve, let alone unfreeze, a real deployment of this machine."""
    deploy = tempfile.mkdtemp()
    unittest.addModuleCleanup(shutil.rmtree, deploy, True)
    patcher = mock.patch.dict(os.environ, {"MEGA2_DEPLOY_DIR": deploy})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def secret_94():
    return {"target_id": "target-001", "target_challenge": "challenge-abc", "revoke_secret": "s3cret-94"}


def commit_94(secret):
    return mg.derive_revoke_commit(secret["target_id"], secret["target_challenge"], secret["revoke_secret"])


def receipt_94(**overrides):
    secret = secret_94()
    receipt = dict(secret)
    receipt["revoke_commit"] = commit_94(secret)
    receipt.update(overrides)
    return receipt


# DL-148: the revoke rebuild needs the rendered deployment compose whose bytes match the
# single freeze-time `rendered_compose_sha256` every existed service records.
RENDERED_COMPOSE_NAME_94 = "deploy-local.compose.yml"
RENDERED_COMPOSE_94 = (
    "name: mega2\nservices:\n"
    "  mega2:\n    image: mega2:latest\n    volumes:\n      - /srv/mega2/mega2:/data\n"
    "  megaui:\n    image: megaui:latest\n    volumes:\n      - /srv/mega2/megaui:/data\n"
)
# Managed and unrelated sessions live on one PostgreSQL cluster.
PG_SYSTEM_IDENTIFIER_94 = "7000000000000000094"
RENDERED_COMPOSE_SHA256_94 = hashlib.sha256(RENDERED_COMPOSE_94.encode("utf-8")).hexdigest()


def write_rendered_compose_94(authority):
    path = Path(authority) / RENDERED_COMPOSE_NAME_94
    path.write_text(RENDERED_COMPOSE_94, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def frozen_runtime_94(name):
    """The freeze-time runtime of one service container (what the rendered compose yields)."""
    return {
        "env": ["MEGA2_SERVICE=%s" % name, "PATH=/usr/bin"],
        "cmd": ["/bin/%s" % name, "--serve"],
        "entrypoint": ["/entrypoint.sh"],
        "mounts": [["/srv/mega2/%s" % name, "/data"]],
        "network_mode": "host",
    }


def stripped_runtime_94():
    """What the image-only rollback file alone would produce."""
    return {"env": [], "cmd": [], "entrypoint": [], "mounts": [], "network_mode": ""}


def container_94(cid, image, runtime, *, running=False, policy="no"):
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
            "RestartPolicy": {"Name": policy, "MaximumRetryCount": 0},
        },
        "Mounts": [{"Source": source, "Destination": target} for source, target in runtime["mounts"]],
        "State": {"Running": running},
    }


def service_tuple_94(name, image_id, *, was_running=True):
    return {
        "service": name,
        "existed": True,
        "cid": "cid-" + name,
        "image_ref": "mega2-" + name,
        "image_id": image_id,
        "repo_digests": ["registry/%s@sha256:aaa" % name],
        "rollback_tag": mg.freeze_rollback_tag("tx-94", name),
        "rendered_compose_sha256": RENDERED_COMPOSE_SHA256_94,
        "was_running": was_running,
        "restart_policy": "unless-stopped" if was_running else "no",
        "max_retry_count": 0,
    }


def lock_state_94(*, originals=None, unrelated=True):
    originals = originals or {
        "mega2": ["mega2_app=c/postgres"],
        "views": ["=c/postgres"],
    }
    state = {
        "apply_order": ["mega2", "views"],
        "maintenance_db": "postgres",
        "roles": ["mega2_app"],
        "databases": {
            "mega2": {
                "public_connect": False,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": originals["mega2"],
                "orig_managed_db_settings": {},
            },
            "views": {
                "public_connect": True,
                "role_connect": {"mega2_app": True},
                "orig_managed_db_acl": originals["views"],
                "orig_managed_db_settings": {},
            },
        },
    }
    if unrelated:
        state["unrelated_db"] = "unrelated"
    return state


def pre_freeze_document_94(*, originals=None, renamed=None, sealed_modes=None, unrelated=True, mount_groups=None):
    services = {
        "mega2": service_tuple_94("mega2", "sha256:mega2-94", was_running=True),
        "megaui": service_tuple_94("megaui", "sha256:megaui-94", was_running=False),
    }
    document = {
        "schema": mg.FREEZE_STATE_SCHEMA,
        "tx_id": "tx-94",
        "project": "mega2",
        "created_at": "2026-12-17T00:00:00Z",
        "stage": "frozen",
        "freeze_seq": 2,
        "services": services,
        "absent_services": [],
        "external_pg_lock_state": lock_state_94(originals=originals, unrelated=unrelated),
        "mount_groups": dict(mount_groups or {}),
        "binds": [],
        "ports": {},
        "fstab": {},
        "systemd": {},
        "lvm": {},
        "freeze_manifest_sha256": hashlib.sha256(b"manifest").hexdigest(),
        "frozen": True,
        "rollback_tags": {name: snapshot["rollback_tag"] for name, snapshot in services.items()},
        "renamed": list(renamed or []),
    }
    if sealed_modes:
        document["sealed_modes"] = sealed_modes
    return document


def write_owned_pre_freeze_94(authority, document):
    """Write the pre-freeze fence with the identity export stamps (op/project/root).

    The settled residual-fence check only lets the unfreeze/revoke recovery ops
    re-enter a pre-freeze record whose op, project and authority_root match.
    """
    document["op"] = "migrate_export"
    document["authority_root"] = str(authority)
    return mg.write_pre_freeze_state(authority, document)


def revoke_manifest_94(root, state="revoke_unfreezing", *, generation=5, consumed=None, tx_id="tx-94"):
    receipt = receipt_94()
    grant = {
        "source_deployment_id": "dep-0001",
        "source_generation": 3,
        "grant_tx_id": "grant-tx-1",
        "target_id": receipt["target_id"],
        "target_challenge": receipt["target_challenge"],
        "revoke_commit": receipt["revoke_commit"],
        "freeze_seq": 2,
        "final_snapshot_sha256": hashlib.sha256(b"snapshot").hexdigest(),
        "issued_at_utc": "2026-12-17T00:00:00Z",
        "expires_at_utc": "2026-12-17T01:00:00Z",
    }
    document = {
        "manifest_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        # commit_revoke_unfreezing stamps schema_version, so the record must
        # already name its authority_root to stay valid after the bump.
        "authority_root": str(root),
        "generation": generation,
        "challenge_state": state,
        "active_grant": grant,
        "freeze_intent": {"tx_id": tx_id, "freeze_seq": 2},
    }
    if state == "revoke_unfreezing":
        document["consumed_revoke_commit"] = receipt["revoke_commit"] if consumed is None else consumed
        document["revoke_unfreezing"] = {"tx_id": tx_id, "at": "2026-12-17T00:10:00Z"}
    path = Path(root) / "deployment-manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class AnchoredAuthorityDocker:
    """Label-anchored Docker evidence for the settled R2F write-authority contract.

    Answers the authority container/volume inspects with `mf.expected_labels`,
    reports empty successful image/container/volume listings, records every
    call, and delegates anything else to an optional inner fake.
    """

    def __init__(self, authority_root, deployment_id, project="mega2", inner=None):
        self.authority_root = str(authority_root)
        self.deployment_id = str(deployment_id)
        self.project = str(project)
        self.inner = inner
        self.authority_calls = []

    def _labels(self):
        return mf.expected_labels(self.project, self.deployment_id, self.authority_root)

    def authority_answer(self, args):
        name = mf.AUTH_NAME_PREFIX + self.project
        if args[:1] == ("inspect",) and args and args[-1] == name:
            return 0, json.dumps([{
                "Id": "a" * 64,
                "Config": {"Labels": self._labels()},
                "State": {"Running": True},
                "HostConfig": {"RestartPolicy": {"Name": "always"}},
                "Mounts": [{"Type": "volume", "Name": name, "Destination": mf.PIN_MOUNT_TARGET, "RW": False}],
            }]), ""
        if args[:2] == ("volume", "inspect") and args[-1] == name:
            return 0, json.dumps([{"Name": name, "Labels": self._labels()}]), ""
        if args[0] == "ps" and any("compose.service=" in part for part in args):
            return None
        if args[:1] in (("images",), ("ps",)) or args[:2] in (("image", "ls"), ("container", "ls"), ("volume", "ls")):
            return 0, "", ""
        return None

    def run(self, *args):
        args = tuple(args[0]) if len(args) == 1 and isinstance(args[0], (list, tuple)) else tuple(args)
        answer = self.authority_answer(args)
        if answer is not None:
            self.authority_calls.append(args)
            return answer
        if self.inner is not None:
            return self.inner.run(*args)
        return 1, "", "Error: No such object: %s" % (args[-1] if args else "")

    def __getattr__(self, name):
        inner = self.__dict__.get("inner")
        if inner is None:
            raise AttributeError(name)
        return getattr(inner, name)


def provision_write_authority(testcase, authority_root, deployment_id, project="mega2", inner=None):
    """Give one test a private local authority record plus anchored Docker evidence."""
    if Path(str(authority_root)).parent.name == "secrets":
        # Production layout `<deploy>/secrets/<project>`: the record lives in
        # `<deploy>/.mega2-local-authority`, so roots never share one record.
        if not getattr(testcase, "_local_authority_env_cleared", False):
            testcase.enterContext(mock.patch.dict(os.environ))
            os.environ.pop("MEGA2_LOCAL_AUTHORITY_DIR", None)
            testcase._local_authority_env_cleared = True
        local = None
    else:
        local = getattr(testcase, "_local_authority_dir", None)
    if local is None and Path(str(authority_root)).parent.name != "secrets":
        local = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
        testcase.addCleanup(shutil.rmtree, local, True)
        testcase.enterContext(mock.patch.dict(os.environ, {"MEGA2_LOCAL_AUTHORITY_DIR": str(local)}))
        testcase._local_authority_dir = local
    docker = AnchoredAuthorityDocker(authority_root, deployment_id, project=project, inner=inner)
    mf.establish_local_authority_record(deployment_id, project, str(authority_root), docker)
    return docker


class RevokePg:
    """Managed-database session that keeps CONNECT bits and can return NULL datacl."""

    def __init__(self, databases, originals):
        self.databases = {name: (None if acl is None else list(acl)) for name, acl in databases.items()}
        self.originals = dict(originals)
        self.autocommit = True
        self.queries = []
        self.executed = []

    def _mapping(self, datacl):
        if datacl is None:
            return {"": set("Tc"), "postgres": set("CTc")}
        mapping = {}
        for entry in datacl:
            grantee, _, rest = str(entry).partition("=")
            mapping[grantee] = set(rest.split("/")[0])
        return mapping

    def _render(self, mapping):
        # PostgreSQL never turns a materialised ACL back into NULL.
        items = []
        for grantee, privileges in mapping.items():
            if not privileges:
                continue
            items.append("%s=%s/postgres" % (grantee, "".join(sorted(privileges))))
        return items

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "pg_control_system()" in sql:
            return [{"system_identifier": PG_SYSTEM_IDENTIFIER_94}]
        if "pg_terminate_backend" in sql:
            return [{"pg_terminate_backend": True}]
        if "FROM pg_stat_activity" in sql:
            return []
        if "SELECT datname, datacl FROM pg_database" in sql:
            names = params[0] if params and isinstance(params[0], (list, tuple)) else [params[0]]
            rows = []
            for name in names:
                if name in self.databases:
                    rows.append({"datname": name, "datacl": self.databases[name]})
            return rows
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        parts = sql.split()
        if len(parts) < 7 or parts[3] != "DATABASE":
            return 1
        db = parts[4]
        grantee = "" if parts[6] == "PUBLIC" else parts[6]
        mapping = self._mapping(self.databases.get(db))
        privileges = mapping.setdefault(grantee, set())
        if parts[0] == "GRANT":
            privileges.add("c")
        elif parts[0] == "REVOKE":
            privileges.discard("c")
        self.databases[db] = self._render(mapping)
        return 1


class UnrelatedPg:
    def __init__(self, database="unrelated"):
        self.database = database
        self.created = False
        self.temp_rows = []
        self.queries = []
        self.executed = []

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        if "pg_control_system()" in sql:
            return [{"system_identifier": PG_SYSTEM_IDENTIFIER_94}]
        if "current_database()" in sql:
            return [{"db": self.database}]
        if "pg_database WHERE datname = %s" in sql:
            return [{"datname": params[0]}] if params and params[0] == self.database else []
        if sql.startswith("SELECT 1 AS live"):
            return [{"live": 1}]
        if "SELECT token FROM" in sql and "mega2_freeze_live" in sql:
            return [{"token": token} for token in self.temp_rows]
        return []

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "CREATE TEMP TABLE" in sql and "mega2_freeze_live" in sql:
            self.created = True
            return 1
        if "INSERT INTO" in sql and "mega2_freeze_live" in sql:
            self.temp_rows.append(params[0])
            return 1
        return 1


class RollbackDocker:
    def __init__(self, services, *, project="mega2"):
        self.services = services
        self.project = project
        self.calls = []
        self.tags = {}
        self.started = []
        self.removed = []
        self.containers = {}
        for name, snapshot in services.items():
            self.tags[snapshot["image_id"]] = snapshot["image_id"]
            self.tags[snapshot["rollback_tag"]] = snapshot["image_id"]
            # The frozen container keeps the freeze-time runtime the rebuild must reproduce.
            self.containers[snapshot["cid"]] = container_94(
                snapshot["cid"], snapshot["image_id"], frozen_runtime_94(name),
                policy=snapshot["restart_policy"],
            )

    def run(self, *argv):
        # Accept both run(["a", "b"]) and run("a", "b") (the anchored wrapper spreads argv).
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            argv = argv[0]
        argv = [str(part) for part in argv]
        self.calls.append(argv)
        if argv[:2] == ["image", "inspect"]:
            image = argv[2]
            if image in self.tags or image in {item["image_id"] for item in self.services.values()}:
                return 0, json.dumps([{"Id": image}]), ""
            return 1, "", "Error: No such image: %s" % image
        if argv[:2] == ["image", "rm"]:
            tag = argv[2]
            self.removed.append(tag)
            if tag not in self.tags:
                return 1, "", "Error: No such image: %s" % tag
            del self.tags[tag]
            return 0, "", ""
        if argv and argv[0] == "rmi":
            self.tags.pop(argv[1], None)
            return 0, "", ""
        if argv and argv[0] == "tag":
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if argv and argv[0] == "inspect" and "--format" in argv:
            tag = argv[-1]
            if tag in self.tags:
                return 0, self.tags[tag] + "\n", ""
            return 1, "", "no such image"
        if argv and argv[0] == "compose" and "up" in argv:
            name = argv[-1]
            files = [argv[index + 1] for index, part in enumerate(argv) if part == "-f"]
            pinned = br.parse_rollback_compose(Path(files[-1]).read_text(encoding="utf-8"))
            entry = pinned.get(name)
            tag = entry.get("image") if isinstance(entry, dict) else entry
            image = self.services[name]["image_id"] if tag == self.services[name]["rollback_tag"] else tag
            rendered = any(Path(item).name == RENDERED_COMPOSE_NAME_94 for item in files)
            runtime = frozen_runtime_94(name) if rendered else stripped_runtime_94()
            cid = "%s-%s-1" % (self.project, name)
            # Compose replaces the container: the freeze-time id is gone afterwards.
            self.containers.pop(self.services[name]["cid"], None)
            self.containers[cid] = container_94(cid, image, runtime, running="--no-start" not in argv)
            self.containers[name + "-compose"] = cid
            return 0, "", ""
        if argv and argv[0] == "ps":
            labels = dict(part.split("=", 2)[1:] for part in argv if part.startswith("label="))
            if labels["com.docker.compose.project"] != self.project:
                return 0, "", ""
            cid = self.containers.get(labels["com.docker.compose.service"] + "-compose")
            return (0, cid + "\n", "") if cid else (0, "", "")
        if argv and argv[0] == "compose" and "ps" in argv:
            name = argv[-1]
            cid = self.containers.get(name + "-compose")
            return (0, cid + "\n", "") if cid else (0, "", "")
        if argv and argv[0] == "inspect":
            target = argv[1]
            if target in self.containers and isinstance(self.containers[target], dict):
                return 0, json.dumps([self.containers[target]]), ""
            return 1, "", "no such container"
        if argv and argv[0] == "update":
            target = argv[-1]
            value = argv[1].split("=", 1)[1]
            name, _, count = value.partition(":")
            self.containers[target]["HostConfig"]["RestartPolicy"] = {
                "Name": name, "MaximumRetryCount": int(count or 0),
            }
            return 0, "", ""
        if argv and argv[0] == "start":
            target = argv[1]
            self.started.append(target)
            self.containers[target]["State"]["Running"] = True
            return 0, "", ""
        return 0, "", ""


class Host94:
    def run(self, argv):
        return 0, "", ""


def write_group(root, name, marker_names):
    frozen = Path(root) / ("frozen-" + name)
    frozen.mkdir()
    (frozen / "data.txt").write_text(name, encoding="utf-8")
    for marker in marker_names:
        (frozen / marker).write_text("owner", encoding="utf-8")
    return frozen, Path(root) / ("live-" + name)


def prepare_authority_94(root, *, originals=None, current=None, renamed=None, sealed_modes=None, unrelated=True):
    authority = Path(root) / "authority"
    authority.mkdir(mode=0o700)
    document = pre_freeze_document_94(
        originals=originals, renamed=renamed, sealed_modes=sealed_modes, unrelated=unrelated,
    )
    write_owned_pre_freeze_94(authority, document)
    mg.write_freeze_rollback_compose(authority, document["services"], "tx-94")
    write_rendered_compose_94(authority)
    originals = originals or {
        "mega2": ["mega2_app=c/postgres"],
        "views": ["=c/postgres"],
    }
    current = current or {
        "mega2": ["mega2_app=c/postgres"],
        "views": ["mega2_app=c/postgres"],
    }
    return authority, document, originals, current


class D94RevokeResumeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.authority, self.freeze_doc, self.originals, self.current = prepare_authority_94(self.root)
        self.lock_path = self.root / "host.lock"
        provision_write_authority(self, self.authority, "dep-0001")

    def tearDown(self):
        self.tmp.cleanup()

    def drivers(self, manifest, *, pg=None, docker=None, unrelated=True):
        payload = {
            "manifest_path": manifest,
            "authority_root": self.authority,
            "tx_id": "tx-94",
            "docker": AnchoredAuthorityDocker(
                self.authority, "dep-0001", inner=docker or RollbackDocker(self.freeze_doc["services"]),
            ),
            "pg": pg or RevokePg(self.current, self.originals),
            "host": Host94(),
            "system": "Linux",
            "managed_roles": ("mega2_app",),
            "maintenance_db": "postgres",
            "project": "mega2",
            "dir_sync": lambda _directory: None,
            "fsync_dir": lambda _directory: None,
            "host_lock_path": str(self.lock_path),
            "rendered_compose": self.authority / RENDERED_COMPOSE_NAME_94,
        }
        if unrelated:
            payload["unrelated_db"] = "unrelated"
            payload["unrelated_pg"] = UnrelatedPg()
        return payload

    def test_dl94_revoke_unfreezing_resume_completes_without_second_bump(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertTrue(result["resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertFalse(result["bumped"])
        self.assertEqual(result["challenge_state"], "clean")
        self.assertEqual(result["steps"]["pg_preimage_residue"]["residue"], 0)
        self.assertEqual(result["steps"]["rebuild_residue"]["residue"], 0)
        self.assertEqual(result["steps"]["residue"]["total"], 0)
        self.assertTrue(result["steps"]["clean_authority"])
        on_disk = mf.load_manifest(manifest)
        self.assertEqual(on_disk["generation"], 5)
        self.assertEqual(on_disk["challenge_state"], "clean")
        self.assertIsNone(on_disk["active_grant"])
        self.assertFalse(mg.freeze_state_path(self.authority).exists())
        self.assertFalse(br.rollback_compose_path(self.authority, "tx-94").exists())
        info = mf.inspect_local_write_authority(
            manifest, "deploy", read_only=True, authority_root=self.authority,
            docker=AnchoredAuthorityDocker(self.authority, "dep-0001"),
        )
        self.assertTrue(info["allowed"])

    def test_dl94_resume_with_foreign_receipt_fails_closed(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        before = manifest.read_text(encoding="utf-8")
        foreign = receipt_94(revoke_secret="another-secret")
        foreign["revoke_commit"] = commit_94(foreign)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.complete_revoke_unfreezing(receipt=foreign, **self.drivers(manifest))
        self.assertIn(caught.exception.code, ("AUTHORITY_STATE_BLOCKED", "REVOKE_RECEIPT_MISMATCH"))
        self.assertEqual(manifest.read_text(encoding="utf-8"), before)
        self.assertEqual(mf.current_generation(mf.load_manifest(manifest)), 5)
        self.assertTrue(mg.freeze_state_path(self.authority).exists())

    def test_dl94_migrated_out_advance_bumps_once_and_resume_is_idempotent(self):
        manifest = revoke_manifest_94(self.authority, "migrated-out", generation=4)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertFalse(result["resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertEqual(mf.current_generation(mf.load_manifest(manifest)), 5)
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")
        with self.assertRaises(mg.MigrateError) as again:
            mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertEqual(again.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(mf.load_manifest(manifest)["generation"], 5)

    def test_dl94_crash_after_reverse_rename_resumes(self):
        first, first_src = write_group(self.root, "one", [".mega2-owner-mega2"])
        renamed = [{"src": str(first_src), "frozen": str(first), "owner_markers": [".mega2-owner-mega2"]}]
        seal = mg.seal_frozen_groups(renamed)
        # DL-111: every renamed group sits on a recorded mount group that the revoke remounts rw.
        document = pre_freeze_document_94(
            renamed=renamed, mount_groups={str(self.root): [first.name, first_src.name]},
        )
        mg.bind_sealed_modes(document, seal)
        write_owned_pre_freeze_94(self.authority, document)
        self.freeze_doc = document
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        original = mg.return_external_pg_after_revoke

        def boom(*_args, **_kwargs):
            raise mg.MigrateError("EXTERNAL_PG_UNREACHABLE", "injected crash after rename")

        mg.return_external_pg_after_revoke = boom
        try:
            with self.assertRaises(mg.MigrateError) as crashed:
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
            self.assertEqual(crashed.exception.code, "EXTERNAL_PG_UNREACHABLE")
        finally:
            mg.return_external_pg_after_revoke = original
        self.assertFalse(first.exists())
        self.assertTrue(first_src.is_dir())
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")
        self.assertEqual(mf.load_manifest(manifest)["generation"], 5)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertTrue(result["resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertTrue(first_src.is_dir())
        self.assertEqual(result["steps"]["posix"]["rename"]["restored"][0]["resumed"], True)
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")

    def crash_once(self, name, manifest, **drivers):
        """Run the revoke with one injected failure inside `mg.<name>`."""
        with mock.patch.object(mg, name, side_effect=mg.MigrateError("INJECTED", name)):
            with self.assertRaises(mg.MigrateError) as crashed:
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, **drivers))
        self.assertEqual(crashed.exception.code, "INJECTED")
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")

    def test_dl94_retry_after_the_rebuild_replaced_the_frozen_containers(self):
        for step in ("resolve_compose_container_id", "publish_revoke_pins", "external_pg_preimage_residue"):
            self.tearDown()
            self._local_authority_dir = None
            self.setUp()
            docker = RollbackDocker(self.freeze_doc["services"])
            manifest = revoke_manifest_94(self.authority, "migrated-out", generation=4)
            self.crash_once(step, manifest, docker=docker)
            self.assertNotIn("cid-mega2", docker.containers)
            result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, docker=docker))
            self.assertEqual((result["generation"], result["challenge_state"]), (5, "clean"), step)
            self.assertEqual(result["steps"]["rebuild_residue"]["residue"], 0)
        # The persisted proof is compared, not trusted: a drifted runtime is still refused.
        self.tearDown()
        self._local_authority_dir = None
        self.setUp()
        docker = RollbackDocker(self.freeze_doc["services"])
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        self.crash_once("publish_revoke_pins", manifest, docker=docker)
        state = mg.read_pre_freeze_state(self.authority)
        state["revoke_restore"]["runtime"]["mega2"]["env"] = ["OTHER=1"]
        mg.write_pre_freeze_state(self.authority, state)
        with self.assertRaises(mg.MigrateError):
            mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, docker=docker))
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")

    def test_dl94_retry_tolerates_files_written_by_restarted_services(self):
        first, first_src = write_group(self.root, "one", [".mega2-owner-mega2"])
        renamed = [{"src": str(first_src), "frozen": str(first), "owner_markers": [".mega2-owner-mega2"]}]
        seal = mg.seal_frozen_groups(renamed)
        document = pre_freeze_document_94(renamed=renamed, mount_groups={str(self.root): [first.name, first_src.name]})
        mg.bind_sealed_modes(document, seal)
        write_owned_pre_freeze_94(self.authority, document)
        docker = RollbackDocker(self.freeze_doc["services"])
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        self.crash_once("external_pg_preimage_residue", manifest, docker=docker)
        self.assertTrue(docker.started)
        (first_src / "new.db").write_text("written after the restart", encoding="utf-8")
        marker = first_src / ".mega2-owner-mega2"
        marker.rename(self.root / "moved-marker")
        with self.assertRaises(mg.MigrateError) as lost:
            mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, docker=docker))
        self.assertEqual(lost.exception.code, "UNFREEZE_OWNER_MARKER_MISSING")
        (self.root / "moved-marker").rename(marker)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, docker=docker))
        self.assertEqual(result["challenge_state"], "clean")
        self.assertTrue((first_src / "new.db").is_file())

    def test_dl94_site_without_external_postgresql_completes_a_revoke(self):
        self.freeze_doc["external_pg_lock_state"] = {
            "no_external_pg": True, "apply_order": [], "databases": {}, "lock_phase": "no-external-pg",
        }
        write_owned_pre_freeze_94(self.authority, self.freeze_doc)
        manifest = revoke_manifest_94(self.authority, "migrated-out", generation=4)
        drivers = self.drivers(manifest, unrelated=False)
        drivers.update({"pg": None, "managed_roles": ()})
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **drivers)
        self.assertEqual(result["steps"]["pg"], {"skipped": "no_external_pg"})
        self.assertEqual((result["generation"], result["challenge_state"]), (5, "clean"))

    def test_dl94_production_drivers_need_a_dsn_only_for_external_postgresql(self):
        deploy = self.root / "deploy"
        authority = deploy / "secrets" / "mega2"
        authority.mkdir(parents=True, mode=0o700)
        revoke_manifest_94(authority, "revoke_unfreezing", generation=5)
        env = {"MEGA2_DEPLOY_DIR": str(deploy)}
        write_owned_pre_freeze_94(authority, self.freeze_doc)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.production_revoke_drivers(receipt=receipt_94(), env=env)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNREACHABLE")
        self.freeze_doc["external_pg_lock_state"] = {
            "no_external_pg": True, "apply_order": [], "databases": {}, "lock_phase": "no-external-pg",
        }
        write_owned_pre_freeze_94(authority, self.freeze_doc)
        drivers = mg.production_revoke_drivers(receipt=receipt_94(), env=env)
        self.assertIsNone(drivers["pg"])
        self.assertEqual(drivers["tx_id"], "tx-94")
        # A cleanup-only resume still rechecks PostgreSQL, from the journal.
        mg.freeze_state_path(authority).unlink()
        evidence = {"services": {}, "external_pg_lock_state": pre_freeze_document_94()["external_pg_lock_state"]}
        mg.write_revoke_cleanup_journal(authority, {
            "schema": mg.REVOKE_CLEANUP_SCHEMA, "tx_id": "tx-94", "evidence": evidence})
        with self.assertRaises(mg.MigrateError) as caught:
            mg.production_revoke_drivers(receipt=receipt_94(), env=env)
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNREACHABLE")
        drivers = mg.production_revoke_drivers(
            receipt=receipt_94(), env=dict(env, MEGA2_PG_DSN="postgres://admin@db/postgres"))
        self.assertEqual((drivers["pg"].database, drivers["maintenance_db"]), ("postgres", "postgres"))
        self.assertTrue(drivers["managed_roles"])

    def test_dl94_missing_unrelated_database_is_refused_before_the_first_mutation(self):
        self.freeze_doc["external_pg_lock_state"].pop("unrelated_db")
        write_owned_pre_freeze_94(self.authority, self.freeze_doc)
        manifest = revoke_manifest_94(self.authority, "migrated-out", generation=4)
        before = manifest.read_bytes()
        docker = RollbackDocker(self.freeze_doc["services"])
        with self.assertRaises(mg.MigrateError) as caught:
            mg.complete_revoke_unfreezing(
                receipt=receipt_94(), **self.drivers(manifest, docker=docker, unrelated=False),
            )
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_UNRELATED_DB_MISSING")
        self.assertEqual(manifest.read_bytes(), before)
        self.assertEqual([argv for argv in docker.calls if argv[0] in ("compose", "tag", "start", "update")], [])

    def test_dl94_leftover_journal_of_a_committed_revoke_is_removed(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        path = mg.revoke_cleanup_journal_path(self.authority, "tx-94")
        with mock.patch.object(mg, "resign_unfrozen_artifact", side_effect=mg.MigrateError("INJECTED", "crash")):
            with self.assertRaises(mg.MigrateError):
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")
        self.assertTrue(path.is_file())
        foreign = receipt_94(revoke_secret="another-secret")
        foreign["revoke_commit"] = commit_94(foreign)
        with self.assertRaises(mg.MigrateError):
            mg.complete_revoke_unfreezing(receipt=foreign, **self.drivers(manifest))
        self.assertTrue(path.is_file())
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertTrue(result["steps"]["journal_removed"])
        self.assertFalse(path.exists())
        self.assertEqual(mf.load_manifest(manifest)["generation"], 5)

    def test_dl52_revoke_waits_for_the_locks_of_every_state_root(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        mf._write_pending_marker(manifest)
        other = self.root / "home" / ".mega2" / "secrets" / "mega2"
        env = {"HOME": str(self.root / "home"), "MEGA2_DEPLOY_DIR": str(self.root / "home" / ".mega2"),
               "XDG_CONFIG_HOME": str(self.root / "xdg")}
        for root in (self.authority, other):
            root.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = upd.acquire_dual_lock("mega2", authority_root=root)
            try:
                with self.assertRaises(mg.MigrateError) as busy:
                    mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest), lock_env=env)
            finally:
                upd.release_dual_lock(handle)
            self.assertIn("LOCK", busy.exception.code)
            self.assertTrue(mf.pending_sync(manifest))
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest), lock_env=env)
        self.assertEqual(result["challenge_state"], "clean")

    def test_dl147_host_changes_need_the_shared_host_lock(self):
        self.freeze_doc["fstab"] = {
            "path": str(self.root / "fstab"), "owned_entries": [], "created_by_mega2": False, "original_lines": [],
        }
        write_owned_pre_freeze_94(self.authority, self.freeze_doc)
        manifest = revoke_manifest_94(self.authority, "migrated-out", generation=4)
        before = manifest.read_bytes()
        drivers = self.drivers(manifest)
        drivers["host_lock_path"] = None
        with mock.patch.object(mg, "HOST_FSTAB_LOCK_PATH", str(self.root / "absent" / "mega2-fstab.lock")):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **drivers)
        self.assertEqual(caught.exception.code, "STORAGE_FENCE_UNPROVABLE")
        self.assertIn("host lock", caught.exception.message)
        self.assertEqual(manifest.read_bytes(), before)
        self.assertFalse((self.authority / "mega2-fstab.lock").exists())

    def test_dl94_bare_revoke_receipt_has_one_code(self):
        for argv in (["unfreeze", "--revoke-receipt"], ["unfreeze", "--revoke-receipt="],
                     ["unfreeze", "--revoke-receipt", ""]):
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "REVOKE_RECEIPT_REQUIRED")

    def test_dl94_crash_during_cleanup_resumes_from_journal(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        world = {"docker": RollbackDocker(self.freeze_doc["services"]), "pg": RevokePg(self.current, self.originals)}
        original = mg.cleanup_revoke_residue

        def partial(docker, authority_root, document, tx_id, *, journal=None):
            compose = br.rollback_compose_path(authority_root, tx_id)
            if compose.exists():
                compose.unlink()
            raise mg.MigrateError("UNFREEZE_RESIDUE", "injected crash during cleanup")

        mg.cleanup_revoke_residue = partial
        try:
            with self.assertRaises(mg.MigrateError) as crashed:
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, **world))
            self.assertEqual(crashed.exception.code, "UNFREEZE_RESIDUE")
        finally:
            mg.cleanup_revoke_residue = original
        self.assertTrue(mg.revoke_cleanup_journal_path(self.authority, "tx-94").is_file())
        self.assertTrue(mg.freeze_state_path(self.authority).exists())
        self.assertFalse(br.rollback_compose_path(self.authority, "tx-94").exists())
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, **world))
        self.assertTrue(result["steps"]["cleanup_resumed"])
        self.assertEqual(result["generation"], 5)
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")
        self.assertFalse(mg.freeze_state_path(self.authority).exists())
        self.assertFalse(mg.revoke_cleanup_journal_path(self.authority, "tx-94").exists())

    def test_dl94_cleanup_resume_measures_both_invariants_again(self):
        """Drift after the `verified` checkpoint is found with and without the freeze state on disk."""
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        docker = RollbackDocker(self.freeze_doc["services"])
        pg = RevokePg(self.current, self.originals)
        with mock.patch.object(mg, "cleanup_revoke_residue", side_effect=mg.MigrateError("INJECTED", "crash")):
            with self.assertRaises(mg.MigrateError):
                mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, pg=pg, docker=docker))
        journal_path = mg.revoke_cleanup_journal_path(self.authority, "tx-94")
        self.assertEqual(json.loads(journal_path.read_text(encoding="utf-8"))["phase"], "verified")
        staged = mg.staged_rollback_compose_path(self.authority, "tx-94")
        self.assertTrue(staged.is_file())
        name = sorted(self.freeze_doc["services"])[0]
        cid = docker.containers[name + "-compose"]

        def resume(**overrides):
            drivers = self.drivers(manifest, pg=pg, docker=docker)
            drivers.update(overrides)
            return mg.complete_revoke_unfreezing(receipt=receipt_94(), **drivers)

        def refused(code, **overrides):
            with self.assertRaises(mg.MigrateError) as caught:
                resume(**overrides)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "revoke_unfreezing")
            self.assertEqual(docker.removed, [])

        for gone in (False, True):
            if gone:
                # The crash came after the last fence file: only the journal can say what to check.
                mg.freeze_state_path(self.authority).unlink()
                br.rollback_compose_path(self.authority, "tx-94").unlink()
            good = pg.databases["mega2"]
            pg.databases["mega2"] = ["=c/postgres"]
            refused("UNFREEZE_RESIDUE")
            pg.databases["mega2"] = good
            image, docker.containers[cid]["Image"] = docker.containers[cid]["Image"], "sha256:drift"
            refused("UNFREEZE_RESIDUE")
            docker.containers[cid]["Image"] = image
            docker.containers.pop(name + "-compose")
            refused("UNFREEZE_RESIDUE")
            docker.containers[name + "-compose"] = cid
            refused("EXTERNAL_PG_UNREACHABLE", pg=None) if gone else None
        saved = journal_path.read_text(encoding="utf-8")
        stripped = json.loads(saved)
        stripped.pop("evidence")
        journal_path.write_text(json.dumps(stripped), encoding="utf-8")
        refused("UNFREEZE_RESIDUE")
        journal_path.write_text(saved, encoding="utf-8")
        result = resume()
        self.assertTrue(result["steps"]["cleanup_resumed"])
        self.assertEqual(result["steps"]["pg_preimage_residue"]["databases"], ["mega2", "views"])
        self.assertEqual(result["steps"]["rebuild_residue"]["services"], sorted(self.freeze_doc["services"]))
        self.assertEqual(mf.load_manifest(manifest)["challenge_state"], "clean")
        self.assertFalse(staged.exists())
        self.assertFalse(journal_path.exists())

    def test_dl94_cleanup_without_recorded_tags_derives_them_from_the_project(self):
        document = {"project": "acme", "services": {"mega2": {"existed": True}, "redis": {"existed": False}}}
        docker = RollbackDocker(self.freeze_doc["services"])
        removed = mg.cleanup_revoke_residue(docker, self.authority, document, "tx-94")
        self.assertEqual(removed["rollback_tags"], [mg.freeze_rollback_tag("tx-94", "mega2", "acme")])

    def test_dl94_foreign_transaction_is_refused_before_restore(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5, tx_id="tx-other")
        before = manifest.read_text(encoding="utf-8")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest))
        self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
        self.assertEqual(manifest.read_text(encoding="utf-8"), before)
        self.assertTrue(mg.freeze_state_path(self.authority).exists())
        self.assertTrue(br.rollback_compose_path(self.authority, "tx-94").exists())

    def test_dl94_null_and_reordered_datacl_are_not_false_residue(self):
        self.assertIsNone(mg.datacl_restore_mismatch(None, ["=Tc/postgres", "postgres=CTc/postgres"]))
        self.assertIsNotNone(mg.datacl_restore_mismatch(None, ["=Tc/postgres"]))
        self.assertIsNone(mg.datacl_restore_mismatch(
            ["mega2_app=c/postgres", "=c/postgres"],
            ["=c/postgres", "mega2_app=c/postgres"],
        ))
        originals = {"mega2": None, "views": ["=c/postgres", "mega2_app=c/postgres"]}
        current = {"mega2": ["=T/postgres", "postgres=CTc/postgres"], "views": ["mega2_app=c/postgres"]}
        self.tmp.cleanup()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lock_path = self.root / "host.lock"
        self.authority, self.freeze_doc, self.originals, self.current = prepare_authority_94(
            self.root, originals=originals, current=current,
        )
        # The fresh authority root gets its own local authority record.
        self._local_authority_dir = None
        provision_write_authority(self, self.authority, "dep-0001")
        pg = RevokePg(current, originals)
        residue_before = mg.external_pg_preimage_residue(pg, self.freeze_doc, maintenance_db="postgres")
        self.assertEqual(residue_before["residue"], 2)
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        result = mg.complete_revoke_unfreezing(receipt=receipt_94(), **self.drivers(manifest, pg=pg))
        self.assertEqual(result["steps"]["pg_preimage_residue"]["residue"], 0)
        self.assertIsNone(mg.datacl_restore_mismatch(None, pg.databases["mega2"]))
        self.assertIsNone(mg.datacl_restore_mismatch(
            pg.databases["views"], ["mega2_app=c/postgres", "=c/postgres"],
        ))
        self.assertEqual(result["generation"], 5)

    def test_dl94_pg_and_rebuild_residue_counters_reach_zero(self):
        docker = RollbackDocker(self.freeze_doc["services"])
        pg = RevokePg(self.current, self.originals)
        before_pg = mg.external_pg_preimage_residue(pg, self.freeze_doc, maintenance_db="postgres")
        before_rebuild = mg.rebuilt_container_residue(
            docker, self.freeze_doc, authority_root=self.authority, tx_id="tx-94",
        )
        self.assertGreater(before_pg["residue"] + before_rebuild["residue"], 0)
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        result = mg.complete_revoke_unfreezing(
            receipt=receipt_94(), **self.drivers(manifest, pg=pg, docker=docker),
        )
        self.assertEqual(
            result["steps"]["pg_preimage_residue"]["residue"] + result["steps"]["rebuild_residue"]["residue"],
            0,
        )
        after = mg.revoke_fence_residue(self.authority, self.freeze_doc, "tx-94")
        self.assertEqual(after["total"], 0)

    def test_dl94_missing_and_unreadable_receipts(self):
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(["unfreeze", "--revoke-receipt", "/nonexistent"], out=out, err=err)
        self.assertEqual(code, 2)
        self.assertIn("REVOKE_RECEIPT_REQUIRED", err.getvalue())
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err.getvalue())
        bad = self.root / "bad-receipt.json"
        bad.write_text("not-json", encoding="utf-8")
        err_bad = io.StringIO()
        self.assertEqual(mg.migrate_cli(["unfreeze", "--revoke-receipt", str(bad)], out=out, err=err_bad), 2)
        self.assertIn("REVOKE_RECEIPT_INVALID", err_bad.getvalue())
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", err_bad.getvalue())

    def test_dl94_cli_runs_a_valid_receipt_with_drivers(self):
        manifest = revoke_manifest_94(self.authority, "revoke_unfreezing", generation=5)
        receipt_path = self.root / "receipt.json"
        receipt_path.write_text(json.dumps(receipt_94()), encoding="utf-8")
        out = io.StringIO()
        err = io.StringIO()
        code = mg.migrate_cli(
            ["unfreeze", "--revoke-receipt", str(receipt_path)],
            out=out,
            err=err,
            drivers=self.drivers(manifest),
        )
        self.assertEqual(code, 0, err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["generation"], 5)
        self.assertEqual(payload["challenge_state"], "clean")
        self.assertNotIn("migrate show-grant-pubkey", mg.DEFAULT_DISPATCH)
        self.assertIs(mg.MIGRATE_REVOKE_RECEIPT_CLI_OPEN, True)
        route = ["migrate", "unfreeze", "--revoke-receipt", str(receipt_path)]
        code = "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"
        self.assertEqual(app._parse_lifecycle(route), (code, None))
        self.assertIsNone(app.evaluate_gate(route))
        self.assertEqual(app.evaluate_gate(route, unlocked=()), code)

    def test_dl94_bundled_entry_requires_receipt_and_completes_with_fakes(self):
        script = _ROOT / "deploy-local.sh"
        missing = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", "/nonexistent"],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(self.root / "home"), "MEGA2_DEPLOY_DIR": str(self.root / "state")},
        )
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("REVOKE_RECEIPT_REQUIRED", missing.stdout + missing.stderr)
        self.assertNotIn("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", missing.stdout + missing.stderr)

        bad = self.root / "unreadable.json"
        bad.write_text("{", encoding="utf-8")
        unreadable = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", str(bad)],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(self.root / "home"), "MEGA2_DEPLOY_DIR": str(self.root / "state")},
        )
        self.assertNotEqual(unreadable.returncode, 0)
        self.assertIn("REVOKE_RECEIPT_INVALID", unreadable.stdout + unreadable.stderr)

        deploy_dir = self.root / "live-state"
        authority = deploy_dir / "secrets" / "mega2"
        authority.mkdir(parents=True, mode=0o700)
        # AC8: the revoke return keeps an unrelated database B live, so the
        # frozen lock state names one (production_revoke_drivers connects to it).
        document = pre_freeze_document_94()
        write_owned_pre_freeze_94(authority, document)
        mg.write_freeze_rollback_compose(authority, document["services"], "tx-94")
        write_rendered_compose_94(authority)
        revoke_manifest_94(authority, "revoke_unfreezing", generation=5)
        # Production layout: the local record lives in <deploy>/.mega2-local-authority
        # and the fake docker binary answers the label-anchored authority evidence.
        provision_write_authority(self, authority, "dep-0001")
        receipt_path = self.root / "live-receipt.json"
        receipt_path.write_text(json.dumps(receipt_94()), encoding="utf-8")
        bindir = self.root / "bin"
        bindir.mkdir()
        state_path = self.root / "fake-state.json"
        state_path.write_text(json.dumps({
            "services": document["services"],
            "databases": {
                "mega2": ["mega2_app=c/postgres"],
                "views": ["mega2_app=c/postgres"],
            },
            "originals": {
                "mega2": ["mega2_app=c/postgres"],
                "views": ["=c/postgres"],
            },
            "containers": {
                snapshot["cid"]: container_94(
                    snapshot["cid"], snapshot["image_id"], frozen_runtime_94(name),
                    policy=snapshot["restart_policy"],
                )
                for name, snapshot in document["services"].items()
            },
            "runtimes": {name: frozen_runtime_94(name) for name in document["services"]},
            "rendered_compose_name": RENDERED_COMPOSE_NAME_94,
            "system_identifier": PG_SYSTEM_IDENTIFIER_94,
            "authority_name": mf.AUTH_NAME_PREFIX + "mega2",
            "authority_labels": mf.expected_labels("mega2", "dep-0001", str(authority)),
            "pin_mount_target": mf.PIN_MOUNT_TARGET,
            "tags": {
                "sha256:mega2-94": "sha256:mega2-94",
                "sha256:megaui-94": "sha256:megaui-94",
                document["services"]["mega2"]["rollback_tag"]: "sha256:mega2-94",
                document["services"]["megaui"]["rollback_tag"]: "sha256:megaui-94",
            },
        }), encoding="utf-8")
        docker = bindir / "docker"
        docker.write_text(_FAKE_DOCKER, encoding="utf-8")
        os.chmod(docker, 0o755)
        psql = bindir / "psql"
        psql.write_text(_FAKE_PSQL, encoding="utf-8")
        os.chmod(psql, 0o755)
        env = {
            **os.environ,
            "HOME": str(self.root / "home"),
            "MEGA2_DEPLOY_DIR": str(deploy_dir),
            "MEGA2_PG_DSN": "postgresql://mega2@localhost/postgres",
            "MEGA2_FAKE_STATE": str(state_path),
            "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        completed = subprocess.run(
            [str(script), "--non-interactive", "migrate", "unfreeze", "--revoke-receipt", str(receipt_path)],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["challenge_state"], "clean")
        self.assertEqual(payload["generation"], 5)
        self.assertFalse((authority / "pre_freeze_state.json").exists())
        self.assertFalse((authority / "rollback-compose-tx-94.yml").exists())
        self.assertNotIn("MIGRATE_DRIVERS_REQUIRED", completed.stdout + completed.stderr)


_FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state_path = Path(os.environ["MEGA2_FAKE_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
argv = sys.argv[1:]

def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")

authority_name = state["authority_name"]
if argv[:1] == ["version"]:
    print("27.0.0")
    raise SystemExit(0)
if argv and argv[0] == "inspect" and argv[-1] == authority_name:
    print(json.dumps([{
        "Id": "a" * 64,
        "Config": {"Labels": state["authority_labels"]},
        "State": {"Running": True},
        "HostConfig": {"RestartPolicy": {"Name": "always"}},
        "Mounts": [{"Type": "volume", "Name": authority_name, "Destination": state["pin_mount_target"], "RW": False}],
    }]))
    raise SystemExit(0)
if argv[:2] == ["volume", "inspect"] and argv[-1] == authority_name:
    print(json.dumps([{"Name": authority_name, "Labels": state["authority_labels"]}]))
    raise SystemExit(0)
labels = dict(part.split("=", 2)[1:] for part in argv if part.startswith("label="))
if argv[:1] == ["ps"] and "com.docker.compose.service" in labels:
    cid = state["containers"].get(labels["com.docker.compose.service"] + "-compose")
    if cid:
        print(cid)
    raise SystemExit(0)
if argv[:1] in (["images"], ["ps"]) or argv[:2] in (["image", "ls"], ["container", "ls"], ["volume", "ls"]):
    raise SystemExit(0)
if argv[:2] == ["image", "inspect"]:
    image = argv[2]
    if image in state["tags"] or image in {item["image_id"] for item in state["services"].values()}:
        print(json.dumps([{"Id": image}]))
        raise SystemExit(0)
    sys.stderr.write("Error: No such image: %s\n" % image)
    raise SystemExit(1)
if argv[:2] == ["image", "rm"]:
    tag = argv[2]
    if tag not in state["tags"]:
        sys.stderr.write("Error: No such image: %s\n" % tag)
        raise SystemExit(1)
    del state["tags"][tag]
    save()
    raise SystemExit(0)
if argv and argv[0] == "rmi":
    state["tags"].pop(argv[1], None)
    save()
    raise SystemExit(0)
if argv and argv[0] == "tag":
    state["tags"][argv[2]] = argv[1]
    save()
    raise SystemExit(0)
if argv and argv[0] == "inspect" and "--format" in argv:
    tag = argv[-1]
    if tag in state["tags"]:
        print(state["tags"][tag])
        raise SystemExit(0)
    sys.stderr.write("no such image\n")
    raise SystemExit(1)
if argv and argv[0] == "compose" and "up" in argv:
    name = argv[-1]
    files = [argv[index + 1] for index, part in enumerate(argv) if part == "-f"]
    path = Path(files[-1])
    image = None
    current = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            current = line.strip()[:-1]
        elif line.startswith("    image:") and current == name:
            image = line.split(":", 1)[1].strip()
    snapshot = state["services"][name]
    resolved = snapshot["image_id"] if image == snapshot["rollback_tag"] else image
    cid = "mega2-%s-1" % name
    rendered = any(Path(item).name == state["rendered_compose_name"] for item in files)
    runtime = state["runtimes"][name] if rendered else {"env": [], "cmd": [], "entrypoint": [], "mounts": [], "network_mode": ""}
    state["containers"][cid] = {
        "Id": cid,
        "Image": resolved,
        "Config": {"Env": list(runtime["env"]), "Cmd": list(runtime["cmd"]), "Entrypoint": list(runtime["entrypoint"])},
        "HostConfig": {
            "NetworkMode": runtime["network_mode"],
            "Binds": ["%s:%s" % (source, target) for source, target in runtime["mounts"]],
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
        },
        "Mounts": [{"Source": source, "Destination": target} for source, target in runtime["mounts"]],
        "State": {"Running": "--no-start" not in argv},
    }
    state["containers"][name + "-compose"] = cid
    save()
    raise SystemExit(0)
if argv and argv[0] == "compose" and "ps" in argv:
    cid = state["containers"].get(argv[-1] + "-compose")
    if cid:
        print(cid)
    raise SystemExit(0)
if argv and argv[0] == "inspect":
    target = argv[1]
    payload = state["containers"].get(target)
    if isinstance(payload, dict) and "Image" in payload:
        print(json.dumps([payload]))
        raise SystemExit(0)
    sys.stderr.write("no such container\n")
    raise SystemExit(1)
if argv and argv[0] == "update":
    target = argv[-1]
    value = argv[1].split("=", 1)[1]
    policy, _, count = value.partition(":")
    state["containers"][target]["HostConfig"]["RestartPolicy"] = {"Name": policy, "MaximumRetryCount": int(count or 0)}
    save()
    raise SystemExit(0)
if argv and argv[0] == "start":
    state["containers"][argv[1]]["State"]["Running"] = True
    save()
    raise SystemExit(0)
raise SystemExit(0)
'''

_FAKE_PSQL = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
state_path = Path(os.environ["MEGA2_FAKE_STATE"])
state = json.loads(state_path.read_text(encoding="utf-8"))
sql = ""
args = sys.argv[1:]
if "-c" in args:
    sql = args[args.index("-c") + 1]
inner = sql
prefix = "SELECT COALESCE(json_agg(row_to_json(q)), '[]'::json) FROM ("
if sql.startswith(prefix) and sql.endswith(") q"):
    inner = sql[len(prefix):-3]

def mapping(datacl):
    if datacl is None:
        return {"": set("Tc"), "postgres": set("CTc")}
    result = {}
    for entry in datacl:
        grantee, _, rest = str(entry).partition("=")
        result[grantee] = set(rest.split("/")[0])
    return result

def render(values):
    items = []
    for grantee, privileges in values.items():
        if privileges:
            items.append("%s=%s/postgres" % (grantee, "".join(sorted(privileges))))
    return items

def save():
    # Another psql may be reading: a real server never shows half a catalog.
    staged = state_path.with_name("%s.%d" % (state_path.name, os.getpid()))
    staged.write_text(json.dumps(state), encoding="utf-8")
    os.replace(staged, state_path)

target = args[args.index("-d") + 1] if "-d" in args else ""
database = target.rsplit("/", 1)[-1].split("?", 1)[0] if "://" in target else ""

# One invocation running several statements is one session: the TEMP table
# lives exactly as long as this script.
if ";\n" in sql:
    temp = None
    output = "[]"
    for statement in [part.strip().rstrip(";") for part in sql.split(";\n") if part.strip()]:
        if "CREATE TEMP TABLE" in statement and "mega2_freeze_live" in statement:
            temp = []
        elif statement.startswith("INSERT INTO") and "mega2_freeze_live" in statement:
            if temp is None:
                sys.stderr.write('ERROR:  relation "pg_temp.mega2_freeze_live" does not exist\n')
                raise SystemExit(1)
            temp.append(statement.split("VALUES", 1)[1].strip().strip("()").strip("'"))
        elif statement.startswith(prefix) and "mega2_freeze_live" in statement:
            if temp is None:
                sys.stderr.write('ERROR:  relation "pg_temp.mega2_freeze_live" does not exist\n')
                raise SystemExit(1)
            output = json.dumps([{"token": token} for token in temp])
    print(output)
    raise SystemExit(0)

# Each psql invocation is its own session: a TEMP table never outlives it.
if "mega2_freeze_live" in inner and "CREATE TEMP TABLE" not in inner:
    sys.stderr.write('ERROR:  relation "pg_temp.mega2_freeze_live" does not exist\n')
    raise SystemExit(1)
if "CREATE TEMP TABLE" in inner or "DROP TABLE IF EXISTS pg_temp.mega2_freeze_live" in inner:
    raise SystemExit(0)

if inner.startswith("SELECT") or inner.startswith("select"):
    rows = []
    if "pg_control_system()" in inner:
        rows = [{"system_identifier": state["system_identifier"]}]
    elif "current_database()" in inner:
        rows = [{"db": database}]
    elif inner.startswith("SELECT datname FROM pg_database WHERE datname = "):
        name = inner.rsplit("=", 1)[1].strip().strip("'")
        rows = [{"datname": name}] if name in state["databases"] or name == "unrelated" else []
    elif "pg_terminate_backend" in inner:
        rows = [{"pg_terminate_backend": True}]
    elif "FROM pg_stat_activity" in inner:
        rows = []
    elif "SELECT datname, datacl FROM pg_database" in inner:
        for name, datacl in state["databases"].items():
            if ("'%s'" % name) in inner or name in inner:
                rows.append({"datname": name, "datacl": datacl})
    elif inner.startswith("SELECT 1 AS live"):
        rows = [{"live": 1}]
    print(json.dumps(rows))
    raise SystemExit(0)

parts = inner.split()
if len(parts) >= 7 and parts[3] == "DATABASE":
    db = parts[4]
    grantee = "" if parts[6] == "PUBLIC" else parts[6]
    values = mapping(state["databases"].get(db))
    privileges = values.setdefault(grantee, set())
    if parts[0] == "GRANT":
        privileges.add("c")
    elif parts[0] == "REVOKE":
        privileges.discard("c")
    state["databases"][db] = render(values)
    save()
raise SystemExit(0)
'''


if __name__ == "__main__":
    unittest.main()
