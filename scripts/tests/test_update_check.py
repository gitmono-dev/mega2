"""DL-32: read-only update check."""
import ast
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import updater


def _isolated_update(argv):
    with tempfile.TemporaryDirectory() as raw:
        home = Path(raw)
        os.chmod(home, 0o700)
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "TMPDIR": str(home),
            "MEGA2_DEPLOY_DIR": str(home),
            "MEGA2_PROJECT": "mega2",
        })
        for key in (
            "MEGA2_UPDATE_PG_DSN",
            "MEGA2_PG_DSN",
            "MEGA2_UPDATE_CANDIDATE_DIGEST",
            "MEGA2_UPDATE_CANDIDATES",
        ):
            env.pop(key, None)
        return subprocess.run(argv, capture_output=True, text=True, env=env)

ROOT = Path(__file__).resolve().parents[2]
DIGEST_A = "sha256:" + ("a" * 64)
DIGEST_B = "sha256:" + ("b" * 64)
DIGEST_C = "sha256:" + ("c" * 64)
INDEX = "sha256:" + ("d" * 64)


def make_container(name, tag=None, digest=None):
    digest = digest or DIGEST_C
    tag = tag or ("genedna/%s:1.4.0" % name)
    return {
        "name": name,
        "tag": tag,
        "repo_digest": digest,
        "image_id": digest,
    }


def base_spec(**overrides):
    official = "services:\n  mega2:\n    image: genedna/mega2:1.4.0\n"
    spec = {
        "project": "mega2",
        "mode": "megaui",
        "registry_kind": "public",
        "release_evidence": [{"mega2": "1.4.0", "megaui": "1.4.0"}],
        "official_compose": official,
        "compose_baseline_sha256": hashlib.sha256(official.encode("utf-8")).hexdigest(),
        "local_override": "",
        "services": [
            make_container("mega2"),
            make_container("megaui", tag="genedna/megaui:1.4.0"),
        ],
    }
    spec.update(overrides)
    return spec


def write_authority(deploy, *, remote=DIGEST_B, baseline=None, official=None, override=None):
    authority = Path(deploy) / "secrets" / "mega2"
    authority.mkdir(parents=True)
    official = official or "services:\n  mega2:\n    image: genedna/mega2:1.4.0\n"
    baseline = baseline or hashlib.sha256(b"moved-baseline").hexdigest()
    manifest = {
        **updater._manifest().new_manifest("dep-check", "mega2", authority),
        "schema_version": 1,
        "project": "mega2",
        "mode": "megaui",
        "platform": "linux/amd64",
        "registry_kind": "public",
        "compose_baseline_sha256": baseline,
        "release_evidence": [{"mega2": "1.4.0", "megaui": "1.4.0"}],
        "pinned_images": {
            "mega2": {
                "image_ref": "genedna/mega2:1.4.0",
                "digest": DIGEST_A,
                "image_id": DIGEST_A,
                "repo_digests": ["genedna/mega2@" + DIGEST_A],
                "platform": "linux/amd64",
            },
            "megaui": {
                "image_ref": "genedna/megaui:1.4.0",
                "digest": DIGEST_A,
                "image_id": DIGEST_A,
                "repo_digests": ["genedna/megaui@" + DIGEST_A],
                "platform": "linux/amd64",
            },
        },
        "services": [{"name": "decoy", "tag": "example/decoy:9.9.9", "repo_digest": DIGEST_C}],
    }
    manifest_path = authority / "deployment-manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (authority / "registry-digests.json").write_text(
        json.dumps({
            "genedna/mega2:1.4.0": remote,
            "genedna/megaui:1.4.0": DIGEST_A,
        }),
        encoding="utf-8",
    )
    (authority / "active-tags.json").write_text('{"mega2":"sha256:kept"}\n', encoding="utf-8")
    (authority / "pinned-images-override.yml").write_text(
        override or "services:\n  mega2:\n    ports: !override []\n",
        encoding="utf-8",
    )
    compose_dir = Path(deploy) / "compose"
    compose_dir.mkdir()
    (compose_dir / "linux-megaui-compose.yml").write_text(official, encoding="utf-8")
    return authority, manifest_path, compose_dir


