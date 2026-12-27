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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import manifest, updater

ROOT = Path(__file__).resolve().parents[2]
DIGEST_A = "sha256:" + ("a" * 64)
DIGEST_B = "sha256:" + ("b" * 64)
DIGEST_C = "sha256:" + ("c" * 64)
INDEX = "sha256:" + ("d" * 64)
HEX_A = "a" * 64
HEX_B = "b" * 64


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


def write_authority(deploy, *, remote=DIGEST_B, baseline=None, official=None, override=None,
                    project="mega2", manifest_overrides=None):
    authority = Path(deploy) / "secrets" / project
    authority.mkdir(parents=True, exist_ok=True)
    official = official or "services:\n  mega2:\n    image: genedna/mega2:1.4.0\n"
    baseline = baseline or hashlib.sha256(b"moved-baseline").hexdigest()
    document = {
        "schema_version": 1,
        "deployment_id": "dep-dl32",
        "project": project,
        "authority_root": str(authority),
        "generation": 0,
        "authority_tx_id": 0,
        "challenge_state": "clean",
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
    if manifest_overrides:
        document.update(manifest_overrides)
    manifest_path = authority / "deployment-manifest.json"
    manifest_path.write_text(json.dumps(document), encoding="utf-8")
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
    compose_dir.mkdir(exist_ok=True)
    (compose_dir / "linux-megaui-compose.yml").write_text(official, encoding="utf-8")
    return authority, manifest_path, compose_dir


class EnvGuard:
    """Set environment keys for the duration of a block."""

    def __init__(self, **values):
        self.values = values
        self.saved = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = str(value)
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False


class RecordingDocker:
    """Records every argv the read-only check hands to Docker."""

    def __init__(self, present=True):
        self.calls = []
        self.present = present

    def __call__(self, argv):
        self.calls.append(list(argv))
        return 0 if self.present else 1


class FakeDocker:
    """Minimal docker CLI adapter for the production pin writer."""

    def __init__(self, images):
        self.images = dict(images)
        self.calls = []

    def run(self, *args):
        argv = tuple(str(item) for item in args)
        self.calls.append(argv)
        if argv[:2] == ("image", "inspect"):
            data = self.images.get(argv[2])
            if data is None:
                return 1, "", "no such image"
            return 0, json.dumps([data]), ""
        return 0, "", ""


class FakeRegistry:
    def __init__(self, digests):
        self.digests = dict(digests)
        self.calls = []

    def resolve(self, repo, platform):
        self.calls.append((repo, platform))
        return self.digests[repo]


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
        self.assertIsNone(report["update_available"])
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
        self.assertIsNone(report["update_available"])

    def test_dl32_all_unavailable_is_not_reported_as_no_update(self):
        report = updater.update_check(base_spec(), registry={})
        self.assertIsNone(report["update_available"])
        rendered = updater.render_report(report)
        self.assertIn("update_available=unavailable", rendered)
        empty = updater._empty_report("deployment manifest evidence is unavailable")
        self.assertIsNone(empty["update_available"])
        self.assertIn("update_available=unavailable", updater.render_report(empty))

    def test_dl32_pinned_images_shadow_an_incidental_services_list(self):
        manifest_doc = {
            "pinned_images": {
                "api": {
                    "image_ref": "r/api:latest",
                    "digest": DIGEST_A,
                    "repo_digests": ["r/api@" + DIGEST_A],
                }
            },
            "services": [{"name": "decoy", "tag": "example/decoy:1.0.0", "repo_digest": DIGEST_C}],
        }
        report = updater.update_check(manifest_doc, registry={"r/api:latest": DIGEST_B})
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

    def test_dl32_override_scanner_handles_flow_services_and_block_blank_lines(self):
        self.assertEqual(
            updater.services_with_override("services: {api: {ports: !override []}}"),
            ["api"],
        )
        self.assertEqual(
            updater.services_with_override("services: {api: {u: http://x#y, ports: !override []}, web: {}}"),
            ["api"],
        )
        self.assertEqual(
            updater.services_with_override('services: {"api": {ports: "!override"}}'),
            [],
        )
        blank_block = "services:\n  api:\n    command: |\n      echo ok\n\n      ports: !override []\n"
        self.assertEqual(updater.services_with_override(blank_block), [])
        comment = "services:\n  api:\n    image: repo:v1#notacomment\n    ports: !override []\n"
        self.assertEqual(updater.services_with_override(comment), ["api"])

    def test_dl32_override_scan_covers_the_installer_compose_file(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(
                deploy,
                override="services:\n  mega2:\n    image: x\n",
            )
            gateway = deploy / "gateway"
            gateway.mkdir()
            (gateway / "deploy-local.compose.yml").write_text(
                "services:\n  mega2:\n    ports: !override []\n",
                encoding="utf-8",
            )
            (authority / "dlwb-override.yml").write_text(
                "services:\n  megaui-next:\n    volumes: !override []\n",
                encoding="utf-8",
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_GATEWAY_DIR=str(gateway),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["compose_status"], "drift")
            self.assertEqual(sorted(report["override_conflicts"]), ["mega2", "megaui-next"])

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

    def test_dl32_private_sidecar_mirror_does_not_disable_public_pairing(self):
        spec = base_spec()
        spec.pop("registry_kind", None)
        spec["services"] = [
            make_container("mega2"),
            make_container("megaui-next", tag="genedna/megaui:1.4.0"),
            {"name": "redis", "tag": "registry.internal/redis:7.4", "repo_digest": DIGEST_C},
        ]
        report = updater.update_check(spec)
        self.assertEqual(report["pairing"]["status"], "paired")
        self.assertEqual(updater.infer_registry_kind(spec), "public")

    def test_dl32_stock_megaui_service_names_select_megaui_mode(self):
        spec = base_spec()
        spec.pop("mode", None)
        spec["services"] = [
            make_container("mega2"),
            make_container("megaui-next", tag="genedna/megaui:1.4.0"),
            make_container("website-db-init", tag="genedna/website:1.4.0"),
        ]
        self.assertEqual(updater._deployment_mode(spec), "megaui")
        report = updater.update_check(spec)
        self.assertEqual(report["pairing"]["status"], "paired")
        renamed = base_spec()
        renamed.pop("mode", None)
        renamed["services"] = [
            make_container("mega2"),
            {"name": "ui", "tag": "genedna/megaui:1.4.0", "repo_digest": DIGEST_C},
        ]
        self.assertEqual(updater._deployment_mode(renamed), "megaui")
        storage = base_spec()
        storage.pop("mode", None)
        storage["services"] = [make_container("mega2")]
        self.assertEqual(updater._deployment_mode(storage), "storage-only")

    def test_dl32_multiarch_index_resolves_to_the_platform_child(self):
        body = {"manifests": [{"digest": DIGEST_A, "platform": {"os": "linux", "architecture": "amd64"}}]}

        def fetch(_tag):
            return INDEX, body

        self.assertEqual(updater.comparable_remote("genedna/mega2:1.4.0", "linux/amd64", fetch), DIGEST_A)
        self.assertIsNone(updater.comparable_remote("genedna/mega2:1.4.0", "linux/arm64", fetch))

    def test_dl32_index_level_pin_matches_the_remote_index(self):
        body = {"manifests": [{"digest": DIGEST_B, "platform": {"os": "linux", "architecture": "arm64"}}]}

        def fetch(_tag):
            return INDEX, body

        spec = base_spec(services=[
            {"name": "mega2", "tag": "genedna/mega2:1.4.0", "repo_digest": INDEX, "platform": "linux/arm64"},
        ])
        with EnvGuard(MEGA2_UPDATE_CHECK_NETWORK="1"):
            registry = updater.load_registry([], spec, fetch=fetch)
        report = updater.update_check(spec, registry=registry)
        self.assertEqual(report["services"][0]["status"], "unchanged")
        self.assertFalse(report["update_available"])

    def test_dl32_cross_platform_pin_is_not_a_false_update(self):
        body = {"manifests": [
            {"digest": DIGEST_A, "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": DIGEST_B, "platform": {"os": "linux", "architecture": "amd64"}},
        ]}

        def fetch(_tag):
            return INDEX, body

        spec = base_spec(platform="linux/amd64", services=[
            {"name": "mega2", "tag": "genedna/mega2:1.4.0", "repo_digest": DIGEST_A, "platform": "linux/arm64"},
        ])
        with EnvGuard(MEGA2_UPDATE_CHECK_NETWORK="1"):
            registry = updater.load_registry([], spec, fetch=fetch)
        report = updater.update_check(spec, registry=registry)
        self.assertEqual(report["services"][0]["status"], "unchanged")
        self.assertFalse(report["update_available"])

    def test_dl32_unknown_pin_platform_is_unavailable(self):
        body = {"manifests": [
            {"digest": DIGEST_A, "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": DIGEST_B, "platform": {"os": "linux", "architecture": "amd64"}},
        ]}

        def fetch(_tag):
            return INDEX, body

        spec = {"services": [
            {"name": "mega2", "tag": "genedna/mega2:1.4.0", "repo_digest": DIGEST_C},
        ]}
        with EnvGuard(MEGA2_UPDATE_CHECK_NETWORK="1"):
            registry = updater.load_registry([], spec, fetch=fetch)
        report = updater.update_check(spec, registry=registry)
        row = report["services"][0]
        self.assertEqual(row["status"], "unavailable")
        self.assertFalse(row["changed"])
        self.assertIn("comparison level cannot be established", row["reason"])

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
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = updater.cli(["update"])
        self.assertEqual(rc, 2)
        self.assertIn("UPDATE_NOT_YET_ENABLED", err.getvalue())

    def test_dl32_authority_manifest_reports_without_writes(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, manifest_path, compose_dir = write_authority(deploy)
            before = manifest_path.read_bytes()
            tags_before = (authority / "active-tags.json").read_bytes()
            recorder = RecordingDocker()
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_DOCKER="1",
                MEGA2_UPDATE_CHECK_NETWORK=None,
            ):
                report = updater.run_deployment_check(docker_run=recorder)
            self.assertEqual(report["marker"], "UPDATE_CHECK_READONLY")
            text = updater.render_report(report)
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
            self.assertEqual(recorder.calls, [
                ["docker", "image", "inspect", DIGEST_A],
                ["docker", "image", "inspect", DIGEST_A],
            ])
            for call in recorder.calls:
                self.assertEqual(call[:3], ["docker", "image", "inspect"])

    def test_dl32_stale_sidecar_does_not_hide_current_official_drift(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(
                deploy,
                baseline=hashlib.sha256(b"services: {}\n").hexdigest(),
                official="services: {api: {image: x}}\n",
            )
            (authority / "official-base-compose.yml").write_text("services: {}\n", encoding="utf-8")
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["compose_status"], "drift")
            self.assertTrue(report["compose_drift"])

    def test_dl32_network_refresh_ignores_a_stale_cache(self):
        spec = base_spec(platform="linux/amd64")
        body = {"manifests": [{"digest": DIGEST_B, "platform": {"os": "linux", "architecture": "amd64"}}]}
        calls = []

        def fetch(tag):
            calls.append(tag)
            return INDEX, body

        with EnvGuard(MEGA2_UPDATE_CHECK_NETWORK="1"):
            registry = updater.load_registry([], spec, fetch=fetch)
        self.assertEqual(registry["genedna/mega2:1.4.0"]["digest"], DIGEST_B)
        self.assertTrue(calls)
        report = updater.update_check(spec, registry=registry)
        self.assertTrue(report["services"][0]["changed"])

    def test_dl32_unrelated_log_change_does_not_fail_the_check(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            write_authority(deploy)
            log = deploy / "service.log"
            log.write_text("before\n", encoding="utf-8")
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                log.write_text("before\nafter\n", encoding="utf-8")
                report = updater.run_deployment_check()
            self.assertEqual(report["marker"], "UPDATE_CHECK_READONLY")
            self.assertTrue(report["services"])
            self.assertNotIn("concurrent_change", report)

    def test_dl32_project_scope_selects_the_saved_project(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            write_authority(deploy, project="mega2", remote=DIGEST_A)
            blue_authority, _manifest, compose_dir = write_authority(
                deploy,
                project="blue",
                remote=DIGEST_B,
                override="services:\n  mega2:\n    image: x\n",
            )
            (deploy / "deploy-state.json").write_text(
                json.dumps({"deployment": {"project_name": "blue"}}),
                encoding="utf-8",
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["services"][0]["name"], "mega2")
            self.assertEqual(report["services"][0]["status"], "changed")
            self.assertEqual(report["pairing"]["status"], "paired")
            self.assertTrue(str(blue_authority).endswith("secrets/blue"))
            self.assertEqual(report["override_conflicts"], [])

    def test_dl32_manifest_identity_mismatch_is_refused(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(
                deploy,
                project="mega2",
                manifest_overrides={"project": "blue"},
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.run_deployment_check()
            self.assertEqual(caught.exception.code, "UPDATE_CHECK_EVIDENCE")
            self.assertEqual(authority.name, "mega2")

    def test_dl32_authority_root_mismatch_is_refused(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            _authority, _manifest, compose_dir = write_authority(
                deploy,
                manifest_overrides={"authority_root": str(deploy / "elsewhere")},
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.run_deployment_check()
            self.assertEqual(caught.exception.code, "UPDATE_CHECK_EVIDENCE")

    def test_dl32_legacy_manifest_only_when_authority_absent(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            legacy = deploy / "deployment-manifest.json"
            legacy.write_text(json.dumps({
                "schema_version": 1,
                "deployment_id": "dep-legacy",
                "project": "mega2",
                "authority_root": str(deploy),
                "generation": 0,
                "authority_tx_id": 0,
                "challenge_state": "clean",
                "mode": "storage-only",
                "pinned_images": {
                    "mega2": {
                        "image_ref": "genedna/mega2:1.4.0",
                        "digest": DIGEST_A,
                        "repo_digests": ["genedna/mega2@" + DIGEST_A],
                        "platform": "linux/amd64",
                    }
                },
            }), encoding="utf-8")
            (deploy / "registry-digests.json").write_text(
                json.dumps({"genedna/mega2:1.4.0": DIGEST_A}), encoding="utf-8"
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["services"][0]["status"], "unchanged")
            authority = deploy / "secrets" / "mega2"
            authority.mkdir(parents=True)
            (authority / "deployment-manifest.json").write_text(legacy.read_text(encoding="utf-8"), encoding="utf-8")
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.run_deployment_check()
            self.assertEqual(caught.exception.code, "UPDATE_CHECK_EVIDENCE")

    def test_dl32_corrupt_manifest_refuses_instead_of_reporting_no_update(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority = deploy / "secrets" / "mega2"
            authority.mkdir(parents=True)
            (authority / "deployment-manifest.json").write_text("{not json", encoding="utf-8")
            with EnvGuard(MEGA2_DEPLOY_DIR=str(deploy), MEGA2_UPDATE_CHECK_NETWORK=None):
                err = io.StringIO()
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = updater.cli(["update", "--check"])
            self.assertEqual(rc, 2)
            self.assertIn("UPDATE_CHECK_EVIDENCE", err.getvalue())
            self.assertNotIn("update_available=false", out.getvalue())

    def test_dl32_production_writer_evidence_drives_the_check(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority = deploy / "secrets" / "blue"
            authority.mkdir(parents=True)
            (deploy / "deploy-state.json").write_text(
                json.dumps({"deployment": {"project_name": "blue"}}), encoding="utf-8"
            )
            deployed_compose = deploy / "deployed-base-compose.yml"
            deployed_compose.write_text("services:\n  mega2:\n    image: genedna/mega2:1.4.0\n", encoding="utf-8")
            official_dir = deploy / "official"
            official_dir.mkdir()
            (official_dir / "linux-megaui-compose.yml").write_text(
                "services:\n  mega2:\n    image: genedna/mega2:1.5.0\n", encoding="utf-8"
            )
            docker = FakeDocker({
                "genedna/mega2@sha256:" + HEX_A: {"Id": HEX_B, "RepoDigests": []},
                "genedna/megaui@sha256:" + HEX_A: {"Id": HEX_B, "RepoDigests": []},
            })
            registry = FakeRegistry({"genedna/mega2": HEX_A, "genedna/megaui": HEX_A})
            doc = manifest.new_manifest("dep-writer", "blue", str(authority), now="2026-01-01T00:00:00Z")
            manifest.prepare_first_deploy_pins(
                {"mega2": "genedna/mega2:1.4.0", "megaui-next": "genedna/megaui:1.4.0"},
                project="blue",
                authority_root=authority,
                manifest_doc=doc,
                docker=docker,
                registry=registry,
                platform="linux/arm64",
                policy="always",
                tx_id="tx-writer",
                base_compose=str(deployed_compose),
                mode="megaui",
                registry_kind="public",
                release_evidence=[{"mega2": "1.4.0", "megaui": "1.4.0"}],
                now="2026-01-01T00:01:00Z",
                fsync_parent=lambda path: None,
            )
            written = json.loads((authority / "deployment-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(written["pinned_images"]["mega2"]["platform"], "linux/arm64")
            self.assertEqual(
                written["compose_baseline_sha256"],
                hashlib.sha256(deployed_compose.read_bytes()).hexdigest(),
            )
            self.assertTrue((authority / "compose-baseline.sha256").is_file())
            self.assertTrue((authority / "official-base-compose.yml").is_file())
            (authority / "registry-digests.json").write_text(
                json.dumps({
                    "genedna/mega2:1.4.0": "sha256:" + HEX_A,
                    "genedna/megaui:1.4.0": "sha256:" + HEX_A,
                }),
                encoding="utf-8",
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_OFFICIAL_COMPOSE_DIR=str(official_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual([row["name"] for row in report["services"]], ["mega2", "megaui-next"])
            self.assertEqual([row["status"] for row in report["services"]], ["unchanged", "unchanged"])
            self.assertFalse(report["update_available"])
            self.assertEqual(report["compose_status"], "drift")
            self.assertTrue(report["compose_drift"])
            self.assertEqual(report["pairing"]["status"], "paired")

    def test_dl32_macos_template_is_selected_for_a_darwin_deployment(self):
        self.assertEqual(updater._official_name("megaui", "darwin/arm64"), "macos-orbstack-megaui-compose.yml")
        self.assertEqual(updater._official_name("storage-only", "linux/amd64"), "linux-storage-only-compose.yml")
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(
                deploy,
                manifest_overrides={
                    "platform": "darwin/arm64",
                    "compose_baseline_sha256": hashlib.sha256(
                        b"services:\n  mega2:\n    image: genedna/mega2:1.4.0\n"
                    ).hexdigest(),
                },
                official="services:\n  mega2:\n    image: genedna/mega2:1.4.0\n",
            )
            macos = deploy / "official"
            macos.mkdir()
            (macos / "macos-orbstack-megaui-compose.yml").write_text(
                "services:\n  mega2:\n    image: genedna/mega2:1.5.0\n", encoding="utf-8"
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_OFFICIAL_COMPOSE_DIR=str(macos),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["compose_status"], "drift")
            self.assertTrue(report["compose_drift"])
            self.assertTrue(str(authority).endswith("secrets/mega2"))

    def test_dl32_fallback_evidence_paths(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(
                deploy,
                manifest_overrides={
                    "compose_baseline_sha256": None,
                    "release_evidence": [],
                    "mode": "",
                    "platform": "darwin/arm64",
                },
            )
            (authority / "compose-baseline.sha256").write_text(
                hashlib.sha256(b"baseline-sidecar").hexdigest() + "\n", encoding="utf-8"
            )
            (authority / "release-evidence.json").write_text(
                json.dumps([{"mega2": "1.4.0", "megaui": "1.4.0"}]), encoding="utf-8"
            )
            macos = deploy / "official"
            macos.mkdir()
            (macos / "macos-orbstack-megaui-compose.yml").write_text(
                "services:\n  mega2:\n    image: genedna/mega2:1.4.0\n", encoding="utf-8"
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_OFFICIAL_COMPOSE_DIR=str(macos),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["compose_status"], "drift")
            self.assertEqual(report["pairing"]["status"], "paired")

    def test_dl32_official_sidecar_hash_is_used_when_no_recorded_baseline(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(
                deploy,
                manifest_overrides={"compose_baseline_sha256": None},
                official="services:\n  mega2:\n    image: genedna/mega2:1.4.0\n",
            )
            stored = "services:\n  mega2:\n    image: genedna/mega2:1.4.0\n"
            (authority / "official-base-compose.yml").write_text(stored, encoding="utf-8")
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["compose_status"], "match")
            self.assertFalse(report["compose_drift"])

    def test_dl32_bounded_reads_reject_oversized_evidence(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(deploy)
            oversized = deploy / "oversized.json"
            oversized.write_text(" " * (updater._READ_LIMIT * 4), encoding="utf-8")
            with self.assertRaises(updater.UpdateError) as caught:
                updater._read_bytes(oversized)
            self.assertEqual(caught.exception.code, "UPDATE_CHECK_EVIDENCE")
            entry = updater._snapshot_entry(oversized)
            self.assertEqual(entry["read"], updater._READ_LIMIT + 1)
            self.assertEqual(entry["size"], updater._READ_LIMIT * 4)
            (authority / "active-tags.json").write_text(
                " " * (updater._READ_LIMIT * 4), encoding="utf-8"
            )
            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check()
            self.assertEqual(report["marker"], "UPDATE_CHECK_READONLY")

    def test_dl32_concurrent_change_is_reported_not_attributed_to_the_check(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(deploy)
            target = authority / "active-tags.json"

            def during():
                subprocess.run(
                    [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write('x')", str(target)],
                    check=True,
                )

            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check(during=during)
            self.assertIn(str(target), report["concurrent_change"])
            self.assertEqual(report["marker"], "UPDATE_CHECK_READONLY")

    def test_dl32_new_fence_file_is_observed_at_the_end(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(deploy)

            def during():
                subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        "import sys; open(sys.argv[1], 'w').write('{}')",
                        str(authority / "restore-fence-state.json"),
                    ],
                    check=True,
                )

            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                report = updater.run_deployment_check(during=during)
            self.assertIn(str(authority / "restore-fence-state.json"), report["concurrent_change"])

    def test_dl32_self_write_is_detected_as_mutation(self):
        with tempfile.TemporaryDirectory() as raw:
            deploy = Path(raw)
            authority, _manifest, compose_dir = write_authority(deploy)
            target = authority / "active-tags.json"

            def during():
                with target.open("a", encoding="utf-8") as handle:
                    handle.write("x")

            with EnvGuard(
                MEGA2_DEPLOY_DIR=str(deploy),
                MEGA2_COMPOSE_DIR=str(compose_dir),
                MEGA2_UPDATE_CHECK_NETWORK=None,
                MEGA2_UPDATE_CHECK_DOCKER=None,
            ):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.run_deployment_check(during=during)
            self.assertEqual(caught.exception.code, "UPDATE_CHECK_MUTATED")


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
        env.pop("MEGA2_UPDATE_CHECK_DOCKER", None)
        env.pop("MEGA2_OFFICIAL_COMPOSE_DIR", None)
        env.pop("MEGA2_GATEWAY_DIR", None)
        if deploy is None:
            env.pop("MEGA2_DEPLOY_DIR", None)
        else:
            env["MEGA2_DEPLOY_DIR"] = str(deploy)
        return env

    def test_dl32_bundled_check_prints_readonly_and_plain_update_stays_closed(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            env = self._env(home, home)
            checked = self._bundle(["--non-interactive", "update", "--check", "--dry-run"], env)
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
            self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
            plain = self._bundle(["--non-interactive", "update"], env)
            self.assertNotEqual(plain.returncode, 0)
            self.assertIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)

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
        env.pop("MEGA2_UPDATE_CHECK_NETWORK", None)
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
        banned = {"skip", "skipIf", "skipUnless", "SkipTest"}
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
