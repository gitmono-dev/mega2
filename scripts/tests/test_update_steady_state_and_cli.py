"""DL-77: writes-open, steady pin and the open update CLI."""
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import download_pull
from deploy_local.py import manifest
from deploy_local.py import updater
from deploy_local.py.manifest import ManifestSyncError, manifest_path, pending_sync_path


ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"
WIZARD = ROOT / "scripts" / "deploy_local" / "sh_10_wizard.sh"
BUNDLE = ROOT / "deploy-local.sh"


def write_manifest(root, **overrides):
    document = {
        "schema_version": 1,
        "deployment_id": "dep-fixture",
        "project": "mega2",
        "authority_root": str(Path(root)),
        "manifest_version": 1,
        "generation": 3,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    document.update(overrides)
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def authority_fixture(deploy_dir, **overrides):
    root = Path(deploy_dir) / "secrets" / "mega2"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    write_manifest(root, authority_root=str(root), **overrides)
    return root


class Boom:
    def __init__(self):
        self.calls = 0

    def __call__(self, directory):
        # Fail after manifest replacement, not during the preceding intent sync.
        doc = json.loads((Path(directory) / "deployment-manifest.json").read_text(encoding="utf-8"))
        if not doc.get("writes_open_tx"):
            return
        self.calls += 1
        if self.calls == 1:
            raise OSError("directory sync failed")


class InspectDocker:
    def __init__(self, tags):
        self.tags = dict(tags)

    def run(self, *args):
        parts = [str(item) for item in args]
        if parts[:2] == ["image", "inspect"] and parts[2] in self.tags:
            return 0, json.dumps({"Id": self.tags[parts[2]]}), ""
        return 1, "", "no such image"


def arm_commit_evidence(spec, root, pg, docker):
    pinned, pinned_ids = updater._candidate_pins(spec, {})
    document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
    document["pinned_images"] = pinned
    document["generation"] = int(spec["generation"]) + 1
    document["writes_open_tx"] = spec["tx_id"]
    document["writes_open_unlocked"] = False
    write_manifest(root, **document)
    fence = updater.new_fence(spec)
    fence["subphase"] = "writes-open"
    fence["writes_open_commit"] = {
        "tx_id": spec["tx_id"],
        "project": spec["project"],
        "generation": document["generation"],
        "pinned_ids": pinned_ids,
    }
    fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
    updater.write_fence(root, fence)
    for svc in spec["services"]:
        if svc.get("existed", True):
            docker.tags["mega2-active/%s/%s:current" % (spec["project"], svc["name"])] = pinned_ids[svc["name"]]
    return document, fence


class Dl77Tests(unittest.TestCase):
    def test_dl77_current_and_pinned_images_follow_candidate(self):
        website = "sha256:" + ("f" * 64)
        spec, docker, pg = updater.open_world(
            services=[
                updater.make_container("mega2"),
                updater.make_container("megaui-next", image_id=updater.OLD_IMAGE),
                updater.make_container("website-db-init", image_id=updater.OLD_IMAGE),
            ]
        )
        spec["services"][1]["candidate_image_id"] = spec["candidate_image_id"]
        spec["services"][2]["candidate_image_id"] = website
        docker.seed(spec)
        docker.images.add(website)
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            result = updater.commit_writes_open(spec, root, docker, pg)
            listed = updater._image_ls_map(docker)
            self.assertEqual(listed["mega2-active/mega2/mega2:current"], spec["candidate_image_id"])
            self.assertEqual(listed["mega2-active/mega2/website-db-init:current"], website)
            self.assertEqual(listed["other/project:latest"], preserved)
            document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
            pin = document["pinned_images"]["mega2"]
            self.assertIsInstance(pin, dict)
            self.assertEqual(pin["image_id"], spec["candidate_image_id"])
            self.assertTrue(pin.get("image_ref"))
            self.assertIsInstance(pin.get("repo_digests"), list)
            self.assertEqual(document["pinned_images"]["website-db-init"]["image_id"], website)
            self.assertEqual(document["generation"], 4)
            self.assertEqual(result["pinned"]["mega2"]["image_id"], spec["candidate_image_id"])
            self.assertTrue(download_pull.should_downgrade(document["pinned_images"], {
                "mega2": pin["image_ref"],
                "megaui-next": document["pinned_images"]["megaui-next"]["image_ref"],
                "website-db-init": document["pinned_images"]["website-db-init"]["image_ref"],
            }))
            self.assertFalse(any(str(tag).endswith(":latest") and tag.startswith("mega2-active/") for tag in listed))

    def test_dl77_website_override_clears_env_and_pins_pull(self):
        website = "sha256:" + ("f" * 64)
        spec = updater.base_spec(
            services=[
                updater.make_container("mega2"),
                updater.make_container("megaui-next"),
                updater.make_container("website-db-init"),
            ]
        )
        spec["services"][2]["candidate_image_id"] = website
        text = updater.render_steady_pin(spec)
        self.assertEqual(text.count("  website-db-init:"), 1)
        self.assertIn("pull_policy: never", text)
        self.assertIn("env_file: !override []", text)
        self.assertIn("environment: !override {}", text)
        self.assertIn('command: ["/bin/sh", "-c", "exit 0"]', text)
        self.assertIn("image: %s" % website, text)
        self.assertIn("image: %s" % spec["candidate_image_id"], text)
        self.assertNotIn('command: ["exit", "0"]', text)
        self.assertNotIn(":latest", text)
        block = text.split("  website-db-init:", 1)[1]
        self.assertIn("image: %s" % website, block)
        self.assertIn("pull_policy: never", block)

    def test_dl77_pinned_start_uses_pull_never(self):
        with tempfile.TemporaryDirectory() as deploy:
            os.chmod(deploy, 0o700)
            root = authority_fixture(
                deploy,
                pinned_images={
                    "mega2": {
                        "image_id": updater.CANDIDATE_IMAGE,
                        "image_ref": "genedna/mega2:1.4.0",
                        "repo_digests": [],
                    }
                },
            )
            (root / "pinned-images-override.yml").write_text("services: {}\n", encoding="utf-8")
            env = os.environ.copy()
            env["MEGA2_DEPLOY_DIR"] = deploy
            env["MEGA2_PROJECT"] = "mega2"
            script = r'''
source "$1"
COMPOSE_UP_PULL=1
_dl_compose_pull_flags() {
  printf '%s\n%s\n' "--pull" "$2"
}
pinned_pull=$(dl_pinned_pull_flag mega2 always)
pinned_override=$(dl_pinned_override_for_up mega2)
if [[ -n "$pinned_override" ]]; then
  pinned_pull=never
fi
printf 'pull=%s\n' "$pinned_pull"
printf 'override=%s\n' "$pinned_override"
_dl_compose_pull_flags up "$pinned_pull"
'''
            proc = subprocess.run(
                ["bash", "-c", script, "_", str(OPS)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("pull=never", proc.stdout)
            self.assertIn(str(root / "pinned-images-override.yml"), proc.stdout)
            self.assertIn("--pull\nnever", proc.stdout)
            bare = subprocess.run(
                ["bash", "-c", 'source "$1"; dl_pinned_pull_flag mega2 always', "_", str(OPS)],
                capture_output=True,
                text=True,
                env={**env, "MEGA2_DEPLOY_DIR": str(Path(deploy) / "missing")},
            )
            self.assertEqual(bare.returncode, 0, bare.stderr)
            self.assertEqual(bare.stdout, "always\n")
        wizard = WIZARD.read_text(encoding="utf-8")
        self.assertIn("dl_pinned_pull_flag", wizard)
        self.assertIn("dl_pinned_override_for_up", wizard)
        self.assertIn('DL59_PULL_NEVER_FILE="$pinned_override"', wizard)
        self.assertIn('cmd+=(-f "$DL59_PULL_NEVER_FILE")', wizard)
        self.assertGreaterEqual(wizard.count("dl_pinned_pull_flag"), 3)
        self.assertIn('_dl_compose_pull_flags run "$pinned_pull"', wizard)
        self.assertIn('_dl_compose_pull_flags up "$pinned_pull"', wizard)
        with tempfile.TemporaryDirectory() as deploy:
            os.chmod(deploy, 0o700)
            root = authority_fixture(
                deploy,
                pinned_images={
                    "mega2": {
                        "image_id": updater.CANDIDATE_IMAGE,
                        "image_ref": "genedna/mega2:1.4.0",
                        "repo_digests": [],
                    }
                },
            )
            (root / "pinned-images-override.yml").write_text("services: {}\n", encoding="utf-8")
            env = os.environ.copy()
            env["MEGA2_DEPLOY_DIR"] = deploy
            env["MEGA2_PROJECT"] = "mega2"
            script = r'''
source "$1"
eval "$(sed -n '/^_dl_compose_pull_flags()/,/^}/p' "$2")"
COMPOSE_UP_PULL=1
PROJECT=mega2
DEPLOY_PULL_POLICY=always
up_args=(up -d --wait)
pinned_pull="${DEPLOY_PULL_POLICY:-always}"
pinned_override=""
if declare -F dl_pinned_pull_flag >/dev/null 2>&1; then
  pinned_pull=$(dl_pinned_pull_flag "${PROJECT:-mega2}" "${DEPLOY_PULL_POLICY:-always}") || pinned_pull="${DEPLOY_PULL_POLICY:-always}"
  pinned_override=$(dl_pinned_override_for_up "${PROJECT:-mega2}" || true)
fi
if [[ -n "$pinned_override" ]]; then
  pinned_pull=never
  DL59_PULL_NEVER_FILE="$pinned_override"
fi
while IFS= read -r _pull_flag; do
  [[ -n "$_pull_flag" ]] && up_args+=("$_pull_flag")
done < <(_dl_compose_pull_flags up "$pinned_pull")
printf 'argv=%s\n' "${up_args[*]}"
printf 'override=%s\n' "$DL59_PULL_NEVER_FILE"
'''
            started = subprocess.run(
                ["bash", "-c", script, "_", str(OPS), str(WIZARD)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertIn("argv=up -d --wait --pull never", started.stdout)
            self.assertIn(str(root / "pinned-images-override.yml"), started.stdout)

    def test_dl77_unlock_waits_for_durable_sync(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            pending_sync_path(manifest_path(root)).write_text("pending\n", encoding="utf-8")
            result = updater.unlock_after_writes_open(spec, root, docker, pg)
            self.assertTrue(result["pending"])
            self.assertFalse(result["unlocked"])
            self.assertEqual(pg.grants, [])
            self.assertEqual(updater._read_datacl(pg, "mega"), pg.saved_acl["mega"])

    def test_dl77_pre_replace_crash_does_not_unlock(self):
        spec, docker, pg = updater.open_world()
        original = {db: pg.datacl[db] for db in spec["managed_dbs"]}
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = dict(original)
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC" % db, [db])
            real_replace = manifest.os.replace

            def boom(src, dst):
                if str(dst).endswith("deployment-manifest.json"):
                    raise OSError("replace failed")
                return real_replace(src, dst)

            manifest.os.replace = boom
            try:
                with self.assertRaises(ManifestSyncError):
                    updater.commit_writes_open(spec, root, docker, pg)
            finally:
                manifest.os.replace = real_replace
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)
            self.assertEqual(updater._read_datacl(pg, "mega"), "revoked")
            document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(document["generation"], 3)
            self.assertEqual(document.get("pinned_images"), {})
            with self.assertRaises(updater.UpdateError) as caught:
                updater.resume_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)
            self.assertEqual(pg.production_opens, 0)

    def test_dl77_commit_marker_without_manifest_does_not_unlock(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            fence["writes_open_commit"] = {
                "tx_id": spec["tx_id"],
                "project": spec["project"],
                "generation": 4,
                "pinned_ids": {"mega2": spec["candidate_image_id"]},
            }
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC" % db, [db])
            with self.assertRaises(updater.UpdateError) as caught:
                updater.resume_writes_open(spec, root, docker, pg)
            self.assertIn(caught.exception.code, {"UPDATE_PRECHECK_FAILED", "PHASE_REGRESSION"})
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)
            self.assertEqual(pg.outbox, [("outbox-row",)])

    def test_dl77_resume_restores_acl_preimage_once(self):
        spec, docker, pg = updater.open_world()
        original = {db: pg.datacl[db] for db in spec["managed_dbs"]}
        pg.outbox = []
        pg.saved_outbox = [("kept",)]
        boom = Boom()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = dict(original)
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC" % db, [db])
            with self.assertRaises(ManifestSyncError):
                updater.commit_writes_open(spec, root, docker, pg, dir_sync=boom)
            self.assertEqual(pg.grants, [])
            self.assertEqual(pg.outbox, [])
            self.assertEqual(updater._read_datacl(pg, "mega"), "revoked")
            first = updater.resume_writes_open(spec, root, docker, pg, dir_sync=boom)
            grant_sql = [sql for sql, _params in pg.queries if sql.startswith("GRANT CONNECT")]
            self.assertTrue(grant_sql)
            self.assertFalse(any(" TO PUBLIC" in sql for sql in grant_sql))
            self.assertEqual(set(first["grants"]), set(spec["apply_order"]))
            self.assertEqual(first["grants"][0], "megaui")
            self.assertEqual(first["grants"][-1], "mega")
            self.assertEqual(first["restored"]["mega"], original["mega"])
            self.assertEqual(updater._read_datacl(pg, "mega"), original["mega"])
            self.assertEqual(updater._read_datacl(pg, "megaui"), original["megaui"])
            self.assertEqual(updater._read_datacl(pg, "B"), "{public=c/postgres}")
            self.assertTrue(any("pg_catalog.pg_database" in sql for sql, _params in pg.queries))
            self.assertEqual(pg.outbox, [("kept",)])
            self.assertEqual(pg.production_opens, 1)
            self.assertTrue(pg.production_open)
            second = updater.resume_writes_open(spec, root, docker, pg, dir_sync=boom)
            self.assertEqual(pg.grants, first["grants"])
            self.assertTrue(second["duplicate"])
            self.assertEqual(pg.production_opens, 1)
            self.assertEqual(pg.outbox, [("kept",)])
            self.assertEqual(updater._read_datacl(pg, "mega"), original["mega"])

    def test_dl77_second_update_unlocks_again(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            first = updater.commit_writes_open(spec, root, docker, pg)
            self.assertTrue(first["unlocked"])
            self.assertEqual(pg.production_opens, 1)
            spec["tx_id"] = "tx002"
            spec["generation"] = 4
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            updater.write_fence(root, fence)
            pg.production_open = False
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC" % db, [db])
            grants_before = list(pg.grants)
            second = updater.commit_writes_open(spec, root, docker, pg)
            self.assertTrue(second["unlocked"])
            self.assertFalse(second.get("duplicate"))
            self.assertGreater(len(pg.grants), len(grants_before))
            self.assertEqual(pg.production_opens, 2)
            document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(document["writes_open_tx"], "tx002")
            self.assertEqual(document["generation"], 5)
            self.assertIsInstance(document["pinned_images"]["mega2"], dict)

    def test_dl77_missing_preimage_fails_closed(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            fence = updater.load_fence(root)
            fence.pop("orig_managed_db_acl", None)
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC" % db, [db])
            with self.assertRaises(updater.UpdateError) as caught:
                updater.unlock_after_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)

    def test_dl77_empty_catalog_fails_closed(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            pg.catalog_empty = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.unlock_after_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(pg.grants, [])
            self.assertFalse((Path(root) / "pinned-images-override.yml").exists())
            self.assertFalse(pg.production_open)

    def test_dl77_drift_guidance_names_update_path(self):
        spec, _docker, _pg = updater.open_world()
        observations = {stage: spec["old_image_id"] for stage in ("stage_a", "before_start", "start")}
        with self.assertRaises(updater.UpdateError) as caught:
            updater.assert_digest_locked(spec, observations)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("deploy-local.sh update", caught.exception.message)
        self.assertIn("--accept-image-drift", manifest.drift_blocked_hint("alpha", "mega2"))
        self.assertIn("deploy-local.sh update", manifest.drift_blocked_hint("alpha", "mega2"))
        self.assertTrue(manifest._update_cli_enabled())
        authority = tempfile.TemporaryDirectory()
        self.addCleanup(authority.cleanup)
        document = {
            "schema_version": 1,
            "deployment_id": "dep-fixture",
            "project": "alpha",
            "authority_root": authority.name,
            "generation": 3,
            "authority_tx_id": 0,
            "challenge_state": "clean",
            "pinned_images": {
                "mega2": {
                    "image_id": spec["candidate_image_id"],
                    "image_ref": "genedna/mega2:1.4.0",
                    "repo_digests": ["genedna/mega2@sha256:" + spec["candidate_digest"]],
                }
            },
        }
        docker = InspectDocker({"mega2-active/alpha/mega2:current": spec["old_image_id"]})
        with self.assertRaises(manifest.AuthorityError) as drifted:
            manifest.check_image_drift(
                document,
                {"mega2": "genedna/mega2:1.4.0"},
                docker,
                project="alpha",
            )
        self.assertEqual(drifted.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("deploy-local.sh update", drifted.exception.message)
        self.assertIn("--accept-image-drift", drifted.exception.message)

    def test_dl77_dry_run_prints_preflight_marker(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as tmp_dir:
            os.chmod(empty, 0o700)
            empty_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": empty,
                "TMPDIR": tmp_dir,
                "MEGA2_DEPLOY_DIR": empty,
                "MEGA2_PROJECT": "mega2",
            }
            empty_run = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=empty_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(empty_run.returncode, 0, empty_run.stderr)
            self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", empty_run.stdout)
            self.assertEqual(list(Path(empty).iterdir()), [])
            contained = subprocess.run(
                empty_run.args,
                cwd=str(ROOT),
                env=dict(empty_env, TMPDIR=empty),
                capture_output=True,
                text=True,
            )
            self.assertEqual(contained.returncode, 2, contained.stderr)
            self.assertIn("INSECURE_PREVIEW", contained.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", contained.stdout)
            self.assertEqual(list(Path(empty).iterdir()), [])
        with tempfile.TemporaryDirectory() as iso, tempfile.TemporaryDirectory() as tmp_dir:
            os.chmod(iso, 0o700)
            authority_fixture(iso)
            env_keys = {
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
                "HOME": iso,
                "TMPDIR": tmp_dir,
            }
            previous = {key: os.environ.get(key) for key in env_keys}
            os.environ.update(env_keys)
            try:
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = updater.cli(["--non-interactive", "update", "--dry-run"])
                self.assertEqual(rc, 0, err.getvalue())
                self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", out.getvalue())
                self.assertNotIn("UPDATE_NOT_YET_ENABLED", out.getvalue() + err.getvalue())
                (Path(iso) / "secrets" / "mega2" / "deployment-manifest.json").write_text("{", encoding="utf-8")
                bad = io.StringIO()
                bad_err = io.StringIO()
                with contextlib.redirect_stdout(bad), contextlib.redirect_stderr(bad_err):
                    bad_rc = updater.cli(["update", "--dry-run"])
                self.assertNotEqual(bad_rc, 0)
                self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", bad.getvalue())
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            authority_fixture(iso)
            (Path(iso) / "secrets" / "mega2" / "restore-fence-state.json").write_text("{}\n", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": iso,
                "TMPDIR": tmp_dir,
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
            }
            residual = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(residual.returncode, 0, residual.stdout + residual.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", residual.stdout)
            (Path(iso) / "secrets" / "mega2" / "restore-fence-state.json").unlink()
            (Path(iso) / "secrets" / "mega2" / "update-fence-state.json").write_text(
                json.dumps({
                    "schema": "mega2.update-fence-state.v1",
                    "op": "update",
                    "tx_id": "tx-residual",
                    "project": "mega2",
                    "subphase": "fencing_services_and_db",
                }) + "\n",
                encoding="utf-8",
            )
            residual_update = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(residual_update.returncode, 0, residual_update.stdout + residual_update.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", residual_update.stdout)
            (Path(iso) / "secrets" / "mega2" / "update-fence-state.json").unlink()
            proc = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", proc.stdout)
            self.assertNotIn("UPDATE_NOT_YET_ENABLED", proc.stdout + proc.stderr)
            self.assertFalse((Path(iso) / "secrets" / "mega2" / "update-fence-state.json").exists())

    def test_dl77_public_update_is_wired(self):
        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            authority_fixture(iso)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": iso,
                "TMPDIR": iso,
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
            }
            proc = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            blob = proc.stdout + proc.stderr
            self.assertNotIn("UPDATE_NOT_YET_ENABLED", blob)
            self.assertNotIn("UPDATE_PLAN_REQUIRED", blob)
            self.assertNotIn("UNKNOWN_ARGUMENT", blob)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("UPDATE_PRECHECK_FAILED", blob)

    def test_dl77_public_update_completes_on_docker_and_postgres(self):
        import shutil
        from unittest.mock import patch
        self.enterContext(patch.dict(os.environ, {}))
        if not os.environ.get("DOCKER_CONFIG") and Path("/Users/eli/.docker").is_dir():
            os.environ["DOCKER_CONFIG"] = "/Users/eli/.docker"
        if not os.environ.get("DOCKER_HOST") and Path("/Users/eli/.orbstack/run/docker.sock").exists():
            os.environ["DOCKER_HOST"] = "unix:///Users/eli/.orbstack/run/docker.sock"
        docker = subprocess.run(["docker", "info"], capture_output=True, text=True)
        self.assertEqual(docker.returncode, 0, docker.stderr)
        project = "w5ctail" + os.urandom(3).hex()
        client_name = "mega2-upd-psql-" + os.urandom(4).hex()
        password = "probe"
        candidate_digest = "7cfc08c81cabfd5aa1c0d7673bbabb76e87ec891e799f33cfe3ebc40e1f9e00e"
        candidate_id = "sha256:eaba47b7209fa8f27d37e1fb2dbc2da92ebc21021a84f6e218c8505f5f6bf739"
        pg_name = project + "-pg"
        svc_name = project + "-mega2"
        auth_name = "mega2-auth-" + project
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        def docker_run(argv, check=True, stdin=None):
            proc = subprocess.run(argv, input=stdin, capture_output=True, text=True)
            if check and proc.returncode != 0:
                self.fail("%s\n%s\n%s" % (argv, proc.stdout, proc.stderr))
            return proc

        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            root = Path(iso) / "secrets" / project
            root.mkdir(parents=True)
            os.chmod(root, 0o700)
            try:
                docker_run(["docker", "rm", "-f", pg_name, svc_name, auth_name], check=False)
                docker_run(["docker", "volume", "rm", "-f", auth_name], check=False)
                docker_run([
                    "docker", "run", "-d", "--name", pg_name,
                    "-e", "POSTGRES_PASSWORD=" + password,
                    "-p", "127.0.0.1:%s:5432" % port,
                    "postgres:16",
                ])
                ready = False
                for _ in range(60):
                    probe = docker_run(
                        # The bootstrap server accepts Unix sockets before its final restart.
                        ["docker", "exec", "-e", "PGPASSWORD=" + password, pg_name,
                         "psql", "-h", "127.0.0.1", "-U", "postgres", "-At", "-c", "SELECT 1"],
                        check=False,
                    )
                    if probe.returncode == 0 and probe.stdout.strip() == "1":
                        ready = True
                        break
                    time.sleep(0.5)
                self.assertTrue(ready)
                setup = """
CREATE ROLE mega_admin LOGIN NOSUPERUSER CREATEROLE PASSWORD 'probe';
CREATE ROLE mega_app LOGIN NOSUPERUSER PASSWORD 'probe';
CREATE DATABASE mega OWNER mega_admin;
CREATE DATABASE megaui OWNER mega_admin;
CREATE DATABASE "B" OWNER mega_admin;
CREATE ROLE app LOGIN;
GRANT CONNECT ON DATABASE "B" TO app;
REVOKE CONNECT ON DATABASE "B" FROM PUBLIC;
GRANT CONNECT ON DATABASE mega TO PUBLIC;
GRANT CONNECT ON DATABASE megaui TO PUBLIC;
GRANT pg_monitor, pg_signal_backend TO mega_admin;
GRANT CREATE ON SCHEMA public TO mega_admin;
"""
                docker_run(
                    ["docker", "exec", "-i", pg_name, "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1"],
                    stdin=setup,
                )
                docker_run(
                    ["docker", "exec", "-i", pg_name, "psql", "-U", "mega_admin", "-d", "mega", "-v", "ON_ERROR_STOP=1"],
                    stdin="""
CREATE TABLE verify_clone (
    side text PRIMARY KEY, seaql_migrations text, queue_control text,
    qualified_metadata_family text, website_db_init text
);
INSERT INTO verify_clone VALUES
    ('old', 'v1', 'queue-v1', 'namespace-v1', 'website-v1'),
    ('candidate', 'v1', 'queue-v1', 'namespace-v1', 'website-v1');
CREATE TABLE items (id int);
CREATE TABLE mst2_metadata_namespace (id int);
CREATE FUNCTION mst2_route_scope_valid(text) RETURNS boolean LANGUAGE sql AS $$ SELECT true $$;
CREATE TABLE cl_webhook_outbox (id int, payload text);
INSERT INTO cl_webhook_outbox VALUES (1, 'keep');
""",
                )
                docker_run(
                    ["docker", "exec", "-i", pg_name, "psql", "-U", "mega_admin", "-d", "megaui", "-v", "ON_ERROR_STOP=1"],
                    stdin="CREATE TABLE pages (id int);",
                )
                deployment_id = "dep-" + project
                authority = str(root)
                document = {
                    "schema_version": 1,
                    "deployment_id": deployment_id,
                    "project": project,
                    "authority_root": authority,
                    "manifest_version": 1,
                    "generation": 3,
                    "authority_tx_id": 0,
                    "challenge_state": "clean",
                    "active_grant": None,
                    "pinned_images": {},
                }
                manifest = root / "deployment-manifest.json"
                manifest.write_text(json.dumps(document), encoding="utf-8")
                os.chmod(manifest, 0o600)
                labels = [
                    "--label", "com.mega2.deployment_id=" + deployment_id,
                    "--label", "com.mega2.authority_root=" + authority,
                    "--label", "com.mega2.project=" + project,
                    "--label", "com.mega2.authority_schema=1",
                ]
                docker_run(["docker", "volume", "create", *labels, auth_name])
                docker_run([
                    "docker", "run", "-d", "--name", auth_name, "--restart", "always", *labels,
                    "-v", auth_name + ":" + updater._manifest().PIN_MOUNT_TARGET + ":ro",
                    "--entrypoint", "sleep", "postgres:16", "3600",
                ])
                docker_run([
                    "docker", "run", "-d", "--name", svc_name,
                    "--label", "com.docker.compose.project=" + project,
                    "--label", "com.docker.compose.service=mega2",
                    "--restart", "unless-stopped",
                    "--entrypoint", "sleep", "postgres:16", "3600",
                ])
                local = str(Path(iso) / "local-authority")
                mf = updater._manifest()
                mf.establish_local_authority_record(deployment_id, project, root, mf.DockerClient(),
                                                    environ={"MEGA2_LOCAL_AUTHORITY_DIR": local})
                # Both PostgreSQL fixture images lack the service binary. Mount
                # a test executable only for the network-isolated help runs.
                # Docker still resolves and runs the exact image selected by the CLI.
                old_id = json.loads(docker_run(["docker", "inspect", svc_name]).stdout)[0]["Image"]
                fixture = Path(iso) / "mega2"
                fixture.write_text("""#!/bin/sh
[ "$#" = 3 ] && [ "$1" = service ] && [ "$2" = rebind-storage-identity ] && [ "$3" = --help ] || exit 64
echo 'Usage: mega2 service rebind-storage-identity --database-url-fd --target-server-address --target-server-port --expected-identity-json --mode'
""", encoding="utf-8")
                fixture.chmod(0o755)
                wrapper = Path(iso) / "docker"
                wrapper.write_text("""#!/bin/sh
if [ "$#" = 10 ] && [ "$1 $2 $3 $4 $5 $6" = "run --rm --network none --entrypoint mega2" ]; then
    echo "$7" >> "$MEGA2_FIXTURE.probes"
    shift
    exec "$REAL_DOCKER" run --mount "type=bind,source=$MEGA2_FIXTURE,target=/usr/local/bin/mega2,readonly" "$@"
fi
exec "$REAL_DOCKER" "$@"
""", encoding="utf-8")
                wrapper.chmod(0o755)
                env = {
                    "REAL_DOCKER": shutil.which("docker"),
                    "MEGA2_FIXTURE": str(fixture),
                    "MEGA2_LOCAL_AUTHORITY_DIR": local,
                    "PATH": iso + os.pathsep + os.environ.get("PATH", ""),
                    "HOME": iso,
                    "TMPDIR": iso,
                    "MEGA2_DEPLOY_DIR": iso,
                    "MEGA2_PROJECT": project,
                    "MEGA2_UPDATE_PG_DSN": "postgresql://mega_admin:%s@127.0.0.1:%s/mega" % (password, port),
                    "MEGA2_UPDATE_CANDIDATE_DIGEST": candidate_digest,
                    "MEGA2_UPDATE_MANAGED_DBS": "mega,megaui",
                    "MEGA2_UPDATE_MANAGED_ROLES": "mega_app",
                    "MEGA2_UPDATE_CONTROL_ROLE": "mega_admin",
                    "MEGA2_UPDATE_UNRELATED_DB": "B",
                    "MEGA2_UPDATE_MODE": "megaui",
                    "MEGA2_UPDATE_PSQL_CLIENT": client_name,
                }
                if os.environ.get("DOCKER_CONFIG"):
                    env["DOCKER_CONFIG"] = os.environ["DOCKER_CONFIG"]
                elif Path("/Users/eli/.docker").is_dir():
                    env["DOCKER_CONFIG"] = "/Users/eli/.docker"
                if os.environ.get("DOCKER_HOST"):
                    env["DOCKER_HOST"] = os.environ["DOCKER_HOST"]
                elif Path("/Users/eli/.orbstack/run/docker.sock").exists():
                    env["DOCKER_HOST"] = "unix:///Users/eli/.orbstack/run/docker.sock"
                proc = subprocess.run(
                    [str(BUNDLE), "--non-interactive", "update"],
                    cwd=str(ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                )
                blob = proc.stdout + proc.stderr
                self.assertEqual(proc.returncode, 0, blob)
                probes = fixture.with_suffix(".probes").read_text(encoding="utf-8").splitlines()
                self.assertEqual(probes, [old_id, candidate_id])
                self.assertIn('"updated": true', proc.stdout)
                self.assertNotIn("UPDATE_NOT_YET_ENABLED", blob)
                self.assertNotIn("UPDATE_PLAN_REQUIRED", blob)
                saved = json.loads(manifest.read_text(encoding="utf-8"))
                self.assertEqual(saved["generation"], 4)
                pin = saved["pinned_images"]["mega2"]
                self.assertIsInstance(pin, dict)
                self.assertEqual(pin["image_id"], candidate_id)
                self.assertTrue(pin.get("image_ref"))
                self.assertIsInstance(pin.get("repo_digests"), list)
                current = docker_run([
                    "docker", "image", "inspect",
                    "mega2-active/%s/mega2:current" % project,
                    "--format", "{{.Id}}",
                ])
                self.assertEqual(current.stdout.strip(), candidate_id)
                pin_text = (root / "pinned-images-override.yml").read_text(encoding="utf-8")
                self.assertIn("pull_policy: never", pin_text)
                self.assertEqual(pin_text.count("  website-db-init:"), 1)
                self.assertIn('command: ["/bin/sh", "-c", "exit 0"]', pin_text)
                self.assertFalse((root / "update-fence-state.json").exists())
                listed = docker_run(["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"]).stdout
                self.assertNotIn("mega2-candidate/%s/" % project, listed)
                self.assertNotIn("mega2-rollback/%s/" % project, listed)
                connect = docker_run([
                    "docker", "exec", pg_name, "psql", "-U", "postgres", "-d", "mega", "-At",
                    "-c", "SELECT has_database_privilege('mega_app', 'mega', 'CONNECT')",
                ])
                self.assertEqual(connect.stdout.strip(), "t")
                outbox = docker_run([
                    "docker", "exec", pg_name, "psql", "-U", "mega_admin", "-d", "mega", "-At",
                    "-c", "SELECT payload FROM cl_webhook_outbox",
                ])
                self.assertEqual(outbox.stdout.strip(), "keep")
                inspected = json.loads(docker_run(["docker", "inspect", svc_name]).stdout)[0]
                self.assertTrue(inspected["State"]["Running"])
                self.assertEqual(inspected["Image"], candidate_id)
                self.assertEqual(inspected["HostConfig"]["RestartPolicy"]["Name"], "unless-stopped")
                self.assertEqual(inspected["Config"]["Entrypoint"], ["sleep"])
                self.assertEqual(inspected["Config"]["Cmd"], ["3600"])
            finally:
                docker_run(["docker", "rm", "-fv", pg_name, svc_name, auth_name, client_name], check=False)
                docker_run(["docker", "volume", "rm", "-f", auth_name], check=False)
                listed = docker_run(
                    ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"],
                    check=False,
                ).stdout.splitlines()
                for tag in listed:
                    if project in tag and (
                        tag.startswith("mega2-candidate/")
                        or tag.startswith("mega2-rollback/")
                        or tag.startswith("mega2-active/")
                    ):
                        docker_run(["docker", "rmi", tag], check=False)
                docker_run(["docker", "rm", "-f", client_name], check=False)

    def test_dl77_pending_sync_reenters_through_a_fresh_cli(self):
        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            root = authority_fixture(iso)
            spec, docker, pg = updater.open_world()
            document, fence = arm_commit_evidence(spec, root, pg, docker)
            pending_sync_path(manifest_path(root)).write_text("pending\n", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": iso,
                "TMPDIR": iso,
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            blocked = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", blocked.stdout)
            script = (
                "import os, sys\n"
                "sys.path.insert(0, %r)\n"
                "from deploy_local.py import updater\n"
                "root, project, spec, document = updater._cli_preflight(False)\n"
                "updater._reconcile_pending_sync(root, project)\n"
                "print('RECONCILED')\n"
            ) % str(ROOT / "scripts")
            resumed = subprocess.run(
                [sys.executable, "-I", "-B", "-c", script],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
            self.assertIn("RECONCILED", resumed.stdout)
            self.assertFalse(pending_sync_path(manifest_path(root)).exists())
            self.assertEqual(document["writes_open_tx"], spec["tx_id"])
            self.assertEqual(fence["tx_id"], spec["tx_id"])
            saved = json.loads((root / "deployment-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["writes_open_tx"], spec["tx_id"])
            self.assertTrue((root / "update-fence-state.json").is_file())

    def test_dl77_success_clears_transition_and_keeps_pin(self):
        spec, docker, pg = updater.open_world()
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        docker.tags["mega2-rollback/other/api:tx999"] = spec["old_image_id"]
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            (Path(root) / "rollback-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            (Path(root) / "candidate-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            (Path(root) / "rollback-compose-tx999.yml").write_text("services: {}\n", encoding="utf-8")
            docker.tags["mega2-rollback/mega2/mega2:tx001"] = spec["old_image_id"]
            docker.tags["mega2-candidate/mega2/mega2:tx001"] = spec["candidate_image_id"]
            result = updater.commit_writes_open(spec, root, docker, pg)
            self.assertEqual(result["residue"], [])
            self.assertTrue(result["pin"])
            self.assertFalse(updater.fence_path(root).exists())
            self.assertFalse((Path(root) / "rollback-compose-tx001.yml").exists())
            self.assertFalse((Path(root) / "candidate-compose-tx001.yml").exists())
            self.assertTrue((Path(root) / "rollback-compose-tx999.yml").exists())
            listed = updater._image_ls_map(docker)
            self.assertNotIn("mega2-rollback/mega2/mega2:tx001", listed)
            self.assertNotIn("mega2-candidate/mega2/mega2:tx001", listed)
            self.assertEqual(listed["mega2-rollback/other/api:tx999"], spec["old_image_id"])
            self.assertEqual(listed["other/project:latest"], preserved)
            self.assertTrue((Path(root) / "pinned-images-override.yml").is_file())
            self.assertEqual(listed["mega2-active/mega2/mega2:current"], spec["candidate_image_id"])
            pin = (Path(root) / "pinned-images-override.yml").read_text(encoding="utf-8")
            self.assertIn('command: ["/bin/sh", "-c", "exit 0"]', pin)

    def test_dl77_foreign_latest_change_is_not_attributed(self):
        spec, docker, pg = updater.open_world()
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        original = docker.run

        def mutating(argv=None, *extra):
            result = original(argv, *extra)
            parts = list(argv or []) + list(extra)
            if parts and parts[0] == "tag" and str(parts[-1]).endswith(":current"):
                docker.tags["other/project:latest"] = "sha256:" + ("e" * 64)
            return result

        docker.run = mutating
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            result = updater.commit_writes_open(spec, root, docker, pg)
            self.assertTrue(result["unlocked"])
            self.assertEqual(docker.tags.get("other/project:latest"), "sha256:" + ("e" * 64))

    def test_dl77_own_latest_argv_is_rejected(self):
        spec, docker, pg = updater.open_world()
        original = docker.run

        def mutating(argv=None, *extra):
            result = original(argv, *extra)
            parts = list(argv or []) + list(extra)
            if parts and parts[0] == "tag" and str(parts[-1]).endswith(":current"):
                original(["tag", spec["candidate_image_id"], "mega2-active/mega2/mega2:latest"])
            return result

        docker.run = mutating
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.commit_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "LATEST_TAG_MUTATED")
            self.assertEqual(pg.grants, [])

    def test_dl77_cli_docker_keeps_helpers_and_refuses_foreign_names(self):
        project = "mega2"
        service_id = "a" * 64
        helper_id = "b" * 64
        foreign_id = "c" * 64
        helper_name = "mega2-stage-b-pg-tx001"

        class FakeClient:
            def __init__(self):
                self.calls = []

            def run(self, *args):
                self.calls.append(list(args))
                if args[:2] == ("image", "ls"):
                    return 0, "", ""
                if args[:2] == ("ps", "-aq"):
                    if "label=com.docker.compose.service=mega2" in args:
                        return 0, service_id + "\n", ""
                    return 0, "", ""
                if args[:2] == ("ps", "-a"):
                    if "label=mega2.stage-b" in args:
                        return 0, "%s\t%s\ttx001\n" % (helper_id, helper_name), ""
                    if "label=com.docker.compose.project=" + project in args:
                        return 0, "%s mega2 %s-mega2\n" % (service_id, project), ""
                    return 0, "", ""
                if args and args[0] == "inspect":
                    ref = args[-1]
                    if ref in (service_id, "mega2", project + "-mega2"):
                        payload = {
                            "Id": service_id,
                            "Name": "/" + project + "-mega2",
                            "Image": "sha256:" + ("d" * 64),
                            "State": {"Running": False, "Status": "exited"},
                            "HostConfig": {"RestartPolicy": {"Name": "no"}},
                            "Config": {"Labels": {
                                "com.docker.compose.project": project,
                                "com.docker.compose.service": "mega2",
                            }, "Image": "postgres:16"},
                        }
                        return 0, json.dumps([payload]), ""
                    if ref in (helper_id, helper_name):
                        payload = {
                            "Id": helper_id,
                            "Name": "/" + helper_name,
                            "Image": "sha256:" + ("e" * 64),
                            "State": {"Running": True, "Status": "running"},
                            "HostConfig": {"RestartPolicy": {"Name": "no"}},
                            "Config": {"Labels": {
                                "mega2.project": project,
                                "mega2.stage-b": "tx001",
                            }, "Image": "postgres:16"},
                        }
                        return 0, json.dumps([payload]), ""
                    if ref in (foreign_id, "foreign-mega2"):
                        payload = {
                            "Id": foreign_id,
                            "Name": "/foreign-mega2",
                            "Image": "sha256:" + ("f" * 64),
                            "State": {"Running": True, "Status": "running"},
                            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
                            "Config": {"Labels": {
                                "com.docker.compose.project": "other",
                                "com.docker.compose.service": "mega2",
                            }, "Image": "postgres:16"},
                        }
                        return 0, json.dumps([payload]), ""
                    return 1, "", "no such container"
                if args and args[0] in {"stop", "rm", "start", "update"}:
                    return 0, "", ""
                return 1, "", "unexpected docker call"

        client = FakeClient()
        docker = updater._CliDocker(project, client=client)
        self.assertIn("mega2", docker.containers)
        self.assertIn(helper_name, docker.containers)
        self.assertTrue(docker.containers[helper_name]["running"])
        rc, out, err = docker.run(["inspect", helper_name])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["running"])
        self.assertEqual(payload["restart_policy"], "no")
        stopped = docker.run(["stop", "mega2"])
        self.assertEqual(stopped[0], 0, stopped[2])
        self.assertIn(["stop", service_id], client.calls)
        self.assertNotIn(["stop", "mega2"], client.calls)
        with self.assertRaises(updater.UpdateError) as caught:
            docker.run(["stop", "foreign-mega2"])
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertIn("another project", caught.exception.message)
        self.assertNotIn(["stop", foreign_id], client.calls)
        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            root = authority_fixture(iso)
            spec, _document = updater._cli_spec(root, project, docker)
            names = [item["name"] for item in spec["services"]]
            self.assertEqual(names, ["mega2"])
            self.assertNotIn(helper_name, names)
        unlabeled = "loose-mega2"

        class UnlabeledClient(FakeClient):
            def run(self, *args):
                if args and args[0] == "inspect" and args[-1] == unlabeled:
                    payload = {
                        "Id": "d" * 64,
                        "Name": "/" + unlabeled,
                        "Image": "sha256:" + ("f" * 64),
                        "State": {"Running": True, "Status": "running"},
                        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
                        "Config": {"Labels": {}, "Image": "postgres:16"},
                    }
                    return 0, json.dumps([payload]), ""
                return super().run(*args)

        loose = updater._CliDocker(project, client=UnlabeledClient())
        with self.assertRaises(updater.UpdateError) as missing:
            loose.run(["stop", unlabeled])
        self.assertEqual(missing.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertIn("not owned", missing.exception.message)
        self.assertNotIn(["stop", "d" * 64], loose._client.calls)

    def test_dl77_adoption_guards_remain(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_manifest(root)
            document = json.loads(path.read_text(encoding="utf-8"))
            info = {
                "allowed": True,
                "authority_root": root,
                "op": "update",
                "state": "v1_ready",
                "manifest": dict(document),
            }
            document["challenge_state"] = "fenced"
            path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(manifest.AuthorityError) as caught:
                manifest.record_update_adoption(info, docker=None)
            self.assertEqual(caught.exception.code, "WRITE_AUTHORITY_FENCED")
            document["challenge_state"] = "clean"
            path.write_text(json.dumps(document), encoding="utf-8")
            (Path(root) / "backup-fence-state.json").write_text("{}\n", encoding="utf-8")
            with self.assertRaises(manifest.AuthorityError) as residual:
                manifest.record_update_adoption(info, docker=None)
            self.assertEqual(residual.exception.code, "RESIDUAL_FENCE_STATE")


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl77_update_entry_point_dispatches(self):
        checked = subprocess.run(["bash", str(OPS), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            authority_fixture(iso)
            env = os.environ.copy()
            env["MEGA2_DEPLOY_DIR"] = iso
            env["MEGA2_PROJECT"] = "mega2"
            env["HOME"] = iso
            env["TMPDIR"] = iso
            plain = subprocess.run(
                ["bash", str(OPS), "update", "--dry-run"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", plain.stdout)
            self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