class Dl32Tests(unittest.TestCase):
    def test_dl32_compares_repo_digest_per_service(self):
        spec = base_spec()
        registry = {
            "genedna/mega2:1.4.0": DIGEST_C,
            "genedna/megaui:1.4.0": DIGEST_B,
        }
        report = updater.update_check(spec, registry=registry)
        self.assertEqual([row["name"] for row in report["services"]], ["mega2", "megaui"])
        self.assertEqual([row["changed"] for row in report["services"]], [False, True])
        self.assertEqual(report["services"][0]["local"], DIGEST_C)
        self.assertEqual(report["services"][1]["remote"], DIGEST_B)
        self.assertEqual(report["services"][0]["status"], "unchanged")
        self.assertEqual(report["services"][1]["status"], "changed")

    def test_dl32_floating_tag_digest_change_marks_update_available(self):
        spec = base_spec()
        changed = updater.update_check(spec, registry={
            "genedna/mega2:1.4.0": DIGEST_B,
            "genedna/megaui:1.4.0": DIGEST_C,
        })
        self.assertTrue(changed["update_available"])
        self.assertTrue(changed["services"][0]["changed"])
        same = updater.update_check(spec, registry={
            "genedna/mega2:1.4.0": DIGEST_C,
            "genedna/megaui:1.4.0": DIGEST_C,
        })
        self.assertFalse(same["update_available"])
        self.assertFalse(same["services"][0]["changed"])

    def test_dl32_missing_remote_is_unavailable_not_current(self):
        report = updater.update_check(base_spec(), registry={})
        row = report["services"][0]
        self.assertFalse(report["update_available"])
        self.assertIsNone(row["remote"])
        self.assertFalse(row["changed"])
        self.assertEqual(row["status"], "unavailable")
        self.assertIn("remote digest evidence is unavailable", row["reason"])

    def test_dl32_missing_local_digest_names_the_local_gap(self):
        spec = base_spec(services=[{"name": "mega2", "tag": "genedna/mega2:1.4.0"}])
        report = updater.update_check(spec, registry={"genedna/mega2:1.4.0": DIGEST_B})
        self.assertEqual(report["services"][0]["status"], "unavailable")
        self.assertIn("local RepoDigest evidence is unavailable", report["services"][0]["reason"])
        self.assertFalse(report["services"][0]["changed"])

    def test_dl32_pinned_images_shadow_an_incidental_services_list(self):
        manifest = {
            "pinned_images": {
                "api": {
                    "image_ref": "r/api:latest",
                    "digest": DIGEST_A,
                    "repo_digests": ["r/api@" + DIGEST_A],
                }
            },
            "services": [{"name": "decoy", "tag": "example/decoy:1.0.0", "repo_digest": DIGEST_C}],
        }
        report = updater.update_check(manifest, registry={"r/api:latest": DIGEST_B})
        self.assertEqual([row["name"] for row in report["services"]], ["api"])
        self.assertEqual(report["services"][0]["local"], DIGEST_A)
        self.assertTrue(report["services"][0]["changed"])

    def test_dl32_compose_baseline_hash_detects_drift(self):
        spec = base_spec()
        stable = updater.update_check(spec)
        self.assertFalse(stable["compose_drift"])
        self.assertEqual(stable["compose_status"], "match")
        drifted = updater.update_check(spec, official_compose="services:\n  other:\n    image: genedna/mega2:1.4.1\n")
        self.assertTrue(drifted["compose_drift"])
        self.assertEqual(drifted["compose_status"], "drift")

    def test_dl32_override_conflicts_listed_when_base_drifts(self):
        spec = base_spec()
        local = "services:\n  mega2:\n    environment: !override {}\n  website-db-init:\n    image: genedna/website:1.4.0\n"
        stable = updater.update_check(spec, local_override=local)
        self.assertEqual(stable["override_conflicts"], [])
        drifted = updater.update_check(
            spec,
            official_compose="services:\n  mega2:\n    image: genedna/mega2:9.9.9\n",
            local_override=local,
        )
        self.assertEqual(drifted["override_conflicts"], ["mega2"])

    def test_dl32_override_tags_cover_flow_anchor_next_line_and_ignore_scalars(self):
        self.assertEqual(updater.services_with_override("services:\n    api:\n        ports: !override []\n"), ["api"])
        self.assertEqual(updater.services_with_override("services:\n  api:\n    image: repo:v1 # !override\n"), [])
        self.assertEqual(updater.services_with_override('services:\n  "api":\n    environment: "!override"\n'), [])
        self.assertEqual(
            updater.services_with_override("services:\n  mega2:\n    image: x\n  megaui: !override\n    image: y\n"),
            ["megaui"],
        )
        self.assertEqual(updater.services_with_override("services:\n  api:\n    command: echo !override\n"), [])
        self.assertEqual(updater.services_with_override("services:\n  api: {ports: !override []}\n"), ["api"])
        self.assertEqual(updater.services_with_override("services:\n  api:\n    ports: &p !override []\n"), ["api"])
        self.assertEqual(updater.services_with_override("services:\n  api:\n    ports:\n      !override []\n"), ["api"])
        block = "services:\n  api:\n    command: |\n      echo: !override []\n"
        self.assertEqual(updater.services_with_override(block), [])

    def test_dl32_megaui_release_pair_requires_both_concrete_versions(self):
        report = updater.update_check(base_spec())
        self.assertEqual(report["pairing"]["status"], "paired")
        self.assertEqual(report["pairing"]["pairs"], [{"mega2": "1.4.0", "megaui": "1.4.0"}])
        floating = base_spec()
        floating["services"][1]["tag"] = "genedna/megaui:latest"
        self.assertEqual(updater.update_check(floating)["pairing"]["status"], "unpaired")
        missing = base_spec(services=[make_container("mega2")])
        self.assertEqual(updater.update_check(missing)["pairing"]["status"], "unpaired")
        pinned = base_spec()
        pinned["services"][0]["tag"] = "genedna/mega2:1.4.0@" + DIGEST_C
        pinned["services"][1]["tag"] = "genedna/megaui:1.4.0@" + DIGEST_C
        self.assertEqual(updater.update_check(pinned)["pairing"]["status"], "paired")
        storage = updater.update_check(base_spec(mode="storage-only"))
        self.assertEqual(storage["pairing"]["status"], "not_applicable")
        self.assertIn("one repository", storage["pairing"]["reason"])

    def test_dl32_ambiguous_and_historical_evidence_is_unpaired(self):
        historical = updater.update_check(base_spec(release_evidence=[{"mega2": "0.9.0", "megaui": "0.9.0"}]))
        self.assertEqual(historical["pairing"]["status"], "unpaired")
        ambiguous = updater.update_check(base_spec(release_evidence=[
            {"mega2": "1.4.0", "megaui": "1.4.0"},
            {"mega2": "1.4.0", "megaui": "1.5.0"},
        ]))
        self.assertEqual(ambiguous["pairing"]["status"], "unpaired")
        self.assertIn("more than one", ambiguous["pairing"]["reason"])
        incomplete = updater.update_check(base_spec(release_evidence=[{"mega2": "1.4.0"}]))
        self.assertEqual(incomplete["pairing"]["status"], "unpaired")

    def test_dl32_private_registry_states_why_public_pairing_is_not_applicable(self):
        report = updater.update_check(base_spec(registry_kind="private"))
        self.assertEqual(report["pairing"]["status"], "not_applicable")
        self.assertIn("private registry", report["pairing"]["reason"])
        self.assertNotIn("skip", report["pairing"]["reason"].lower())
        inferred = base_spec()
        inferred["services"][0]["tag"] = "registry.internal/mega2:1.4.0"
        inferred.pop("registry_kind", None)
        detected = updater.update_check(inferred)
        self.assertEqual(detected["pairing"]["status"], "not_applicable")
        self.assertIn("private", detected["pairing"]["reason"])

    def test_dl32_multiarch_index_resolves_to_the_platform_child(self):
        body = {"manifests": [{"digest": DIGEST_A, "platform": {"os": "linux", "architecture": "amd64"}}]}

        def fetch(_tag):
            return INDEX, body

        self.assertEqual(updater.comparable_remote("genedna/mega2:1.4.0", "linux/amd64", fetch), DIGEST_A)
        self.assertIsNone(updater.comparable_remote("genedna/mega2:1.4.0", "linux/arm64", fetch))

    def test_dl32_check_dry_run_prints_readonly_marker(self):
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = updater.cli(["--non-interactive", "update", "--check", "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("UPDATE_CHECK_READONLY", out.getvalue())
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", out.getvalue() + err.getvalue())

    def test_dl32_cli_rejects_duplicate_and_unknown_tokens(self):
        for args in (
            ["update", "--check", "--check"],
            ["update", "--check", "--bogus"],
            ["update", "--dry-run", "--dry-run"],
            ["--check", "--check"],
        ):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = updater.cli(args)
            self.assertEqual(rc, 2, args)
            self.assertIn("UNKNOWN_ARGUMENT", err.getvalue())
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            os.chmod(home, 0o700)
            saved = {key: os.environ.get(key) for key in ("HOME", "TMPDIR", "MEGA2_DEPLOY_DIR", "MEGA2_PROJECT")}
            os.environ.update({
                "HOME": str(home),
                "TMPDIR": str(home),
                "MEGA2_DEPLOY_DIR": str(home),
                "MEGA2_PROJECT": "mega2",
            })
            err = io.StringIO()
            try:
                with contextlib.redirect_stderr(err):
                    rc = updater.cli(["update"])
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
        self.assertEqual(rc, 2)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", err.getvalue())
        self.assertIn("UPDATE_PRECHECK_FAILED", err.getvalue())

    def test_dl32_authority_manifest_reports_without_writes(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, manifest_path, compose_dir = write_authority(deploy)
            before = manifest_path.read_bytes()
            tags_before = (authority / "active-tags.json").read_bytes()
            env = {
                "MEGA2_DEPLOY_DIR": str(deploy),
                "MEGA2_COMPOSE_DIR": str(compose_dir),
                "MEGA2_UPDATE_CHECK_DOCKER": "1",
            }
            saved = {key: os.environ.get(key) for key in env}
            os.environ.update(env)
            out = io.StringIO()
            err = io.StringIO()
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = updater.cli(["--non-interactive", "update", "--check", "--dry-run"])
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            self.assertEqual(rc, 0, err.getvalue())
            text = out.getvalue()
            self.assertTrue(text.startswith("UPDATE_CHECK_READONLY\n"))
            self.assertIn("service name=mega2", text)
            self.assertIn("status=changed", text)
            self.assertIn("compose_status=drift", text)
            self.assertIn("override_conflicts=mega2", text)
            self.assertIn("pairing status=paired", text)
            self.assertNotIn("decoy", text)
            self.assertEqual(manifest_path.read_bytes(), before)
            self.assertEqual((authority / "active-tags.json").read_bytes(), tags_before)
            self.assertEqual(list(authority.glob("*-fence-state.json")), [])

    def test_dl32_stale_sidecar_does_not_hide_current_official_drift(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(
                deploy,
                baseline=hashlib.sha256(b"services: {}\n").hexdigest(),
                official="services: {api: {image: x}}\n",
            )
            (authority / "official-base-compose.yml").write_text("services: {}\n", encoding="utf-8")
            saved = {key: os.environ.get(key) for key in ("MEGA2_DEPLOY_DIR", "MEGA2_COMPOSE_DIR")}
            os.environ["MEGA2_DEPLOY_DIR"] = str(deploy)
            os.environ["MEGA2_COMPOSE_DIR"] = str(compose_dir)
            try:
                report = updater.run_deployment_check()
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            self.assertEqual(report["compose_status"], "drift")
            self.assertTrue(report["compose_drift"])

    def test_dl32_deployed_template_never_stands_in_for_the_current_one(self):
        """The command runs in the directory that holds the deployed file."""
        old, new, name = b"services: {}\n", b"services: {api: {image: x}}\n", "linux-megaui-compose.yml"
        env = {"MEGA2_OFFICIAL_COMPOSE_DIR": "", "MEGA2_COMPOSE_DIR": "", "MEGA2_INSTALL_ROOT": ""}
        for where in ("deploy", "installer"):
            with self.subTest(where=where), tempfile.TemporaryDirectory() as raw:
                deploy, source = Path(raw) / "deploy", Path(raw) / "source"
                installer = Path(raw) / "installer"
                for path in (deploy, installer, source / "scripts" / "deploy_local" / "py"):
                    path.mkdir(parents=True)
                write_authority(deploy, baseline=hashlib.sha256(old).hexdigest())
                stale = deploy if where == "deploy" else installer
                (stale / name).write_bytes(old)
                module = str(source / "scripts" / "deploy_local" / "py" / "updater.py")
                with mock.patch.dict(os.environ, dict(env, MEGA2_DEPLOY_DIR=str(deploy))), \
                        mock.patch.object(updater, "__file__", module), \
                        mock.patch.object(updater.Path, "cwd", return_value=stale):
                    # Only the deployed bytes exist, and those cannot prove "no drift".
                    alone = updater.run_deployment_check()
                    self.assertEqual(alone["compose_status"], "unavailable")
                    self.assertIsNone(alone["compose_drift"])
                    if where == "deploy":
                        # Naming the deploy directory does not make its copy independent.
                        with mock.patch.dict(os.environ, {"MEGA2_COMPOSE_DIR": str(deploy)}):
                            self.assertEqual(updater.run_deployment_check()["compose_status"], "unavailable")
                    (source / name).write_bytes(new)
                    report = updater.run_deployment_check()
                    self.assertEqual(report["compose_status"], "drift")
                    self.assertEqual(report["override_conflicts"], ["mega2"])
                    # A named source with the same bytes is independent evidence.
                    (source / name).write_bytes(old)
                    self.assertEqual(updater.run_deployment_check()["compose_status"], "match")

    def test_dl32_network_refresh_ignores_a_stale_cache(self):
        spec = base_spec(platform="linux/amd64")
        body = {"manifests": [{"digest": DIGEST_B, "platform": {"os": "linux", "architecture": "amd64"}}]}
        calls = []

        def fetch(tag):
            calls.append(tag)
            return INDEX, body

        saved = os.environ.get("MEGA2_UPDATE_CHECK_NETWORK")
        os.environ["MEGA2_UPDATE_CHECK_NETWORK"] = "1"
        try:
            registry = updater.load_registry([], spec, fetch=fetch)
        finally:
            if saved is None:
                os.environ.pop("MEGA2_UPDATE_CHECK_NETWORK", None)
            else:
                os.environ["MEGA2_UPDATE_CHECK_NETWORK"] = saved
        entry = registry[("genedna/mega2:1.4.0", "linux/amd64")]
        self.assertEqual(entry["digest"], DIGEST_B)
        self.assertIn(DIGEST_B, entry["candidates"])
        self.assertTrue(entry["level_established"])
        self.assertTrue(calls)
        report = updater.update_check(spec, registry=registry)
        self.assertTrue(report["services"][0]["changed"])

    def test_dl32_two_platforms_of_one_tag_keep_their_own_digest(self):
        amd = dict(base_spec(platform="linux/amd64")["services"][0], name="amd", platform="linux/amd64")
        arm = dict(amd, name="arm", platform="linux/arm64")
        body = {"manifests": [
            {"digest": DIGEST_A, "platform": {"os": "linux", "architecture": "amd64"}},
            {"digest": DIGEST_B, "platform": {"os": "linux", "architecture": "arm64"}},
        ]}
        for order in ([amd, arm], [arm, amd]):
            spec = base_spec(platform="linux/amd64", services=order)
            with mock.patch.dict(os.environ, {"MEGA2_UPDATE_CHECK_NETWORK": "1"}):
                registry = updater.load_registry([], spec, fetch=lambda tag: (INDEX, body))
            self.assertEqual(updater._lookup_remote(registry, amd["tag"], "linux/amd64"), DIGEST_A)
            self.assertEqual(updater._lookup_remote(registry, arm["tag"], "linux/arm64"), DIGEST_B)

    def test_dl32_unrelated_log_change_does_not_fail_the_check(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            write_authority(deploy)
            log = deploy / "service.log"
            log.write_text("before\n", encoding="utf-8")
            saved = os.environ.get("MEGA2_DEPLOY_DIR")
            os.environ["MEGA2_DEPLOY_DIR"] = str(deploy)
            try:
                log.write_text("before\nafter\n", encoding="utf-8")
                report = updater.run_deployment_check()
            finally:
                if saved is None:
                    os.environ.pop("MEGA2_DEPLOY_DIR", None)
                else:
                    os.environ["MEGA2_DEPLOY_DIR"] = saved
            self.assertEqual(report["marker"], "UPDATE_CHECK_READONLY")
            self.assertTrue(report["services"])


class BundledEntryTests(unittest.TestCase):
    def _bundle(self, args, env):
        script = ROOT / "deploy-local.sh"
        return subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(ROOT),
            timeout=60,
        )

    def _env(self, home, deploy=None):
        env = os.environ.copy()
        env["HOME"] = str(home)
        env["TMPDIR"] = str(home)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("MEGA2_UPDATE_CHECK_NETWORK", None)
        if deploy is None:
            env.pop("MEGA2_DEPLOY_DIR", None)
        else:
            env["MEGA2_DEPLOY_DIR"] = str(deploy)
        return env

    def test_dl32_bundled_check_prints_readonly_and_plain_update_stays_closed(self):
        with tempfile.TemporaryDirectory() as raw, tempfile.TemporaryDirectory() as tmp_dir:
            home = Path(raw)
            env = self._env(home, home)
            env["TMPDIR"] = tmp_dir
            checked = self._bundle(["--non-interactive", "update", "--check", "--dry-run"], env)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
            self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
            plain = self._bundle(["--non-interactive", "update"], env)
            self.assertNotEqual(plain.returncode, 0)
            self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
            self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)

    def test_dl32_bundled_check_reads_the_authority_manifest(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            deploy = home / "deploy"
            deploy.mkdir()
            authority, manifest_path, compose_dir = write_authority(deploy)
            before = manifest_path.read_bytes()
            env = self._env(home, deploy)
            env["MEGA2_COMPOSE_DIR"] = str(compose_dir)
            checked = self._bundle(["update", "--check"], env)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
            self.assertIn("service name=mega2", checked.stdout)
            self.assertIn("status=changed", checked.stdout)
            self.assertIn("override_conflicts=mega2", checked.stdout)
            self.assertEqual(manifest_path.read_bytes(), before)
            self.assertEqual(list(authority.glob("*-fence-state.json")), [])

    def test_dl32_shell_adapter_keeps_the_strict_parser(self):
        sh = ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("MEGA2_DEPLOY_DIR", None)
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True, env=env)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        duplicate = subprocess.run(
            ["bash", str(sh), "update", "--check", "--check"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(duplicate.returncode, 2, duplicate.stdout)
        self.assertIn("UNKNOWN_ARGUMENT", duplicate.stderr)


class GuardTests(unittest.TestCase):
    def test_dl32_card_tests_have_no_skip_and_every_method_asserts(self):
        source = Path(__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        banned = {"skip", "skip" + "If", "skip" + "Unless", "Skip" + "Test"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                self.assertNotIn(node.id, banned)
            if isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, banned)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name.startswith("test_"):
                        asserts = [
                            child for child in ast.walk(item)
                            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                            and child.func.attr.startswith("assert")
                        ]
                        self.assertTrue(asserts, item.name)


if __name__ == "__main__":
    unittest.main()
