"""DL-98: promotable activation after committing and the COMMITTED commit."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import manifest as mf
from deploy_local.py import migrator as mg
from unittest import mock
from deploy_local.py import backup_restore as br
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_cutover_authorize_and_lock as authorize_tests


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


def write_state(root, state, *, generation=3, schema=False, **extra):
    authority = Path(root) / "secrets" / "mega2"
    authority.mkdir(mode=0o700, parents=True, exist_ok=True)
    if schema:
        document = mf.new_manifest("dep-tgt", "mega2", str(authority), generation=generation,
                                   challenge_state=state)
        document["authority_tx_id"] = 5
        document["promotable_active"] = False
    else:
        document = {
            "manifest_version": 1,
            "project": "mega2",
            "deployment_id": "dep-tgt",
            "generation": generation,
            "authority_tx_id": 5,
            "challenge_state": state,
            "active_grant": None,
            "promotable_active": False,
        }
    document.update(extra)
    path = authority / mf.MANIFEST_NAME
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path, authority




PROMOTABLE = "promotable-a"


OFFICIAL = "mega2.example.test"


REBIND_IMAGE = "sha256:" + "c" * 64


def bound_identity(bound=True):
    return {
        "schema": br.PG_IDENTITY_SCHEMA,
        "captured_at": "2026-12-01T00:00:00Z",
        "system_identifier": "7400000000000000001",
        "has_mst2_physical_identity_binding": bound,
        "databases": {"mega2": {
            "datname": "mega2", "oid": 16384, "database_oid": 16384,
            "system_identifier": "7400000000000000001",
            "mst2_metadata_namespace": bound, "mst2_metadata_family_identity": bound,
            "has_mst2_physical_identity_binding": bound,
            "source_fingerprint": "f" * 64,
            "namespace_database_oid": 16384 if bound else None,
            "namespace_database_name": "mega2" if bound else None,
        }},
    }


def production_rebind(address, *, bound=True, rebound=True, reported=None):
    """The real DL-136 primitive; only the container runner is a double."""
    runner = RebindRunner(rebound=rebound, address=reported or address)
    with tempfile.TemporaryFile() as url:
        url.write(b"postgres://rebind@/mega2")
        url.seek(0)
        return br.final_production_rebind(
            runner, bound_identity(bound), {"server_port": 5432, "database_url_fd": url.fileno()},
            target_server_address=address, image=REBIND_IMAGE,
        )


def promotable_roots(root):
    """A bound promotable payload root plus a distinct (empty) active root."""
    promotable = Path(root) / "promotable"
    payload = mg.promotable_payload_dir(promotable)
    payload.mkdir(mode=0o700, parents=True)
    (payload / "marker").write_text("promotable-payload\n", encoding="utf-8")
    return promotable, Path(root) / "active"


def write_committing(root, *, generation=3):
    """A committing target whose cutover binding names the promotable payload."""
    path, authority = write_state(root, "committing", generation=generation,
                                  cutover_binding={"promotable_id": PROMOTABLE})
    promotable, active = promotable_roots(root)
    return path, authority, {"promotable_root": promotable, "active_root": active}


def activate(path, promotable, active, **kwargs):
    options = {
        "official_address": OFFICIAL,
        "rebind": lambda address: production_rebind(address),
        "promotable_root": promotable,
        "active_root": active,
    }
    options.update(kwargs)
    return mg.activate_promotable(path, **options)


class D98PromotableCommitTests(unittest.TestCase):
    """DL-98: active promotable, COMMITTED, stable generation, official rebind."""

    def test_dl98_promotable_activates_only_after_committing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="mega2.example.test",
                                       rebind=production_rebind)
            self.assertEqual(caught.exception.code, "PROMOTABLE_NOT_COMMITTING")
            self.assertFalse(mf.load_manifest(path).get("promotable_active"))
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "PENDING")

    def test_dl98_committed_is_synced_durably(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            order = []

            def rebind(address):
                order.append(("rebind", address))
                return production_rebind(address)

            def start(payload):
                order.append("start")

            result = mg.activate_promotable(path, official_address="mega2.example.test",
                                            rebind=rebind, start=start, **roots)
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(result["missing_rebinds"], 0)
            self.assertFalse(result["reentry"])
            self.assertEqual(order, [("rebind", "mega2.example.test"), "start"])
            loaded = mf.load_manifest(path)
            self.assertEqual(loaded["challenge_state"], "COMMITTED")
            self.assertTrue(loaded["promotable_active"])
            self.assertEqual(loaded["official_address"], "mega2.example.test")
            self.assertFalse(mf.pending_sync(path))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_dl98_committed_reentry_does_not_bump_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp, generation=3)
            first = mg.activate_promotable(path, official_address="mega2.example.test",
                                           rebind=production_rebind, **roots)
            self.assertEqual(first["generation"], 3)
            self.assertEqual(first["bumped"], 0)
            second = mg.activate_promotable(path, official_address="mega2.example.test",
                                            rebind=production_rebind, **roots)
            self.assertTrue(second["reentry"])
            self.assertEqual(second["bumped"], 0)
            self.assertEqual(second["generation"], 3)
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 3)

    def test_dl98_final_start_has_zero_missing_official_rebinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp, generation=4)
            started = []

            def rebind(address):
                return production_rebind(address, rebound=False)

            def start(payload):
                started.append("start")

            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="mega2.example.test",
                                       rebind=rebind, start=start, **roots)
            self.assertEqual(caught.exception.code, "OFFICIAL_REBIND_MISSING")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            result = mg.activate_promotable(path, official_address="mega2.example.test",
                                            rebind=production_rebind,
                                            start=lambda payload: started.append("start"), **roots)
            self.assertEqual(result["missing_rebinds"], 0)
            self.assertEqual(started, ["start"])
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 4)

    def test_dl98_missing_official_address_does_not_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing")
            started = []
            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="",
                                       rebind=production_rebind,
                                       start=lambda: started.append("start"))
            self.assertEqual(caught.exception.code, "OFFICIAL_ADDRESS_REQUIRED")
            self.assertEqual(started, [])
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            self.assertFalse(mf.load_manifest(path).get("promotable_active"))

    def test_dl98_reentry_address_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp, generation=3)
            mg.activate_promotable(path, official_address="mega2.example.test",
                                   rebind=production_rebind, **roots)
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.activate_promotable(path, official_address="other.example.test",
                                       rebind=production_rebind, **roots)
            self.assertEqual(caught.exception.code, "OFFICIAL_ADDRESS_MISMATCH")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(mf.current_generation(mf.load_manifest(path)), 3)

    def test_dl98_busy_locks_refuse_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            handles = mg.acquire_dual_locks(authority, path)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.activate_promotable(path, official_address="mega2.example.test",
                                           rebind=production_rebind)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")
            finally:
                mg.release_dual_locks(handles)

    def test_dl98_cutover_clis_are_open_post_127(self):
        expectations = (
            (["export", "--intent=cutover", "/nonexistent.tar"], "MIGRATE_CUTOVER_EXPORT_CLI_OPEN",
             "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["authorize-cutover"], "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN",
             "CUTOVER_GRANT_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["import", "--intent=cutover", "/nonexistent.tar"], "MIGRATE_CUTOVER_CLI_OPEN",
             "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            private = {
                "HOME": str(Path(tmp) / "home"),
                "MEGA2_DEPLOY_DIR": str(Path(tmp) / "deploy"),
                "XDG_CONFIG_HOME": str(Path(tmp) / "xdg"),
            }
            with mock.patch.dict(os.environ, private):
                for argv, flag, opened, closed in expectations:
                    self.assertIs(getattr(mg, flag), True, flag)
                    out, err = io.StringIO(), io.StringIO()
                    self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, argv)
                    self.assertEqual(json.loads(err.getvalue())["error"]["code"], opened, argv)
                    self.assertNotIn(closed, err.getvalue(), argv)
                    self.assertEqual(out.getvalue(), "", argv)
                    with mock.patch.object(mg, flag, False):
                        closed_err = io.StringIO()
                        self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=closed_err), 2, argv)
                    self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], closed, argv)
                unwired = io.StringIO()
                self.assertEqual(mg.migrate_cli(["cutover"], out=io.StringIO(), err=unwired), 2)
                self.assertEqual(json.loads(unwired.getvalue())["error"]["code"], "MIGRATE_ENTRY_UNWIRED")
                self.assertFalse(mg.migrate_gate_state()["migrate cutover"])
            self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), [])
        self.assertEqual(mg.COMMITTED_STATE, "COMMITTED")

    def test_dl98_unbound_archive_needs_no_rebind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            evidence = production_rebind(OFFICIAL, bound=False)
            self.assertIs(evidence["required"], False)
            result = activate(path, roots["promotable_root"], roots["active_root"], rebind=lambda address: evidence)
            self.assertEqual(result["challenge_state"], "COMMITTED")

    def test_dl98_incomplete_rebind_evidence_stays_committing(self):
        cases = (
            (None, "OFFICIAL_REBIND_MISSING"),
            (lambda address: None, "OFFICIAL_REBIND_MISSING"),
            (lambda address: {"rebound": True}, "OFFICIAL_REBIND_MISSING"),
            (lambda address: {"rebound": True, "address": address}, "OFFICIAL_REBIND_MISSING"),
            (lambda address: {"rebound": True, "target_server_address": "wrong.example"},
             "OFFICIAL_ADDRESS_MISMATCH"),
            (lambda address: {"required": True, "document": {"rebound": True}}, "OFFICIAL_REBIND_MISSING"),
            (lambda address: {"required": True, "target_server_address": address}, "OFFICIAL_REBIND_MISSING"),
            (lambda address: {"required": True, "target_server_address": "wrong.example",
                              "document": {"rebound": True}}, "OFFICIAL_ADDRESS_MISMATCH"),
        )
        for index, (rebind, code) in enumerate(cases):
            with self.subTest(case=index), tempfile.TemporaryDirectory() as tmp:
                path, _authority, roots = write_committing(tmp)
                started = []
                with self.assertRaises(mg.MigrateError) as caught:
                    activate(path, roots["promotable_root"], roots["active_root"],
                             rebind=rebind, start=started.append)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(started, [])
                self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")

    def test_dl98_switch_publishes_exactly_the_bound_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            source = mg.promotable_payload_dir(roots["promotable_root"])
            (source / "nested").mkdir(mode=0o750)
            (source / "nested" / "blob").write_bytes(b"\x00payload")
            result = activate(path, roots["promotable_root"], roots["active_root"])
            active = Path(result["active_payload_root"])
            self.assertEqual((active / "nested" / "blob").read_bytes(), b"\x00payload")
            self.assertEqual(br.bind_tree_digest(active), br.bind_tree_digest(source))
            marker = json.loads((roots["active_root"] / "promotable-active.json").read_text(encoding="utf-8"))
            self.assertEqual(marker["promotable_id"], PROMOTABLE)
            self.assertEqual(marker["payload_sha256"], br.bind_tree_digest(source))
            self.assertEqual([item.name for item in active.parent.iterdir()], [active.name])

    def test_dl98_stale_active_payload_is_refused_and_left_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            active = mg.promotable_payload_dir(roots["active_root"])
            active.mkdir(parents=True)
            (active / "marker").write_text("OLD-TARGET-DATA", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, roots["promotable_root"], roots["active_root"])
            self.assertEqual(caught.exception.code, "PROMOTABLE_SWITCH_FAILED")
            self.assertEqual((active / "marker").read_text(encoding="utf-8"), "OLD-TARGET-DATA")
            self.assertFalse((roots["active_root"] / "promotable-active.json").exists())
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")

    def test_dl98_interrupted_copy_never_becomes_the_active_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            source = mg.promotable_payload_dir(roots["promotable_root"])
            for index in range(5):
                (source / ("file-%d" % index)).write_text(str(index), encoding="utf-8")
            active = mg.promotable_payload_dir(roots["active_root"])
            real, copied = shutil.copy2, []

            def full_disk(src, dst, **kwargs):
                if len(copied) == 2:
                    raise OSError(28, "No space left on device")
                copied.append(dst)
                return real(src, dst, **kwargs)

            real_tree = shutil.copytree
            with mock.patch.object(mg.shutil, "copytree", side_effect=lambda src, dst, **kwargs: real_tree(
                    src, dst, copy_function=full_disk, **kwargs)):
                with self.assertRaises(mg.MigrateError) as caught:
                    activate(path, roots["promotable_root"], roots["active_root"])
            self.assertEqual(caught.exception.code, "PROMOTABLE_SWITCH_FAILED")
            self.assertEqual(len(copied), 2)
            self.assertFalse(active.exists())
            self.assertEqual(list(active.parent.iterdir()), [])
            result = activate(path, roots["promotable_root"], roots["active_root"])
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(sorted(item.name for item in active.iterdir()),
                             sorted(item.name for item in source.iterdir()))

    def test_dl98_published_payload_without_its_marker_is_resumed_by_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            with mock.patch.object(mf, "write_private_atomic", side_effect=OSError("crash")):
                with self.assertRaises(mg.MigrateError):
                    activate(path, roots["promotable_root"], roots["active_root"])
            active = mg.promotable_payload_dir(roots["active_root"])
            self.assertTrue(active.is_dir())
            inode = active.stat().st_ino
            result = activate(path, roots["promotable_root"], roots["active_root"])
            self.assertEqual(result["challenge_state"], "COMMITTED")
            self.assertEqual(active.stat().st_ino, inode)

    def test_dl98_active_marker_of_another_promotable_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            mg.switch_promotable_to_active(roots["promotable_root"], roots["active_root"], promotable_id="other")
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, roots["promotable_root"], roots["active_root"])
            self.assertEqual(caught.exception.code, "PROMOTABLE_SWITCH_FAILED")
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "committing")

    def test_dl98_unfinished_stage3_secret_blocks_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority, roots = write_committing(tmp)
            (authority / "revoke-secret.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, roots["promotable_root"], roots["active_root"])
            self.assertEqual(caught.exception.code, "STAGE3_RECOVERY_REQUIRED")
            self.assertFalse(roots["active_root"].exists())

    def test_dl98_incomplete_committed_manifest_is_not_a_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority, roots = write_committing(tmp)
            activate(path, roots["promotable_root"], roots["active_root"])
            document = json.loads(path.read_text(encoding="utf-8"))
            document["promotable_active"] = False
            path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.chmod(path, 0o600)
            with self.assertRaises(mg.MigrateError) as caught:
                activate(path, roots["promotable_root"], roots["active_root"])
            self.assertEqual(caught.exception.code, "COMMITTED_INCOMPLETE")


SEED = bytes(range(32))


def write_anchor(authority, payload='{"source":"anchor"}\n'):
    anchor = Path(authority) / "provenance" / "source-authority-anchor.json"
    anchor.parent.mkdir(parents=True, exist_ok=True)
    anchor.write_text(payload, encoding="utf-8")
    return anchor


SERVICES = {"mega2": "sha256:" + "a" * 64}


def commit(path, authority, *, anchor=True, **extra):
    """`commit_cutover_committed` with the signer and image inputs AC1/AC2 need."""
    if anchor:
        write_anchor(authority)
    return mg.commit_cutover_committed(path, seed=SEED, services=SERVICES, **extra)


class Worker:
    """One project worker: `start` launches it and `running` observes it."""

    def __init__(self, *, running=False, fail_before=False, fail_after=False, dead=False):
        self.up = running
        self.fail_before, self.fail_after, self.dead = fail_before, fail_after, dead
        self.starts = 0

    def running(self):
        return self.up

    def start(self):
        if self.fail_before:
            raise RuntimeError("stopped before the launch")
        self.starts += 1
        self.up = not self.dead
        if self.fail_after:
            raise RuntimeError("stopped after the launch")
        return "worker"


class D153ResignAndNginxTests(unittest.TestCase):
    """DL-153: target re-sign, one generation bump, production nginx, migrated-out source."""

    def test_dl153_resigns_target_authority_after_committing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "RESIGN_BEFORE_COMMITTING")
            path, authority = write_state(Path(tmp) / "ready", "committing")
            write_anchor(authority)
            result = mg.resign_after_committing(path, authority, seed=SEED)
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(result["deployment_id"], "dep-tgt")
            self.assertEqual(written["deployment_id"], "dep-tgt")
            self.assertEqual(os.stat(authority / ".mega2-authority.json").st_mode & 0o777, 0o600)
            self.assertTrue(written["signature"])
            self.assertTrue(written["pubkey"])
            body = json.dumps({key: written[key] for key in ("schema", "deployment_id", "generation", "project", "authority_root")},
                              sort_keys=True, separators=(",", ":")).encode("utf-8")
            public = bytes.fromhex(written["pubkey"])
            signature = bytes.fromhex(written["signature"])
            self.assertEqual(public, mg.ed25519.public_key_from_seed(SEED))
            self.assertTrue(mg.ed25519.verify(public, mg.AUTHORITY_SIGNING_DOMAIN + body, signature))
            self.assertFalse(mg.ed25519.verify(public, body, signature))

    def test_dl153_resign_preserves_provenance_anchor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            anchor = write_anchor(authority)
            before = anchor.read_bytes()
            result = mg.resign_after_committing(path, authority, seed=SEED)
            self.assertTrue(result["anchor_unchanged"])
            self.assertEqual(anchor.read_bytes(), before)

    def test_dl153_resign_keeps_deployment_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", deployment_id="dep-kept")
            write_anchor(authority, "{}\n")
            result = mg.resign_after_committing(path, authority, seed=SEED)
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(result["deployment_id"], "dep-kept")
            self.assertEqual(written["deployment_id"], "dep-kept")
            self.assertEqual(mf.load_manifest(path)["deployment_id"], "dep-kept")

    def test_dl153_resigns_pinned_images_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "committing")
            written = mg.write_pinned_images_override(authority, project="mega2",
                                                     services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "website-db-init": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"})
            text = Path(written["path"]).read_text(encoding="utf-8")
            self.assertIn("pull_policy: never", text)
            self.assertNotIn(":latest", text)
            self.assertIn("mega2-active/mega2/mega2:current", text)
            self.assertIn("mega2-active/mega2/website-db-init:current", text)
            self.assertEqual(os.stat(written["path"]).st_mode & 0o777, 0o600)

    def test_dl153_pinned_override_uses_pull_policy_never(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "COMMITTED")
            written = mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            text = written["text"]
            self.assertEqual(text.count("pull_policy: never"), 1)
            self.assertNotIn(":latest", text)

    def test_dl153_cutover_committed_bumps_generation_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing", generation=2)
            with self.assertRaises(mg.MigrateError) as caught:
                commit(path, authority)
            self.assertEqual(caught.exception.code, "CUTOVER_COMMITTED_REQUIRES_COMMITTED")
            path, authority = write_state(Path(tmp) / "committed", "COMMITTED", generation=2)
            first = commit(path, authority)
            self.assertEqual(first["previous"], 2)
            self.assertEqual(first["generation"], 3)
            self.assertEqual(first["bumped"], 1)
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "cutover_committed")
            second = mg.commit_cutover_committed(path)
            self.assertTrue(second["reentry"])
            self.assertEqual(second["bumped"], 0)
            self.assertEqual(second["generation"], 3)

    def test_dl153_unsigned_commit_is_refused_and_leaves_committed(self):
        for kwargs in ({}, {"seed": SEED}, {"services": SERVICES}):
            with tempfile.TemporaryDirectory() as tmp:
                path, authority = write_state(tmp, "COMMITTED", generation=2)
                write_anchor(authority)
                before = path.read_bytes()
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.commit_cutover_committed(path, **kwargs)
                self.assertEqual(caught.exception.code, "CUTOVER_ARTIFACTS_REQUIRED", sorted(kwargs))
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse((authority / ".mega2-authority.json").exists())

    def test_dl153_nginx_refuses_tampered_or_missing_artifacts(self):
        def drop_override(authority):
            (authority / mg.PINNED_OVERRIDE_NAME).unlink()

        def older_generation(authority):
            mg.resign_after_committing(authority / mf.MANIFEST_NAME, authority, seed=SEED, generation=3)

        def forge(authority):
            target = authority / ".mega2-authority.json"
            document = json.loads(target.read_text(encoding="utf-8"))
            document["signature"] = "00" * 64
            target.write_text(json.dumps(document), encoding="utf-8")

        for tamper in (drop_override, older_generation, forge):
            with tempfile.TemporaryDirectory() as tmp:
                path, authority = write_state(tmp, "COMMITTED", generation=3)
                commit(path, authority)
                tamper(authority)
                started = []
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.open_production_nginx(path, lambda: started.append("nginx"))
                self.assertEqual(caught.exception.code, "CUTOVER_ARTIFACTS_REQUIRED", tamper.__name__)
                self.assertEqual(started, [])

    def test_dl153_production_nginx_waits_for_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _authority = write_state(tmp, "committing")
            started = []
            with self.assertRaises(mg.MigrateError) as caught:
                mg.open_production_nginx(path, lambda: started.append("nginx"))
            self.assertEqual(caught.exception.code, "NGINX_BEFORE_COMMITTED")
            self.assertEqual(started, [])
            path, authority = write_state(Path(tmp) / "committed", "COMMITTED")
            with self.assertRaises(mg.MigrateError) as intermediate:
                mg.open_production_nginx(path, lambda: started.append("early"))
            self.assertEqual(intermediate.exception.code, "NGINX_BEFORE_COMMITTED")
            self.assertEqual(started, [])
            committed = commit(path, authority)
            self.assertEqual(committed["generation"], 4)
            opened = mg.open_production_nginx(path, lambda: started.append("nginx") or "nginx")
            self.assertTrue(opened["opened"])
            self.assertEqual(started, ["nginx"])
            marker = mf.sync_marker(path)
            marker.write_text("pending\n", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.open_production_nginx(path, lambda: started.append("late"))
            self.assertEqual(caught.exception.code, "NGINX_BEFORE_COMMITTED")
            self.assertEqual(started, ["nginx"])

    def test_dl153_source_stays_migrated_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean, _authority = write_state(tmp, "clean")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.seal_source_migrated_out(clean)
            self.assertEqual(caught.exception.code, "SOURCE_NOT_MIGRATED_OUT")
            source, _authority = write_state(Path(tmp) / "source", "migrated-out", generation=6)
            sealed = mg.seal_source_migrated_out(source)
            self.assertEqual(sealed["challenge_state"], "migrated-out")
            self.assertEqual(sealed["generation"], 6)
            self.assertEqual(mf.load_manifest(source)["challenge_state"], "migrated-out")

    def test_dl153_missing_anchor_refuses_resign(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "PROVENANCE_ANCHOR_MISSING")
            self.assertFalse((authority / ".mega2-authority.json").exists())

    def test_dl153_pinned_override_refuses_before_committing(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "PENDING")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            self.assertEqual(caught.exception.code, "RESIGN_BEFORE_COMMITTING")
            self.assertFalse((authority / "pinned-images-override.yml").exists())

    def test_dl153_cutover_clis_are_open_post_127(self):
        expectations = (
            (["authorize-cutover"], "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN",
             "CUTOVER_GRANT_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["export", "--intent=cutover", "/nonexistent.tar"], "MIGRATE_CUTOVER_EXPORT_CLI_OPEN",
             "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
            (["import", "--intent=cutover", "/nonexistent.tar"], "MIGRATE_CUTOVER_CLI_OPEN",
             "CUTOVER_BUNDLE_REQUIRED", "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            private = {
                "HOME": str(Path(tmp) / "home"),
                "MEGA2_DEPLOY_DIR": str(Path(tmp) / "deploy"),
                "XDG_CONFIG_HOME": str(Path(tmp) / "xdg"),
            }
            with mock.patch.dict(os.environ, private):
                for argv, flag, opened, closed in expectations:
                    self.assertIs(getattr(mg, flag), True, flag)
                    out, err = io.StringIO(), io.StringIO()
                    self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2, argv)
                    self.assertEqual(json.loads(err.getvalue())["error"]["code"], opened, argv)
                    self.assertNotIn(closed, err.getvalue(), argv)
                    self.assertEqual(out.getvalue(), "", argv)
                    with mock.patch.object(mg, flag, False):
                        closed_err = io.StringIO()
                        self.assertEqual(mg.migrate_cli(argv, out=io.StringIO(), err=closed_err), 2, argv)
                    self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], closed, argv)
                unwired = io.StringIO()
                self.assertEqual(mg.migrate_cli(["cutover"], out=io.StringIO(), err=unwired), 2)
                self.assertEqual(json.loads(unwired.getvalue())["error"]["code"], "MIGRATE_ENTRY_UNWIRED")
                self.assertFalse(mg.migrate_gate_state()["migrate cutover"])
            self.assertEqual(sorted(path.name for path in Path(tmp).iterdir()), [])
        self.assertEqual(mg.CUTOVER_COMMITTED_STATE, "cutover_committed")

    def test_dl153_resign_rejects_a_different_target_and_preserves_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, _ = write_state(Path(tmp) / "a", "committing", deployment_id="A")
            _right, other = write_state(Path(tmp) / "b", "PENDING", deployment_id="B")
            write_anchor(other)
            before = write_anchor(other, '{"original":true}\n').read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(left, other, seed=SEED)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual((other / "provenance" / "source-authority-anchor.json").read_bytes(), before)
            self.assertFalse((other / ".mega2-authority.json").exists())

    def test_dl153_pending_sync_blocks_both_artifact_replacements(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing", schema=True)
            write_anchor(authority)
            authority_file = authority / ".mega2-authority.json"
            override = authority / "pinned-images-override.yml"
            authority_file.write_text("old-authority\n", encoding="utf-8")
            override.write_text("old-override\n", encoding="utf-8")
            mf._write_pending_marker(path)
            with self.assertRaises(mg.MigrateError):
                mg.resign_after_committing(path, authority, seed=SEED)
            with self.assertRaises(mg.MigrateError):
                mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            self.assertEqual(authority_file.read_text(encoding="utf-8"), "old-authority\n")
            self.assertEqual(override.read_text(encoding="utf-8"), "old-override\n")
            self.assertTrue(mf.pending_sync(path))

    def test_dl153_override_binds_project_and_preserves_image_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            _path, authority = write_state(tmp, "committing")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.write_pinned_images_override(authority, project="other", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            written = mg.write_pinned_images_override(authority, project="mega2",
                                                     services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "web": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"})
            self.assertIn("x-mega2-image-id: sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", written["text"])
            self.assertIn("x-mega2-image-id: sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", written["text"])
            self.assertEqual(written["text"].count("pull_policy: never"), 2)

    def test_dl153_schema_commit_is_durable_and_reentry_does_not_increment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", generation=4, schema=True)
            calls = []

            def dir_sync(parent):
                calls.append(str(parent))
                return mf.fsync_dir(parent)

            mf._write_pending_marker(path)
            first = commit(path, authority, dir_sync=dir_sync)
            self.assertEqual(first["generation"], 5)
            self.assertEqual(first["bumped"], 1)
            self.assertEqual(mf.load_manifest(path)["authority_tx_id"], 6)
            self.assertTrue(calls)
            second = mg.commit_cutover_committed(path, dir_sync=dir_sync)
            self.assertTrue(second["reentry"])
            self.assertEqual(second["bumped"], 0)
            self.assertEqual(mf.load_manifest(path)["authority_tx_id"], 6)

    def test_dl153_commit_with_seed_resigns_the_new_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", generation=4)
            write_anchor(authority)
            result = commit(path, authority)
            self.assertEqual(result["generation"], 5)
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(written["generation"], 5)
            self.assertEqual(written["deployment_id"], "dep-tgt")
            self.assertEqual(written["project"], "mega2")

    def test_dl153_nginx_accepts_cutover_committed_and_serializes_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED")
            commit(path, authority)
            started = []
            opened = mg.open_production_nginx(path, lambda: started.append("nginx") or "ok")
            self.assertEqual(opened["nginx"], "ok")
            self.assertEqual(started, ["nginx"])
            mf._write_pending_marker(path)
            with self.assertRaises(mg.MigrateError):
                mg.open_production_nginx(path, lambda: started.append("late"))
            self.assertEqual(started, ["nginx"])
            handles = mg.acquire_dual_locks(authority, path)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.open_production_nginx(path, lambda: started.append("busy"))
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
            finally:
                mg.release_dual_locks(handles)

    def test_dl153_source_seal_never_overwrites_a_newer_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = write_state(tmp, "revoke_unfreezing", generation=7, schema=True)
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.seal_source_migrated_out(path)
            self.assertEqual(caught.exception.code, "SOURCE_NOT_MIGRATED_OUT")
            self.assertEqual(path.read_bytes(), before)
            source, _ = write_state(Path(tmp) / "source", "migrated-out", generation=6, schema=True)
            tx = mf.load_manifest(source)["authority_tx_id"]
            sealed = mg.seal_source_migrated_out(source)
            self.assertEqual(sealed["generation"], 6)
            self.assertEqual(mf.load_manifest(source)["authority_tx_id"], tx)

    def test_dl153_busy_locks_refuse_artifact_writers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            write_anchor(authority)
            handles = mg.acquire_dual_locks(authority, path)
            try:
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.resign_after_committing(path, authority, seed=SEED)
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.write_pinned_images_override(authority, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
                self.assertEqual(caught.exception.code, "TARGET_LOCKS_BUSY")
            finally:
                mg.release_dual_locks(handles)

    def test_dl153_grant_bound_seed_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing", target_prepare={
                "target_grant_key_sha256": "00" * 32,
            })
            write_anchor(authority)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "GRANT_KEY_INVALID")
            self.assertFalse((authority / ".mega2-authority.json").exists())

    def test_dl153_prepared_source_fingerprint_does_not_block_target_signer(self):
        with tempfile.TemporaryDirectory() as tmp:
            fingerprint = mg.grant_key_document(SEED)["source_grant_key_sha256"]
            path, authority = write_state(tmp, "committing", target_prepare={
                "source_grant_key_sha256": fingerprint,
            }, source_grant_key_sha256=fingerprint)
            write_anchor(authority)
            result = mg.resign_after_committing(path, authority, seed=SEED)
            self.assertTrue(result["anchor_unchanged"])
            self.assertTrue((authority / ".mega2-authority.json").is_file())
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(written["deployment_id"], "dep-tgt")

    def test_dl153_retry_re_signs_after_interrupted_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "COMMITTED", generation=4, schema=True)
            with self.assertRaises(mg.MigrateError) as caught:
                commit(path, authority, anchor=False)
            self.assertEqual(caught.exception.code, "PROVENANCE_ANCHOR_MISSING")
            # An unsigned generation is never published: the target stays COMMITTED.
            stopped = mf.load_manifest(path)
            self.assertEqual((stopped["challenge_state"], stopped["generation"]), ("COMMITTED", 4))
            real = mf.sync_manifest_durable
            write_anchor(authority)
            with mock.patch.object(mf, "sync_manifest_durable", side_effect=OSError("power loss")):
                with self.assertRaises(OSError):
                    commit(path, authority)
            self.assertIs(mf.sync_manifest_durable, real)
            self.assertEqual(mf.load_manifest(path)["generation"], 4)
            result = commit(path, authority)
            self.assertFalse(result["reentry"])
            self.assertEqual(result["generation"], 5)
            self.assertEqual(result["bumped"], 1)
            self.assertTrue((authority / ".mega2-authority.json").is_file())
            written = json.loads((authority / ".mega2-authority.json").read_text(encoding="utf-8"))
            self.assertEqual(written["generation"], 5)

    def test_dl153_authority_root_conflict_preserves_existing_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing", schema=True)
            write_anchor(authority)
            destination = authority / ".mega2-authority.json"
            destination.write_text(json.dumps({
                "deployment_id": "dep-tgt", "project": "mega2",
                "authority_root": str(authority.parent / "other"),
            }), encoding="utf-8")
            before = destination.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resign_after_committing(path, authority, seed=SEED)
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            self.assertEqual(destination.read_bytes(), before)

    def test_dl153_malformed_image_ids_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "committing")
            for bad in ("genedna/mega2", "sha256:abc\n    privileged: true", "repo:stable"):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.write_pinned_images_override(authority, project="mega2", services={"mega2": bad})
                self.assertEqual(caught.exception.code, "PINNED_OVERRIDE_INVALID")


class RunDocker:
    def __init__(self, failures=0, stderr="permission denied"):
        self.calls = []
        self.failures = failures
        self.stderr = stderr

    def run(self, *argv):
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            argv = tuple(argv[0])
        self.calls.append(list(argv))
        if self.failures:
            self.failures -= 1
            return 1, "", self.stderr
        return 0, "", ""


def grant_receipt_154(final_snapshot=None):
    payload = {
        "grant_tx_id": "grant-0001",
        "source_deployment_id": "dep-src",
        "source_generation": 4,
        "target_id": "target-0001",
        "target_challenge": "ab" * 32,
        "revoke_commit": "cd" * 64,
        "freeze_seq": 2,
        "final_snapshot_sha256": final_snapshot or ("ef" * 64),
        "issued_at_utc": "2026-12-17T08:00:00Z",
        "expires_at_utc": "2026-12-17T09:00:00Z",
    }
    return mg.sign_cutover_grant(bytes(range(32)), payload)


def bundle_154(root, receipt, *, kind="cutover"):
    header = {
        "bundle_kind": kind,
        "source_deployment_id": receipt["source_deployment_id"],
        "source_generation": 4,
        "final_snapshot_sha256": receipt["final_snapshot_sha256"],
        # DL-23: the archive header names the issuing key, anchored against the receipt.
        "source_grant_pubkey_pem": receipt["source_grant_pubkey_pem"],
        "source_grant_key_sha256": receipt["source_grant_key_sha256"],
    }
    sealed = mg.seal_bundle(
        plaintext=b"cutover-payload", passphrase=b"cutover-pass", master_salt=b"m" * 16,
        enc_salt=b"e" * 8, header_fields=header,
    )
    return mg.write_bundle_archive(Path(root) / "cutover.json", sealed)


class D154CurrentPinAndCliTests(unittest.TestCase):
    def test_dl154_run_style_pin_is_project_private_and_latest_is_untouched(self):
        docker = RunDocker()
        result = mg.pin_project_current(docker, project="mega2",
                                        services={"website-db-init": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
        self.assertEqual(result["pinned"], [
            "mega2-active/mega2/mega2:current",
            "mega2-active/mega2/website-db-init:current",
        ])
        self.assertEqual([call[0] for call in docker.calls], ["tag", "tag"])
        self.assertTrue(all(call[2].endswith(":current") for call in docker.calls))
        self.assertNotIn(":latest", json.dumps(docker.calls))

    def test_dl154_pin_validation_has_zero_calls_and_permission_failure_is_structured(self):
        docker = RunDocker()
        with self.assertRaises(mg.MigrateError) as caught:
            mg.pin_project_current(docker, project="mega2", services={"a": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "z": "z:latest"})
        self.assertEqual(caught.exception.code, "LATEST_TAG_MUTATED")
        self.assertEqual(docker.calls, [])
        denied = RunDocker(failures=1)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.pin_project_current(denied, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
        self.assertEqual(caught.exception.code, "PIN_PERMISSION_DENIED")
        self.assertEqual(caught.exception.completed, [])
        result = mg.pin_project_current(denied, project="mega2", services={"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
        self.assertEqual(result["latest"], [])

    def test_dl154_outbox_is_durable_and_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = write_state(tmp, "COMMITTED")
            worker = Worker()
            first = mg.start_production_outbox(path, worker.start, probe=worker.running)
            second = mg.start_production_outbox(path, worker.start, probe=worker.running)
            self.assertTrue(first["started"])
            self.assertFalse(second["started"])
            self.assertTrue(second["idempotent"])
            self.assertEqual(worker.starts, 1)
            mf._write_pending_marker(path)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.start_production_outbox(path, worker.start, probe=worker.running)
            self.assertEqual(caught.exception.code, "OUTBOX_BEFORE_COMMITTED")
            self.assertEqual(worker.starts, 1)
            for state in ("PENDING", "committing"):
                early, _ = write_state(Path(tmp) / state, state)
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.start_production_outbox(early, worker.start, probe=worker.running)
                self.assertEqual(caught.exception.code, "OUTBOX_BEFORE_COMMITTED", state)
            self.assertEqual(worker.starts, 1)

    def test_dl154_export_succeeds_with_a_real_bundle_and_passphrase_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipt = grant_receipt_154()
            archive = bundle_154(tmp, receipt)
            secret = Path(tmp) / "pass.txt"
            secret.write_text("cutover-pass\n", encoding="utf-8")
            secret.chmod(0o600)
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["export", "--intent=cutover", str(archive), "--passphrase-file", str(secret)],
                                out=out, err=err)
            self.assertEqual(rc, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertTrue(result["ok"])
            self.assertEqual(result["bundle_kind"], "cutover")
            self.assertEqual(result["payload_bytes"], len(b"cutover-payload"))

    def test_dl154_authorize_cutover_accepts_and_verifies_a_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipt = grant_receipt_154()
            path, authority = write_state(
                tmp, "cutover-frozen", generation=4, deployment_id="dep-src",
                final_snapshot_sha256=receipt["final_snapshot_sha256"],
                source_grant_key_sha256=mg.grant_public_fingerprint(receipt),
                freeze_seq=receipt["freeze_seq"],
            )
            authorize_tests.write_cold_proof(authority, freeze_seq=receipt["freeze_seq"])
            docker = provision_write_authority(self, authority, "dep-src")
            receipt_path = Path(tmp) / "receipt.json"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["authorize-cutover", str(receipt_path)], out=out, err=err,
                                drivers={"manifest_path": str(path), "authority_root": str(authority),
                                         "docker": docker, "frozen_pg": authorize_tests.frozen_pg(),
                                         "statvfs": authorize_tests.store_tests.st_rdonly_statvfs,
                                         "mapping_capture": authorize_tests.quiet_mappings,
                                         "lock_env": {"HOME": tmp, "MEGA2_DEPLOY_DIR": tmp, "XDG_CONFIG_HOME": tmp},
                                         "now": mg.parse_utc("2026-12-17T08:30:00Z")})
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(json.loads(out.getvalue())["grant_tx_id"], "grant-0001")
            self.assertEqual(mf.load_manifest(path)["active_grant"]["grant_tx_id"], "grant-0001")
            tampered = dict(receipt, final_snapshot_sha256="00" * 32)
            receipt_path.write_text(json.dumps(tampered), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["authorize-cutover", "--grant-receipt", str(receipt_path)], out=out, err=err,
                                drivers={"manifest_path": str(path), "authority_root": str(authority),
                                         "docker": docker, "frozen_pg": authorize_tests.frozen_pg(),
                                         "statvfs": authorize_tests.store_tests.st_rdonly_statvfs,
                                         "mapping_capture": authorize_tests.quiet_mappings,
                                         "lock_env": {"HOME": tmp, "MEGA2_DEPLOY_DIR": tmp, "XDG_CONFIG_HOME": tmp},
                                         "now": mg.parse_utc("2026-12-17T08:30:00Z")})
            self.assertEqual(rc, 2)
            self.assertIn("SIGNATURE", json.loads(err.getvalue())["error"]["code"])

    def test_dl154_import_drives_commit_pins_outbox_and_repeated_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = bundle_154(tmp, grant_receipt_154())
            snapshot = mg.read_cutover_archive(archive)["header"]["final_snapshot_sha256"]
            receipt = grant_receipt_154(snapshot)
            fingerprint = mg.grant_public_fingerprint(receipt)
            path, authority = write_state(tmp, "COMMITTED", generation=3,
                                          pinned_source_grant_key_sha256=fingerprint,
                                          source_grant_key_sha256=fingerprint,
                                          target_prepare={"target_id": "target-0001", "challenge": "ab" * 32,
                                                          "source_grant_key_sha256": fingerprint},
                                          cutover_binding=mg.cutover_binding_from(receipt, promotable_id=PROMOTABLE))
            write_anchor(authority)
            docker = provision_write_authority(self, authority, "dep-tgt", inner=RunDocker())
            workers = []
            up = []
            drivers = {
                "manifest_path": str(path), "authority_root": str(authority), "grant_receipt": receipt,
                "passphrase": b"cutover-pass", "now": mg.parse_utc("2026-12-17T08:30:00Z"),
                "services": {"mega2": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}, "docker": docker,
                "authority_seed": SEED,
                "outbox_starter": lambda: up.append(1) or workers.append("worker") or "worker",
                "outbox_probe": lambda: bool(up),
                "nginx_starter": lambda: workers.append("nginx") or "nginx",
            }
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=cutover", str(archive)], out=out, err=err, drivers=drivers)
            self.assertEqual(rc, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertEqual(result["commit"]["generation"], 4)
            self.assertEqual(result["pins"]["pinned"], ["mega2-active/mega2/mega2:current"])
            self.assertTrue(result["outbox"]["started"])
            self.assertEqual(workers, ["worker", "nginx"])
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=cutover", str(archive)], out=out, err=err, drivers=drivers)
            self.assertEqual(rc, 0, err.getvalue())
            second = json.loads(out.getvalue())
            self.assertTrue(second["commit"]["reentry"])
            self.assertFalse(second["outbox"]["started"])
            self.assertEqual(workers, ["worker", "nginx", "nginx"])

    def test_dl154_missing_inputs_keep_their_public_codes(self):
        cases = (
            (["export", "--intent=cutover", "/nonexistent.tar"], "CUTOVER_BUNDLE_REQUIRED"),
            (["import", "--intent=cutover", "/nonexistent.tar"], "CUTOVER_BUNDLE_REQUIRED"),
            (["authorize-cutover"], "CUTOVER_GRANT_REQUIRED"),
        )
        for argv, expected in cases:
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], expected)
            self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", out.getvalue() + err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["export", "--intent=cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_BUNDLE_REQUIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", out.getvalue() + err.getvalue())

    def test_dl154_cutover_committed_allows_ordinary_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, authority = write_state(tmp, "cutover_committed")
            docker = provision_write_authority(self, authority, "dep-tgt")
            for op in ("deploy", "start", "rebuild", "backup", "restore", "update"):
                info = mf.inspect_local_write_authority(path, op, read_only=True, authority_root=str(authority),
                                                        docker=docker)
                self.assertTrue(info["allowed"], op)
                self.assertIsNone(info["error"], op)
            held, held_root = write_state(Path(tmp) / "held", "cutover_committed", active_grant={"grant_tx_id": "g"})
            held_docker = provision_write_authority(self, held_root, "dep-tgt")
            info = mf.inspect_local_write_authority(held, "start", read_only=True, authority_root=str(held_root),
                                                    docker=held_docker)
            self.assertFalse(info["allowed"])
            self.assertEqual(info["error"]["code"], "AUTHORITY_STATE_BLOCKED")

    def test_dl154_authorize_accepts_the_production_receipt_envelope(self):
        receipt = grant_receipt_154()
        # The DL-36 receipt carries its key as a PEM and signs `signature_hex`;
        # there are no legacy `pubkey` / `signature` keys any more.
        public = mg.ed25519.decode_public_key_pem(receipt["source_grant_pubkey_pem"])
        self.assertEqual(public, mg.ed25519.public_key_from_seed(SEED))
        pem = mg.ed25519.encode_public_key_pem(public)
        envelope = {key: receipt[key] for key in mg.CUTOVER_GRANT_FIELDS}
        envelope.update({
            "source_grant_pubkey_pem": pem,
            "source_grant_key_sha256": mg.grant_public_fingerprint(receipt),
            "signature_hex": receipt["signature_hex"],
            "bundle_kind": "cutover",
            "receipt_sha256": receipt["receipt_sha256"],
        })
        normalized = mg._grant_for_verification(envelope)
        verified = mg.verify_cutover_grant(normalized, now=mg.parse_utc("2026-12-17T08:30:00Z"))
        self.assertEqual(verified["grant_tx_id"], "grant-0001")
        self.assertEqual(mg.grant_public_fingerprint(normalized), receipt["source_grant_key_sha256"])
        self.assertEqual(normalized["signature_hex"], receipt["signature_hex"])

    def test_dl154_standalone_cutover_stays_closed(self):
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["cutover"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MIGRATE_ENTRY_UNWIRED")
        self.assertNotIn("MIGRATE_CUTOVER_NOT_YET_ENABLED", err.getvalue())

    def test_dl154_source_mismatch_and_dry_run_refuse_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            receipt = grant_receipt_154()
            path, authority = write_state(
                tmp, "cutover-frozen", generation=3, deployment_id="dep-tgt",
                source_grant_key_sha256=mg.grant_public_fingerprint(receipt),
            )
            docker = provision_write_authority(self, authority, "dep-tgt")
            before = path.read_bytes()
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["authorize-cutover"], out=out, err=err,
                                drivers={"manifest_path": str(path), "authority_root": str(authority),
                                         "grant_receipt": receipt, "docker": docker,
                                         "now": mg.parse_utc("2026-12-17T08:30:00Z")})
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "GRANT_SOURCE_MISMATCH")
            self.assertEqual(path.read_bytes(), before)
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["authorize-cutover", "--dry-run"], out=out, err=err,
                                drivers={"manifest_path": str(path), "authority_root": str(authority),
                                         "grant_receipt": receipt, "docker": docker,
                                         "now": mg.parse_utc("2026-12-17T08:30:00Z")})
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRY_RUN_UNSUPPORTED")
            self.assertEqual(path.read_bytes(), before)

    def test_dl154_import_requires_real_dependencies_and_refuses_uncommitted(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = bundle_154(tmp, grant_receipt_154())
            snapshot = mg.read_cutover_archive(archive)["header"]["final_snapshot_sha256"]
            receipt = grant_receipt_154(snapshot)
            fingerprint = mg.grant_public_fingerprint(receipt)
            path, authority = write_state(tmp, "COMMITTED", generation=3,
                                          pinned_source_grant_key_sha256=fingerprint,
                                          source_grant_key_sha256=fingerprint,
                                          target_prepare={"target_id": "target-0001", "challenge": "ab" * 32,
                                                          "source_grant_key_sha256": fingerprint},
                                          cutover_binding=mg.cutover_binding_from(receipt, promotable_id=PROMOTABLE))
            drivers = {
                "manifest_path": str(path), "authority_root": str(authority), "grant_receipt": receipt,
                "passphrase": b"cutover-pass", "now": mg.parse_utc("2026-12-17T08:30:00Z"),
                "services": {"mega2": "sha256:" + "a" * 64},
                "docker": provision_write_authority(self, authority, "dep-tgt", inner=RunDocker()),
            }
            listing = sorted(item.name for item in authority.iterdir())
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=cutover", str(archive)], out=out, err=err, drivers=drivers)
            self.assertEqual(rc, 2)
            # Without a starter or a compose file nothing is tagged, signed or committed.
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "CUTOVER_DRIVERS_REQUIRED")
            self.assertEqual(drivers["docker"].inner.calls, [])
            self.assertEqual(sorted(item.name for item in authority.iterdir()), listing)
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "COMMITTED")
            failing = RunDocker(failures=1, stderr="tag failed")
            drivers["docker"] = AnchoredAuthorityDocker(authority, "dep-tgt", inner=failing)
            drivers["outbox_starter"] = lambda: "worker"
            drivers["outbox_probe"] = lambda: True
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=cutover", str(archive)], out=out, err=err, drivers=drivers)
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "ACTIVE_TAG_FAILED")
            self.assertEqual(mf.load_manifest(path)["challenge_state"], "COMMITTED")

    def test_dl154_committed_recovery_ignores_grant_ttl_and_keeps_anchor_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = bundle_154(tmp, grant_receipt_154())
            snapshot = mg.read_cutover_archive(archive)["header"]["final_snapshot_sha256"]
            receipt = grant_receipt_154(snapshot)
            fingerprint = mg.grant_public_fingerprint(receipt)
            path, authority = write_state(tmp, "COMMITTED", generation=4,
                                          pinned_source_grant_key_sha256=fingerprint,
                                          source_grant_key_sha256=fingerprint,
                                          target_prepare={"target_id": "target-0001", "challenge": "ab" * 32,
                                                          "source_grant_key_sha256": fingerprint},
                                          cutover_binding=mg.cutover_binding_from(receipt, promotable_id=PROMOTABLE))
            commit(path, authority)
            workers = []
            drivers = {
                "authority_seed": SEED, "outbox_probe": lambda: bool(workers),
                "manifest_path": str(path), "authority_root": str(authority), "grant_receipt": receipt,
                "passphrase": b"cutover-pass", "now": mg.parse_utc("2026-12-18T08:30:00Z"),
                "services": {"mega2": "sha256:" + "a" * 64},
                "docker": provision_write_authority(self, authority, "dep-tgt", inner=RunDocker()),
                "outbox_starter": lambda: workers.append("worker") or "worker",
            }
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=cutover", str(archive)], out=out, err=err, drivers=drivers)
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(workers, ["worker"])
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=cutover", str(archive)], out=out, err=err,
                                drivers=dict(drivers, authority_root=str(Path(tmp) / "other")))
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "AUTHORITY_CONFLICT")

    def test_dl154_outbox_interruption_is_settled_by_the_running_worker(self):
        cases = (
            # (interrupted worker, starts the retry adds)
            (Worker(fail_before=True), 1),
            (Worker(fail_after=True), 0),
        )
        for worker, extra in cases:
            with tempfile.TemporaryDirectory() as tmp:
                path, _ = write_state(tmp, "COMMITTED")
                with self.assertRaises(RuntimeError):
                    mg.start_production_outbox(path, worker.start, probe=worker.running)
                stopped = mf.load_manifest(path)
                self.assertTrue(stopped["outbox_intent"])
                self.assertFalse(stopped.get("outbox_active"))
                before = worker.starts
                worker.fail_before = worker.fail_after = False
                result = mg.start_production_outbox(path, worker.start, probe=worker.running)
                self.assertEqual(worker.starts - before, extra)
                self.assertEqual(result["started"], bool(extra))
                self.assertTrue(worker.up)
                self.assertTrue(mf.load_manifest(path)["outbox_active"])

    def test_dl154_outbox_is_never_active_without_an_observed_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, _ = write_state(tmp, "COMMITTED")
            before = path.read_bytes()
            with self.assertRaises(mg.MigrateError) as caught:
                mg.start_production_outbox(path, Worker().start)
            self.assertEqual(caught.exception.code, "OUTBOX_PROBE_REQUIRED")
            self.assertEqual(path.read_bytes(), before)
            dead = Worker(dead=True)
            with self.assertRaises(mg.MigrateError) as caught:
                mg.start_production_outbox(path, dead.start, probe=dead.running)
            self.assertEqual(caught.exception.code, "OUTBOX_WORKER_NOT_RUNNING")
            self.assertFalse(mf.load_manifest(path).get("outbox_active"))

    def test_dl154_compose_control_starts_and_observes_one_project_service(self):
        class ComposeDocker:
            def __init__(self):
                self.calls, self.up = [], False

            def run(self, *argv):
                self.calls.append(list(argv))
                if argv[0] == "ps":
                    return 0, "abc123\n" if self.up else "", ""
                self.up = True
                return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            docker = ComposeDocker()
            control = mg.ComposeServiceControl(docker, "mega2", "mega2", authority_root=tmp)
            with self.assertRaises(mg.MigrateError) as caught:
                control.start()
            self.assertEqual(caught.exception.code, "CUTOVER_DRIVERS_REQUIRED")
            self.assertEqual(docker.calls, [])
            compose = Path(tmp) / "docker-compose.yml"
            compose.write_text("services: {}\n", encoding="utf-8")
            self.assertFalse(control.running())
            control.start()
            self.assertTrue(control.running())
            self.assertEqual(docker.calls[1], [
                "compose", "-f", str(compose), "-f", str(Path(tmp) / mg.PINNED_OVERRIDE_NAME),
                "-p", "mega2", "up", "-d", "--no-deps", "--pull", "never", "mega2",
            ])
            self.assertIn("label=com.docker.compose.project=mega2", docker.calls[0])
            self.assertIn("status=running", docker.calls[0])


class RebindRunner:
    def __init__(self, *, rebound=True, address=OFFICIAL):
        self.rebound = rebound
        self.address = address
        self.calls = []

    def run(self, argv, input=None):
        self.calls.append(list(argv))
        if argv[-1] == "--help":
            return 0, "\n".join((br.REBIND_HELP_MARKER,) + tuple(br.REBIND_HELP_FLAGS)), ""
        if "rebind-storage-identity" in argv:
            return 0, json.dumps({"rebound": self.rebound, "target_server_address": self.address}), ""
        return 1, "", "unexpected"
