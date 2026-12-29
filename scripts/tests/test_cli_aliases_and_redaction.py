import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import options_schema as schema


STAGE = Path(__file__).resolve().parents[2]
SCRIPT = STAGE / "deploy-local.sh"


class CliSubcommandGateTests(unittest.TestCase):
    def invoke(self, args, stage=5, unlocked=None, handlers=None, environ=None, wizard=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = app.cli_main(
            args,
            stage=stage,
            unlocked=unlocked,
            handlers=handlers,
            environ=environ or {},
            stdout=stdout,
            stderr=stderr,
            wizard=wizard,
        )
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_dl42_all_19_legacy_aliases_are_registered(self):
        expected = {
            "MEGA2_DEPLOY_LANG", "NO_COLOR", "MEGA2_COMPOSE_REF", "MEGA2_COMPOSE_BASE_URL",
            "MEGA2_DEPLOY_DIR", "MEGA2_DEPLOY_PULL_POLICY", "MEGA2_DATA_DIR",
            "MEGA2_RUSTFS_DIR", "MEGA2_POSTGRES_DIR", "MEGA2_REDIS_DIR",
            "MEGA2_MEGA2_DATA_DIR", "MEGA2_TEST_ACCOUNT", "MEGA2_TEST_USER",
            "MEGA2_TEST_EMAIL", "MEGA2_TEST_PASSWORD", "MEGA2_TEST_SSH_PUBKEY",
            "MEGA2_SSH_ENABLED", "MEGA2_SSH_PORT", "MEGA2_OCI_MAX_LAYER_SIZE",
        }
        self.assertEqual(len(expected), 19)
        self.assertEqual(set(schema.LEGACY_ENV_ALIASES), expected)
        declared = {alias for item in schema.OPTIONS.values() for alias in item["aliases"]}
        self.assertTrue(expected <= declared)
        self.assertEqual(set(schema.LEGACY_ENV_VALIDATORS), expected)
        self.assertEqual(schema.LEGACY_ENV_ALIASES["MEGA2_OCI_MAX_LAYER_SIZE"], "oci.max_upload_chunk_bytes")
        self.assertTrue(schema.OPTIONS["test.password"]["secret"])

    def test_dl42_environment_values_have_env_provenance_and_derived_paths(self):
        legacy_env = dict(schema.VALID_LEGACY_ENV)
        legacy_env.update({
            "MEGA2_DEPLOY_LANG": "en",
            "MEGA2_DEPLOY_DIR": "/tmp/m2-test",
            "MEGA2_DEPLOY_PULL_POLICY": "missing",
            "MEGA2_OCI_MAX_LAYER_SIZE": "64M",
            "NO_COLOR": "anything",
        })
        state = schema.load_state(environ=legacy_env)
        self.assertEqual(state["values"]["ui.lang"], "en")
        self.assertEqual(state["provenance"]["ui.lang"], "env")
        self.assertEqual(state["values"]["deployment.deploy_dir"], "/tmp/m2-test")
        self.assertEqual(state["values"]["images.pull_policy"], "missing")
        self.assertEqual(state["values"]["oci.max_upload_chunk_bytes"], 67108864)
        self.assertEqual(state["provenance"]["oci.max_upload_chunk_bytes"], "env")
        self.assertEqual(state["values"]["paths.secrets_dir"], "/tmp/m2-test/secrets/mega2")
        self.assertTrue(state["values"]["ui.no_color"])
        self.assertEqual(state["provenance"]["ui.no_color"], "env")

        empty_no_color = schema.load_state(environ={"NO_COLOR": ""})
        self.assertFalse(empty_no_color["values"]["ui.no_color"])
        self.assertEqual(empty_no_color["provenance"]["ui.no_color"], "default")
        self.assertFalse(schema.LEGACY_ENV_VALIDATORS["NO_COLOR"](""))
        self.assertTrue(schema.LEGACY_ENV_VALIDATORS["NO_COLOR"]("anything"))
        with self.assertRaises(schema.ConfigError) as ctx_nc_ctrl:
            schema.load_state(environ={"NO_COLOR": "1\n"})
        self.assertEqual(ctx_nc_ctrl.exception.code, "CONTROL_CHARACTER")
        with self.assertRaises(schema.ConfigError) as ctx_nc_sur:
            schema.load_state(environ={"NO_COLOR": "\ud800"})
        self.assertEqual(ctx_nc_sur.exception.code, "INVALID_VALUE")

    def test_dl42_every_secret_is_redacted_including_environment_password(self):
        secret = "legacy-password-not-for-output"
        rc, out, err = self.invoke(["--print-config"], environ={"MEGA2_TEST_PASSWORD": secret})
        self.assertEqual(rc, 0, err)
        self.assertNotIn(secret, out)
        document = json.loads(out)
        for key, item in schema.OPTIONS.items():
            if item["secret"]:
                with self.subTest(key=key):
                    self.assertEqual(document["values"][key], "<redacted>")
        self.assertEqual(document["provenance"]["test.password"], "env")
        rc2, out2, _ = self.invoke(["config", "show"], environ={"MEGA2_TEST_PASSWORD": secret})
        self.assertEqual(rc2, 0)
        self.assertEqual(out, out2)

    def test_dl42_exact_13_gates_fail_closed_at_initial_stage(self):
        expected = {
            "REVERSIBLE_WRITE_NOT_YET_ENABLED", "BACKUP_NOT_YET_ENABLED",
            "BACKUP_VERIFY_NOT_YET_ENABLED", "RESTORE_NOT_YET_ENABLED",
            "UPDATE_CHECK_NOT_YET_ENABLED", "UPDATE_NOT_YET_ENABLED",
            "MIGRATE_UNFREEZE_NOT_YET_ENABLED", "MIGRATE_EXPORT_NOT_YET_ENABLED",
            "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", "MIGRATE_DRILL_NOT_YET_ENABLED",
            "MIGRATE_TARGET_NOT_YET_ENABLED", "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED",
            "MIGRATE_CUTOVER_NOT_YET_ENABLED",
        }
        self.assertEqual(len(expected), 13)
        self.assertEqual({gate.code for gate in app.GATE_REGISTRY}, expected)
        routes = {
            "REVERSIBLE_WRITE_NOT_YET_ENABLED": ["test", "--mode=reversible-write"],
            "BACKUP_NOT_YET_ENABLED": ["backup"],
            "BACKUP_VERIFY_NOT_YET_ENABLED": ["backup", "verify"],
            "RESTORE_NOT_YET_ENABLED": ["restore", "--confirm-destroy"],
            "UPDATE_CHECK_NOT_YET_ENABLED": ["update", "--check"],
            "UPDATE_NOT_YET_ENABLED": ["update"],
            "MIGRATE_UNFREEZE_NOT_YET_ENABLED": ["migrate", "unfreeze"],
            "MIGRATE_EXPORT_NOT_YET_ENABLED": ["migrate", "export", "--intent=drill", "--quiesce-briefly"],
            "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED": ["migrate", "unfreeze", "--revoke-receipt"],
            "MIGRATE_DRILL_NOT_YET_ENABLED": ["migrate", "import", "--intent=drill"],
            "MIGRATE_TARGET_NOT_YET_ENABLED": ["migrate", "prepare-target"],
            "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED": ["migrate", "revoke-cutover"],
            "MIGRATE_CUTOVER_NOT_YET_ENABLED": ["migrate", "export", "--intent=cutover"],
        }
        for code, route in routes.items():
            with self.subTest(code=code):
                rc, out, err = self.invoke(route, stage=5, unlocked=(), handlers={})
                self.assertEqual(rc, 78)
                self.assertEqual(out, "")
                self.assertEqual(json.loads(err)["error"]["code"], code)

    def test_dl42_stage_injection_unlocks_only_designated_gates(self):
        route_table = (
            ("REVERSIBLE_WRITE_NOT_YET_ENABLED", 128, ["test", "--mode=reversible-write"]),
            ("BACKUP_NOT_YET_ENABLED", 131, ["backup"]),
            ("BACKUP_VERIFY_NOT_YET_ENABLED", 115, ["backup", "verify"]),
            ("RESTORE_NOT_YET_ENABLED", 136, ["restore", "--confirm-destroy"]),
            ("UPDATE_CHECK_NOT_YET_ENABLED", 32, ["update", "--check"]),
            ("UPDATE_NOT_YET_ENABLED", 77, ["update"]),
            ("MIGRATE_UNFREEZE_NOT_YET_ENABLED", 93, ["migrate", "unfreeze"]),
            ("MIGRATE_EXPORT_NOT_YET_ENABLED", 114, ["migrate", "export", "--intent=drill", "--quiesce-briefly"]),
            ("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", 94, ["migrate", "unfreeze", "--revoke-receipt"]),
            ("MIGRATE_DRILL_NOT_YET_ENABLED", 95, ["migrate", "import", "--intent=drill"]),
            ("MIGRATE_TARGET_NOT_YET_ENABLED", 112, ["migrate", "prepare-target"]),
            ("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", 112, ["migrate", "revoke-cutover"]),
            ("MIGRATE_CUTOVER_NOT_YET_ENABLED", 154, ["migrate", "export", "--intent=cutover"]),
        )
        order = (128, 131, 115, 136, 32, 77, 93, 114, 94, 95, 112, 154)
        self.assertEqual(app.GATE_DELIVERY_ORDER, order)
        safe_handlers = {code: (lambda _args, _err, *_stdout: 0) for code in app.GATES}
        # Non-unlock intermediate stages (such as stage 42) must keep all 13 gates locked.
        for code, _, route in route_table:
            self.assertEqual(app.evaluate_gate(route, stage=42), code)
        unlocked_so_far = set()
        for step_card in order:
            unlocked_so_far.add(step_card)
            for code, card, route in route_table:
                expected = None if card in unlocked_so_far else code
                with self.subTest(step_card=step_card, code=code):
                    self.assertEqual(app.evaluate_gate(route, stage=step_card), expected)
                    rc, out, err = self.invoke(route, stage=step_card, handlers={})
                    self.assertEqual(out, "")
                    self.assertEqual(rc, 78)
                    if expected is None:
                        self.assertEqual(json.loads(err)["error"]["code"], "ROUTE_HANDLER_NOT_REGISTERED")
                    else:
                        self.assertEqual(json.loads(err)["error"]["code"], expected)
                    rc_ok, out_ok, err_ok = self.invoke(route, stage=step_card, handlers=safe_handlers)
                    if expected is None:
                        self.assertEqual((rc_ok, out_ok, err_ok), (0, "", ""))
                    else:
                        self.assertEqual((rc_ok, out_ok), (78, ""))
                        self.assertEqual(json.loads(err_ok)["error"]["code"], expected)

        # Single-card explicit closure set isolates exactly the designated gate.
        self.assertIsNone(app.evaluate_gate(["backup", "verify"], unlocked=(115,)))
        rc_u, out_u, err_u = self.invoke(["backup", "verify"], unlocked=(), handlers={})
        self.assertEqual((rc_u, out_u), (78, ""))
        self.assertEqual(json.loads(err_u)["error"]["code"], "BACKUP_VERIFY_NOT_YET_ENABLED")
        rc_un, out_un, err_un = self.invoke(["backup", "verify"], unlocked=(115,), handlers={})
        self.assertEqual((rc_un, out_un), (78, ""))
        self.assertEqual(json.loads(err_un)["error"]["code"], "ROUTE_HANDLER_NOT_REGISTERED")
        rc_h, out_h, err_h = self.invoke(
            ["backup", "verify"],
            unlocked=(115,),
            handlers={"BACKUP_VERIFY_NOT_YET_ENABLED": (lambda _args, _err, *_stdout: 0)},
        )
        self.assertEqual((rc_h, out_h, err_h), (0, "", ""))
        rc_nz, out_nz, err_nz = self.invoke(
            ["backup"],
            unlocked=(131,),
            handlers={"BACKUP_NOT_YET_ENABLED": (lambda _args, err_stream, *_stdout: (err_stream.write("HANDLER_ERR\n"), 42)[1])},
        )
        self.assertEqual((rc_nz, out_nz, err_nz), (42, "", "HANDLER_ERR\n"))
        self.assertEqual(app.evaluate_gate(["backup"], unlocked=(115,)), "BACKUP_NOT_YET_ENABLED")
        self.assertEqual(app.evaluate_gate(["update", "--check"], unlocked=(115,)), "UPDATE_CHECK_NOT_YET_ENABLED")
        # Injected stage evaluation must stay isolated from live DELIVERED_CLOSURES.
        self.assertEqual(app._resolved_unlocked_closures(stage=5, delivered=frozenset({128, 131})), frozenset())
        self.assertEqual(
            app._resolved_unlocked_closures(stage=None, delivered=frozenset({128, 131})),
            frozenset({128, 131}),
        )
        self.assertEqual(app._resolved_unlocked_closures(stage=None), frozenset(app.DELIVERED_CLOSURES))

    def test_dl42_migrate_aliases_use_their_single_registered_code(self):
        self.assertEqual(app.evaluate_gate(["backup", "--trial-restore"], stage=5), "BACKUP_VERIFY_NOT_YET_ENABLED")
        self.assertEqual(app.evaluate_gate(["migrate", "drill-cleanup"], stage=5), "MIGRATE_DRILL_NOT_YET_ENABLED")
        self.assertEqual(app.evaluate_gate(["migrate", "authorize-cutover"], stage=5), "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        self.assertEqual(app.evaluate_gate(["migrate", "import", "--intent=cutover"], stage=5), "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        self.assertIsNone(app.evaluate_gate(["migrate", "drill-cleanup"], stage=95))
        self.assertEqual(app.evaluate_gate(["migrate", "prepare-target", "--abandon"], stage=95), "MIGRATE_TARGET_NOT_YET_ENABLED")
        self.assertIsNone(app.evaluate_gate(["migrate", "prepare-target", "--abandon"], stage=112))

    def test_dl42_unknown_commands_and_arguments_are_nonzero(self):
        rc, _, err = self.invoke(["not-a-command"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(json.loads(err)["error"]["code"], "UNKNOWN_SUBCOMMAND")
        rc, _, err = self.invoke(["--print-config", "--not-a-flag"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(json.loads(err)["error"]["code"], "UNKNOWN_ARGUMENT")

    def test_dl42_unregistered_lifecycle_subcommands_and_flags_are_rejected(self):
        cases = (
            (["migrate"], "UNKNOWN_SUBCOMMAND"),
            (["migrate", "frobnicate"], "UNKNOWN_SUBCOMMAND"),
            (["migrate", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["config"], "UNKNOWN_ARGUMENT"),
            (["config", "frobnicate"], "UNKNOWN_ARGUMENT"),
            (["config", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["config", "show", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["config", "show", "extra"], "UNKNOWN_ARGUMENT"),
            (["migrate", "export"], "UNKNOWN_ARGUMENT"),
            (["migrate", "export", "--intent"], "UNKNOWN_ARGUMENT"),
            (["migrate", "export", "--intent="], "UNKNOWN_ARGUMENT"),
            (["migrate", "export", "--intent", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["migrate", "export", "--intent=bogus"], "UNKNOWN_ARGUMENT"),
            (["migrate", "export", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["migrate", "unfreeze", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["migrate", "unfreeze", "--revoke-receipt="], "UNKNOWN_ARGUMENT"),
            (["migrate", "prepare-target", "--abandon=x"], "UNKNOWN_ARGUMENT"),
            (["migrate", "prepare-target", "--source-grant-key-sha256"], "UNKNOWN_ARGUMENT"),
            (["migrate", "prepare-target", "--source-grant-key-sha256="], "UNKNOWN_ARGUMENT"),
            (["migrate", "prepare-target", "--source-grant-key-sha256", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["migrate", "prepare-target", "--source-grant-key-sha256", "--source-grant-key-sha256"], "UNKNOWN_ARGUMENT"),
            (["migrate", "prepare-target", "--source-grant-key-sha256", "--accept-image-drift"], "UNKNOWN_ARGUMENT"),
            (["backup", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["backup", "frobnicate"], "UNKNOWN_SUBCOMMAND"),
            (["restore", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["update", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["update", "frobnicate"], "UNKNOWN_SUBCOMMAND"),
            (["test"], "UNKNOWN_SUBCOMMAND"),
            (["test", "--mode"], "UNKNOWN_ARGUMENT"),
            (["test", "--mode="], "UNKNOWN_ARGUMENT"),
            (["test", "--mode", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["test", "--mode=read-only"], "UNKNOWN_SUBCOMMAND"),
            (["test", "--mode=bogus"], "UNKNOWN_ARGUMENT"),
            (["test", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["test", "--mode=read-only", "--mode=reversible-write"], "UNKNOWN_ARGUMENT"),
            (["migrate", "export", "--intent=drill", "--intent=cutover"], "UNKNOWN_ARGUMENT"),
            (["backup", "--trial-restore", "--trial-restore"], "UNKNOWN_ARGUMENT"),
            (["backup", "verify", "verify"], "UNKNOWN_ARGUMENT"),
            (["restore", "--confirm-destroy", "--confirm-destroy"], "UNKNOWN_ARGUMENT"),
            (["update", "--check", "--check"], "UNKNOWN_ARGUMENT"),
            (["--accept-image-drift"], "UNKNOWN_ARGUMENT"),
            (["--accept-image-drift", "--dump-defaults"], "UNKNOWN_ARGUMENT"),
            (["--accept-image-drift", "--accept-image-drift", "--print-config"], "UNKNOWN_ARGUMENT"),
        )
        for args, code in cases:
            with self.subTest(args=args):
                self.assertIsNone(app.evaluate_gate(args, stage=112))
                rc, out, err = self.invoke(args)
                self.assertEqual(rc, 2, err)
                self.assertEqual(out, "")
                self.assertEqual(json.loads(err)["error"]["code"], code)
                rc_unlocked, _, err_unlocked = self.invoke(args, stage=112)
                self.assertEqual(rc_unlocked, 2, err_unlocked)
                self.assertEqual(json.loads(err_unlocked)["error"]["code"], code)
        for args, expected_gate in (
            (["migrate", "drill-cleanup"], "MIGRATE_DRILL_NOT_YET_ENABLED"),
            (["migrate", "prepare-target", "--abandon"], "MIGRATE_TARGET_NOT_YET_ENABLED"),
            (["migrate", "prepare-target", "--reprepare", "--source-grant-key-sha256", "abc"], "MIGRATE_TARGET_NOT_YET_ENABLED"),
            (["migrate", "unfreeze", "--revoke-receipt=abc"], "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"),
            (["backup", "verify", "--trial-restore"], "BACKUP_VERIFY_NOT_YET_ENABLED"),
            (["backup", "--trial-restore"], "BACKUP_VERIFY_NOT_YET_ENABLED"),
            (["test", "--mode=reversible-write"], "REVERSIBLE_WRITE_NOT_YET_ENABLED"),
        ):
            with self.subTest(accepted=args):
                self.assertEqual(app.evaluate_gate(args, stage=5), expected_gate)
                rc, out, err = self.invoke(args)
                self.assertEqual(rc, 78, err)
                self.assertEqual(out, "")
                self.assertEqual(json.loads(err)["error"]["code"], expected_gate)

        rc_res, out_res, err_res = self.invoke(["restore"])
        self.assertEqual(rc_res, 2)
        self.assertEqual(out_res, "")
        self.assertEqual(json.loads(err_res)["error"]["code"], "CONFIRM_DESTROY_REQUIRED")
        self.assertIsNone(app.evaluate_gate(["restore"], stage=5))
        self.assertIsNone(app.evaluate_gate(["test", "--mode=read-only"], stage=5))
        self.assertIsNone(app.evaluate_gate(["test", "--mode=full-disposable"], stage=5))

    def test_dl42_accept_image_drift_is_registered_as_cli_input(self):
        rc, out, err = self.invoke(["--accept-image-drift", "--print-config"])
        self.assertEqual(rc, 0, err)
        document = json.loads(out)
        self.assertTrue(document["values"]["deployment.accept_image_drift"])
        self.assertEqual(document["provenance"]["deployment.accept_image_drift"], "cli")

    def test_dl42_invalid_legacy_values_fail_before_any_state_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "must-not-exist.json"
            bad_cases = (
                {"MEGA2_DEPLOY_LANG": "not-valid"},
                {"MEGA2_DEPLOY_PULL_POLICY": "not-valid"},
                {"MEGA2_SSH_PORT": "not-valid"},
                {"MEGA2_SSH_PORT": " 2222 "},
                {"MEGA2_OCI_MAX_LAYER_SIZE": "not-valid"},
                {"MEGA2_TEST_USER": "fs_demo"},
                {"MEGA2_TEST_USER": "__anonymous__"},
                {"MEGA2_TEST_USER": 'User::"__anonymous__"'},
                {"MEGA2_TEST_USER": "two words"},
                {"MEGA2_TEST_USER": "a/b"},
                {"MEGA2_TEST_USER": "tester@x"},
                {"MEGA2_TEST_EMAIL": "a,b@example.test"},
                {"MEGA2_TEST_EMAIL": "a@b..c"},
                {"MEGA2_TEST_PASSWORD": "short"},
                {"MEGA2_TEST_PASSWORD": "p" * 129},
            )
            for bad_env in bad_cases:
                with self.subTest(bad_env=bad_env):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(saved_path=target, environ=bad_env)
                    self.assertEqual(caught.exception.code, "INVALID_VALUE")
                    self.assertFalse(target.exists())

            secret = "top-secret-password-too-long-" + ("x" * 110)
            rc, out, err = self.invoke(["--print-config"], environ={"MEGA2_TEST_PASSWORD": secret})
            self.assertEqual(rc, 2)
            self.assertEqual(out, "")
            self.assertNotIn(secret, err)
            self.assertEqual(json.loads(err)["error"]["code"], "INVALID_VALUE")

    def test_dl42_oci_deprecated_alias_stays_consistent_on_load_apply_and_reset(self):
        loaded = schema.load_state(environ={"MEGA2_OCI_MAX_LAYER_SIZE": "64M"})
        self.assertEqual(loaded["values"]["oci.max_upload_chunk_bytes"], 67108864)
        self.assertEqual(loaded["values"]["oci.max_layer_size"], 67108864)
        self.assertEqual(loaded["provenance"]["oci.max_upload_chunk_bytes"], "env")
        self.assertEqual(loaded["provenance"]["oci.max_layer_size"], "env")

        schema.apply_value(loaded, "oci.max_layer_size", "32M", "tui")
        self.assertEqual(loaded["values"]["oci.max_upload_chunk_bytes"], 33554432)
        self.assertEqual(loaded["values"]["oci.max_layer_size"], 33554432)
        self.assertEqual(loaded["provenance"]["oci.max_upload_chunk_bytes"], "tui")
        self.assertEqual(loaded["provenance"]["oci.max_layer_size"], "tui")

        schema.reset_value(loaded, "oci.max_layer_size")
        self.assertEqual(loaded["values"]["oci.max_upload_chunk_bytes"], 1073741824)
        self.assertEqual(loaded["values"]["oci.max_layer_size"], 1073741824)
        self.assertEqual(loaded["provenance"]["oci.max_upload_chunk_bytes"], "default")
        self.assertEqual(loaded["provenance"]["oci.max_layer_size"], "default")

    def test_dl42_legacy_wizard_invocation_is_unchanged(self):
        calls = []
        for legacy in ([], [""], ["megaui"], ["MegaUI"], ["MEGAUI"], ["storage"], ["storage-only"], ["STORAGE"], ["STORAGE-ONLY"], ["compose.yml"], ["https://example.test/compose.yml"]):
            calls.clear()
            rc, out, err = self.invoke(legacy, wizard=lambda args: calls.append(args) or 0)
            self.assertEqual((rc, out, err, calls), (0, "", "", [legacy]))

        rc_none, out_none, err_none = self.invoke(["megaui"], wizard=None)
        self.assertEqual(rc_none, 2)
        self.assertEqual(out_none, "")
        self.assertEqual(json.loads(err_none)["error"]["code"], "WIZARD_UNAVAILABLE")

    def test_dl42_gate_unlock_metadata_is_complete(self):
        self.assertEqual(len(schema.CLI_GATE_METADATA), 13)
        self.assertEqual(schema.CLI_GATE_METADATA["MIGRATE_CUTOVER_NOT_YET_ENABLED"], 154)


class CliBundledDispatchTests(unittest.TestCase):
    """End-to-end probes of the regenerated deploy-local.sh dispatch surface."""

    def bundle_env(self, tmp):
        os.chmod(tmp, 0o700)
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        env.update({
            "TMPDIR": str(tmp),
            "HOME": str(tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_DEPLOY_DIR": str(Path(tmp) / "deploy"),
        })
        return env

    def run_bundle(self, args, *, stdin=None, timeout=120, detach_tty=False):
        if detach_tty and stdin is None:
            stdin = ""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            proc = subprocess.run(
                ["bash", str(SCRIPT), *args],
                env=self.bundle_env(root),
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout,
                start_new_session=detach_tty,
            )
            residue = sorted(p.name for p in root.iterdir() if p.name.startswith("deploy-local"))
            return proc, residue

    def test_dl42_bundled_help_exports_and_self_test(self):
        help_proc, residue = self.run_bundle(["-h"])
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("Usage:", help_proc.stdout)
        self.assertIn("MEGA2_DEPLOY_LANG", help_proc.stdout)
        self.assertEqual(residue, [])
        help_long, _ = self.run_bundle(["--help"])
        self.assertEqual(help_long.returncode, 0, help_long.stderr)
        self.assertEqual(help_long.stdout, help_proc.stdout)

        defaults, residue_def = self.run_bundle(["--dump-defaults"])
        self.assertEqual(defaults.returncode, 0, defaults.stderr)
        self.assertIn("options", json.loads(defaults.stdout))
        self.assertEqual(residue_def, [])
        shown, residue_show = self.run_bundle(["--print-config"])
        self.assertEqual(shown.returncode, 0, shown.stderr)
        document = json.loads(shown.stdout)
        self.assertEqual(document["provenance"]["ui.lang"], "env")
        self.assertEqual(document["values"]["test.password"], "<redacted>")
        self.assertEqual(residue_show, [])

        self_test, residue_self = self.run_bundle(["--self-test"])
        self.assertEqual(self_test.returncode, 0, self_test.stdout + self_test.stderr)
        self.assertIn("self-test passed", self_test.stdout)
        self.assertEqual(residue_self, [])

    def _detect_utf8_locale(self):
        candidates = ["en_US.UTF-8", "C.UTF-8", "C.utf8"]
        loc_list = subprocess.run(["locale", "-a"], capture_output=True, text=True, timeout=15)
        if loc_list.returncode == 0:
            for line in loc_list.stdout.splitlines():
                loc = line.strip()
                if loc and ("UTF-8" in loc.upper() or "UTF8" in loc.upper()) and loc not in candidates:
                    candidates.append(loc)
        base_env = {k: v for k, v in os.environ.items() if k not in ("LANG", "LC_CTYPE", "LC_ALL")}
        for loc in candidates:
            probe = subprocess.run(
                ["bash", "-c", ":"],
                env={**base_env, "LC_ALL": loc},
                capture_output=True,
                text=True,
                timeout=15,
            )
            if probe.returncode == 0 and probe.stderr == "":
                return loc
        self.fail("no working UTF-8 locale found for bash subprocess checks")

    def _check_bundle_lifecycle_route(self, route, gate_code):
        gate = app.GATES[gate_code]
        proc, _ = self.run_bundle(route)
        if gate.unlock not in app.DELIVERED_CLOSURES:
            self.assertEqual(proc.returncode, 78, (route, proc.stderr))
            self.assertEqual(proc.stdout, "", route)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], gate_code, route)
        elif gate_code not in app.LIFECYCLE_HANDLERS:
            self.assertEqual(proc.returncode, 78, (route, proc.stderr))
            self.assertEqual(proc.stdout, "", route)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], "ROUTE_HANDLER_NOT_REGISTERED", route)
        else:
            self.assertNotEqual(proc.returncode, 78, (route, proc.stderr))
            self.assertNotIn(gate_code, proc.stderr, route)
            for forbidden in ("UNKNOWN_SUBCOMMAND", "UNKNOWN_ARGUMENT", "ROUTE_HANDLER_NOT_REGISTERED", "OPERATION_FAILED"):
                self.assertNotIn(forbidden, proc.stderr, (route, forbidden))

    def test_dl42_bundled_release_stage_handler_dispatch(self):
        import shutil
        repo_scripts = STAGE / "scripts"
        with tempfile.TemporaryDirectory(prefix="dl42-rel-") as tmp_rel:
            ws = Path(tmp_rel) / "ws"
            shutil.copytree(repo_scripts, ws / "scripts", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            app_p = ws / "scripts" / "deploy_local" / "py" / "app.py"
            app_text = app_p.read_text(encoding="utf-8")
            main_anchor = 'if __name__ == "__main__":'
            self.assertEqual(app_text.count(main_anchor), 1)
            override_block = (
                "DELIVERED_CLOSURES = frozenset({128, 131})\n"
                "def _test_h_rw(args, _err):\n"
                '    sys.stdout.write("HANDLED:" + ":".join(args) + "\\n")\n'
                "    return 0\n"
                "def _test_h_bk(_args, err, *_stdout):\n"
                '    err.write("HANDLED_NZ:backup\\n")\n'
                "    return 23\n"
                'LIFECYCLE_HANDLERS = {"REVERSIBLE_WRITE_NOT_YET_ENABLED": _test_h_rw, "BACKUP_NOT_YET_ENABLED": _test_h_bk}\n\n'
            )
            app_text = app_text.replace(main_anchor, override_block + main_anchor, 1)
            app_p.write_text(app_text, encoding="utf-8")
            subprocess.run(["python3", "-I", "-B", "scripts/deploy_local/build.py", "--write"], cwd=ws, capture_output=True, check=True)
            built_script = ws / "deploy-local.sh"
            rel_env = self.bundle_env(ws)

            rw_proc = subprocess.run(
                ["bash", str(built_script), "test", "--mode=reversible-write"],
                env=rel_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual((rw_proc.returncode, rw_proc.stdout.strip(), rw_proc.stderr), (0, "HANDLED:test:--mode=reversible-write", ""))

            bk_proc = subprocess.run(
                ["bash", str(built_script), "backup"],
                env=rel_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual((bk_proc.returncode, bk_proc.stdout, bk_proc.stderr.strip()), (23, "", "HANDLED_NZ:backup"))

            for gate_code, route in (
                ("BACKUP_VERIFY_NOT_YET_ENABLED", ["backup", "verify"]),
                ("RESTORE_NOT_YET_ENABLED", ["restore", "--confirm-destroy"]),
                ("UPDATE_CHECK_NOT_YET_ENABLED", ["update", "--check"]),
                ("UPDATE_NOT_YET_ENABLED", ["update"]),
                ("MIGRATE_UNFREEZE_NOT_YET_ENABLED", ["migrate", "unfreeze"]),
                ("MIGRATE_EXPORT_NOT_YET_ENABLED", ["migrate", "export", "--intent=drill", "--quiesce-briefly"]),
                ("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", ["migrate", "unfreeze", "--revoke-receipt"]),
                ("MIGRATE_DRILL_NOT_YET_ENABLED", ["migrate", "import", "--intent=drill"]),
                ("MIGRATE_TARGET_NOT_YET_ENABLED", ["migrate", "prepare-target"]),
                ("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", ["migrate", "revoke-cutover"]),
                ("MIGRATE_CUTOVER_NOT_YET_ENABLED", ["migrate", "export", "--intent=cutover"]),
            ):
                locked_proc = subprocess.run(
                    ["bash", str(built_script), *route],
                    env=rel_env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual((locked_proc.returncode, locked_proc.stdout), (78, ""), route)
                self.assertEqual(json.loads(locked_proc.stderr)["error"]["code"], gate_code, route)

            # Explicit stage=5 isolation even when live DELIVERED_CLOSURES in app.py is {128, 131}
            iso_proc = subprocess.run(
                [
                    "python3", "-I", "-B", "-c",
                    'import sys; sys.path.insert(0, "scripts"); from deploy_local.py import app; '
                    'assert app.DELIVERED_CLOSURES == frozenset({128, 131}); '
                    'assert app.evaluate_gate(["test", "--mode=reversible-write"], stage=5) == "REVERSIBLE_WRITE_NOT_YET_ENABLED"; '
                    'assert app.evaluate_gate(["backup"], stage=5) == "BACKUP_NOT_YET_ENABLED"',
                ],
                cwd=ws,
                env=rel_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(iso_proc.returncode, 0, iso_proc.stderr)
    def test_dl42_bundled_unknown_and_lifecycle_dispatch(self):
        unknown, residue = self.run_bundle(["not-a-command"])
        self.assertEqual(unknown.returncode, 2)
        self.assertEqual(json.loads(unknown.stderr)["error"]["code"], "UNKNOWN_SUBCOMMAND")
        self.assertEqual(residue, [])
        bad_flag, _ = self.run_bundle(["--print-config", "--not-a-flag"])
        self.assertEqual(bad_flag.returncode, 2)
        self.assertEqual(json.loads(bad_flag.stderr)["error"]["code"], "UNKNOWN_ARGUMENT")
        migrate_empty, _ = self.run_bundle(["migrate"])
        self.assertEqual(migrate_empty.returncode, 2)
        self.assertEqual(json.loads(migrate_empty.stderr)["error"]["code"], "UNKNOWN_SUBCOMMAND")
        migrate_bogus, _ = self.run_bundle(["migrate", "frobnicate"])
        self.assertEqual(migrate_bogus.returncode, 2)
        self.assertEqual(json.loads(migrate_bogus.stderr)["error"]["code"], "UNKNOWN_SUBCOMMAND")
        migrate_flag, _ = self.run_bundle(["migrate", "--bogus"])
        self.assertEqual(migrate_flag.returncode, 2)
        self.assertEqual(json.loads(migrate_flag.stderr)["error"]["code"], "UNKNOWN_ARGUMENT")
        config_bogus, _ = self.run_bundle(["config", "frobnicate"])
        self.assertEqual(config_bogus.returncode, 2)
        self.assertEqual(json.loads(config_bogus.stderr)["error"]["code"], "UNKNOWN_ARGUMENT")
        swallow_flag, _ = self.run_bundle(["migrate", "prepare-target", "--source-grant-key-sha256", "--bogus"])
        self.assertEqual(swallow_flag.returncode, 2)
        self.assertEqual(json.loads(swallow_flag.stderr)["error"]["code"], "UNKNOWN_ARGUMENT")
        backup_flag, _ = self.run_bundle(["backup", "--bogus"])
        self.assertEqual(backup_flag.returncode, 2)
        self.assertEqual(json.loads(backup_flag.stderr)["error"]["code"], "UNKNOWN_ARGUMENT")
        for gate_code, route in (
            ("REVERSIBLE_WRITE_NOT_YET_ENABLED", ["test", "--mode=reversible-write"]),
            ("BACKUP_NOT_YET_ENABLED", ["backup"]),
            ("BACKUP_VERIFY_NOT_YET_ENABLED", ["backup", "verify"]),
            ("RESTORE_NOT_YET_ENABLED", ["restore", "--confirm-destroy"]),
            ("UPDATE_CHECK_NOT_YET_ENABLED", ["update", "--check"]),
            ("UPDATE_NOT_YET_ENABLED", ["update"]),
            ("MIGRATE_UNFREEZE_NOT_YET_ENABLED", ["migrate", "unfreeze"]),
            ("MIGRATE_EXPORT_NOT_YET_ENABLED", ["migrate", "export", "--intent=drill", "--quiesce-briefly"]),
            ("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", ["migrate", "unfreeze", "--revoke-receipt"]),
            ("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", ["migrate", "unfreeze", "--revoke-receipt", "abc"]),
            ("MIGRATE_DRILL_NOT_YET_ENABLED", ["migrate", "import", "--intent=drill"]),
            ("MIGRATE_TARGET_NOT_YET_ENABLED", ["migrate", "prepare-target"]),
            ("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", ["migrate", "revoke-cutover"]),
            ("MIGRATE_CUTOVER_NOT_YET_ENABLED", ["migrate", "export", "--intent=cutover"]),
        ):
            self._check_bundle_lifecycle_route(route, gate_code)
        # Post-127 the public read-only test route is open: sh_00 hands it to
        # the sh_40 matrix before app.py, whose own parser keeps refusing it
        # in-process. --dry-run prints the plan without probing anything.
        test_ro, residue_ro = self.run_bundle(["test", "--mode=read-only", "--dry-run"])
        self.assertEqual((test_ro.returncode, test_ro.stderr), (0, ""))
        self.assertTrue(test_ro.stdout.startswith("mode=read-only\n"), test_ro.stdout)
        self.assertIn("run http.health\n", test_ro.stdout)
        self.assertEqual(residue_ro, [])
        self.assertIsNone(app.evaluate_gate(["test", "--mode=read-only"], stage=5))
        self.assertIsNone(app.evaluate_gate(["test", "--mode=full-disposable"], stage=5))
        for strict_bad, exp_code in (
            (["-h", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["--self-test", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["--self-test-gateway", "--bogus"], "UNKNOWN_ARGUMENT"),
            (["-evil.yml"], "UNKNOWN_ARGUMENT"),
            (["http://"], "UNKNOWN_SUBCOMMAND"),
            (["http:///path"], "UNKNOWN_SUBCOMMAND"),
            (["http://?q"], "UNKNOWN_SUBCOMMAND"),
            (["https://:8080"], "UNKNOWN_SUBCOMMAND"),
            (["http://a b.yml"], "UNKNOWN_SUBCOMMAND"),
            (["https://bad host/file.yml"], "UNKNOWN_SUBCOMMAND"),
            (["http://a\nb.yml"], "UNKNOWN_SUBCOMMAND"),
        ):
            proc_bad, _ = self.run_bundle(strict_bad)
            self.assertEqual(proc_bad.returncode, 2, strict_bad)
            self.assertEqual(json.loads(proc_bad.stderr)["error"]["code"], exp_code, strict_bad)

        # Case-insensitive wizard modes and empty arg reach the wizard surface (fail fast in detached non-TTY, never exit 0 silently).
        for legacy_mode in ("", "MegaUI", "MEGAUI", "STORAGE", "STORAGE-ONLY"):
            mode_proc, _ = self.run_bundle([legacy_mode], stdin="", detach_tty=True, timeout=30)
            self.assertEqual(mode_proc.returncode, 1, (legacy_mode, mode_proc.stderr))
            self.assertNotIn("UNKNOWN_SUBCOMMAND", mode_proc.stderr, legacy_mode)
            self.assertIn("interactive terminal", mode_proc.stderr, legacy_mode)

        # Bundle must reject invalid legacy user/email/password/port and sync oci.max_layer_size on config show.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            base_env = self.bundle_env(root)
            ok_proc = subprocess.run(
                ["bash", str(SCRIPT), "--print-config"],
                env={**base_env, "MEGA2_OCI_MAX_LAYER_SIZE": "01048576"},
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            ok_doc = json.loads(ok_proc.stdout)
            self.assertEqual(ok_doc["values"]["oci.max_upload_chunk_bytes"], 1048576)
            self.assertEqual(ok_doc["values"]["oci.max_layer_size"], 1048576)
            self.assertEqual(ok_doc["provenance"]["oci.max_layer_size"], "env")
            for k, v in (
                ("MEGA2_TEST_USER", "fs_demo"),
                ("MEGA2_TEST_USER", "__anonymous__"),
                ("MEGA2_TEST_USER", "two words"),
                ("MEGA2_TEST_EMAIL", "a,b@example.test"),
                ("MEGA2_TEST_EMAIL", "a@b..c"),
                ("MEGA2_TEST_PASSWORD", "p" * 129),
                ("MEGA2_SSH_PORT", " 2222 "),
            ):
                bad_proc = subprocess.run(
                    ["bash", str(SCRIPT), "config", "show"],
                    env={**base_env, k: v},
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(bad_proc.returncode, 2, (k, v))
                self.assertEqual(json.loads(bad_proc.stderr)["error"]["code"], "INVALID_VALUE", (k, v))

    def test_dl42_bundled_stdin_pipe_and_source_modes(self):
        script_bytes = SCRIPT.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            env = self.bundle_env(root)
            piped = subprocess.run(
                ["bash", "-s", "--", "--dump-defaults"],
                input=script_bytes,
                env=env,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(piped.returncode, 0, piped.stderr.decode("utf-8", "replace"))
            direct = subprocess.run(
                ["bash", str(SCRIPT), "--dump-defaults"],
                env=env,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(direct.returncode, 0)
            self.assertEqual(piped.stdout, direct.stdout)
            sourced = subprocess.run(
                ["bash", "-c", 'source "$1"; echo SOURCED_OK', "bash", str(SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(sourced.returncode, 0, sourced.stderr)
            self.assertEqual(sourced.stdout.strip(), "SOURCED_OK")

    def test_dl42_bundled_wizard_passthrough_boundary(self):
        probe = (
            'source "$1"; shift; '
            "dl_cli_handled_by_wizard -h && echo H; "
            "dl_cli_handled_by_wizard --self-test && echo S; "
            "dl_cli_handled_by_wizard --self-test --strict-engine && echo SE; "
            "dl_cli_handled_by_wizard --self-test-gateway && echo G; "
            'dl_cli_handled_by_wizard "" && echo E; '
            "dl_cli_handled_by_wizard megaui && echo M; "
            "dl_cli_handled_by_wizard MegaUI && echo M2; "
            "dl_cli_handled_by_wizard STORAGE-ONLY && echo S2; "
            "dl_cli_handled_by_wizard ' megaui ' && echo MT; "
            "dl_cli_handled_by_wizard $'\\tstorage-only\\t' && echo ST; "
            "dl_cli_handled_by_wizard https://example.test/compose.yml && echo U; "
            "dl_cli_handled_by_wizard 'HTTPS://example.test/Dir/Custom.yml' && echo UH; "
            "dl_cli_handled_by_wizard 'http://[::1]:65535/x.yml' && echo U6; "
            "dl_cli_handled_by_wizard 'https://host:000080/x.yml' && echo UP0; "
            "! dl_cli_handled_by_wizard -h --bogus && echo HB; "
            "! dl_cli_handled_by_wizard --self-test --bogus && echo SB; "
            "! dl_cli_handled_by_wizard -evil.yml && echo EY; "
            "! dl_cli_handled_by_wizard http:// && echo EU; "
            "! dl_cli_handled_by_wizard http:///path && echo EP; "
            "! dl_cli_handled_by_wizard 'http://?q' && echo EQ; "
            "! dl_cli_handled_by_wizard https://:8080 && echo EPORT; "
            "! dl_cli_handled_by_wizard 'http://a b.yml' && echo ESP; "
            "! dl_cli_handled_by_wizard 'http://[a:b]/x.yml' && echo E6A; "
            "! dl_cli_handled_by_wizard 'https://[:::]:443/x.yml' && echo E6B; "
            "! dl_cli_handled_by_wizard 'https://example.test:65536/file.yml' && echo E65536; "
            "! dl_cli_handled_by_wizard 'http://host:bad/file.yml' && echo EPB; "
            "! dl_cli_handled_by_wizard $'bad\\nname.yml' && echo EYC; "
            "! dl_cli_handled_by_wizard '   ' && echo EBL; "
            "dl_cli_normalize_legacy_arg 'HTTPS://example.test/Dir/Custom.yml'; "
            'url_compose_basename "$DL_NORMALIZED_ARG" && [[ "$URL_BASENAME" == "Custom.yml" ]] && echo UB; '
            "dl_cli_normalize_legacy_arg ' megaui '; "
            '[[ "$DL_NORMALIZED_ARG" == "megaui" ]] && echo NM; '
            "dl_cli_handled_by_wizard backup || echo B; "
            "dl_cli_handled_by_wizard migrate frobnicate || echo C; "
            "dl_cli_handled_by_wizard --print-config || echo P"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = subprocess.run(
                ["bash", "-c", probe, "bash", str(SCRIPT)],
                env=self.bundle_env(root),
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.split(),
            [
                "H", "S", "SE", "G", "E", "M", "M2", "S2", "MT", "ST", "U", "UH", "U6", "UP0",
                "HB", "SB", "EY", "EU", "EP", "EQ", "EPORT", "ESP", "E6A", "E6B", "E65536", "EPB",
                "EYC", "EBL", "UB", "NM", "B", "C", "P",
            ],
        )

    def test_dl42_installer_size_spellings_deleted_cwd_and_hardening_guards(self):
        for raw, expected in (
            ("1.5G", 1610612736),
            ("1 G", 1073741824),
            ("1048576B", 1048576),
            ("512MiB", 536870912),
            ("01048576", 1048576),
            ("1048576.0", 1048576),
            ("9.9999999999999999G", 10737418239),
            ("9.999999999999999999999999999G", 10737418239),
        ):
            st = schema.load_state(environ={"MEGA2_OCI_MAX_LAYER_SIZE": raw})
            self.assertEqual(st["values"]["oci.max_upload_chunk_bytes"], expected, raw)
            self.assertEqual(app.parse_size(raw), expected, raw)
            self.assertEqual(st["provenance"]["oci.max_upload_chunk_bytes"], "env")

        for bad in (
            "1048576iB",
            "0.5M",
            "0.9999999999999999999999999999M",
            "64.1G",
            "1.5.5G",
            "0G",
            "0.0G",
            ".5G",
            "1.G",
            "-1G",
        ):
            with self.assertRaises(schema.ConfigError) as ctx_sz:
                schema.load_state(environ={"MEGA2_OCI_MAX_LAYER_SIZE": bad})
            self.assertEqual(ctx_sz.exception.code, "INVALID_VALUE", bad)
            with self.assertRaises(ValueError):
                app.parse_size(bad)

    def test_dl42_round3_parity_mutation_killers_and_email_preservation(self):
        # 1. Python legacy_wizard_arguments parity: malformed IPv6, bad ports, spaces, control chars, padded modes, HTTPS://
        for accepted in (
            [],
            [""],
            ["megaui"],
            [" megaui "],
            ["\tstorage-only\t"],
            ["HTTPS://example.test/Dir/Custom.yml"],
            ["http://[::1]:65535/x.yml"],
            ["https://host:000080/x.yml"],
            ["compose.yml"],
        ):
            self.assertTrue(app.legacy_wizard_arguments(accepted), accepted)
        for rejected in (
            ["   "],
            ["http://[a:b]/x.yml"],
            ["https://[:::]:443/x.yml"],
            ["http://[fe80::1%eth0]/x.yml"],
            ["http://host:bad/file.yml"],
            ["https://example.test:65536/file.yml"],
            ["http://a b.yml"],
            ["bad\nname.yml"],
            ["bad\x01.yaml"],
            ["bad\tmegaui"],
            ["megaui\nx"],
        ):
            self.assertFalse(app.legacy_wizard_arguments(rejected), rejected)

        # 2. Bundle checks: malformed IPv6/port/control exit 2 (never touch /dev/tty), padded modes & HTTPS:// reach wizard cleanly
        for bad_arg in (
            "http://[a:b]/x.yml",
            "https://[:::]:443/x.yml",
            "https://example.test:65536/file.yml",
            "http://host:bad/file.yml",
            "bad\nname.yml",
        ):
            proc_bad, _ = self.run_bundle([bad_arg], stdin="", detach_tty=True, timeout=30)
            self.assertEqual(proc_bad.returncode, 2, (bad_arg, proc_bad.stderr))
            self.assertNotIn("interactive terminal", proc_bad.stderr, bad_arg)
            self.assertEqual(json.loads(proc_bad.stderr)["error"]["code"], "UNKNOWN_SUBCOMMAND", bad_arg)

        for ok_wiz in (" megaui ", "\tstorage-only\t", "http://[::1]:65535/x.yml", "https://host:000080/x.yml"):
            proc_ok, _ = self.run_bundle([ok_wiz], stdin="", detach_tty=True, timeout=30)
            self.assertEqual(proc_ok.returncode, 1, (ok_wiz, proc_ok.stderr))
            self.assertIn("interactive terminal", proc_ok.stderr, ok_wiz)

        # 3. Inline dash-prefixed operands rejected cleanly both locked and unlocked, split receipt accepted
        inline_bad = (
            ["test", "--mode=--bogus"],
            ["migrate", "export", "--intent=--bogus"],
            ["migrate", "prepare-target", "--source-grant-key-sha256=--bogus"],
            ["migrate", "prepare-target", "--source-grant-key-sha256=--accept-image-drift"],
            ["migrate", "prepare-target", "--source-grant-key-sha256=--source-grant-key-sha256"],
            ["migrate", "unfreeze", "--revoke-receipt=--bogus"],
        )
        for bad_args in inline_bad:
            self.assertIsNone(app.evaluate_gate(bad_args, stage=112), bad_args)
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            rc = app.cli_main(bad_args, stage=112, environ={}, stdout=out_buf, stderr=err_buf)
            self.assertEqual((rc, out_buf.getvalue()), (2, ""), bad_args)
            self.assertEqual(json.loads(err_buf.getvalue())["error"]["code"], "UNKNOWN_ARGUMENT", bad_args)
            proc_in, _ = self.run_bundle(bad_args)
            self.assertEqual(proc_in.returncode, 2, bad_args)
            self.assertEqual(json.loads(proc_in.stderr)["error"]["code"], "UNKNOWN_ARGUMENT", bad_args)

        split_rec_eval = app.evaluate_gate(["migrate", "unfreeze", "--revoke-receipt", "abc"], stage=5)
        self.assertEqual(split_rec_eval, "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")

        # 3b. Codex P1-1, P2-1 & Claude O-1/O-2: bracketed hosts, embedded IPv4 bounds, IPv6 syntax, control/unicode, dispatch main() trace
        malformed_urls = (
            "https://[::1]]:80/x.yml",
            "https://[::1]oops]:80/x.yml",
            "https://[::1]:80]:80/x.yml",
            "https://[abc@host/x.yml",
            "http://[@h/x.yml",
            "http://[::1::2]/x.yml",
            "http://[:1]/x.yml",
            "http://[1:]/x.yml",
            "http://[12345::1]/x.yml",
            "http://[::1:2:3:4:5:6:7:8]/x.yml",
            "http://[:1:2:3:4:5:6:7:8]/x.yml",
            "http://[1:2:3:4:5:6:7:8:]/x.yml",
            "http://[::ffff:192.0.2.256]/x.yml",
            "http://[::ffff:01.0.2.1]/x.yml",
            "http://[::ffff:192.0.2]/x.yml",
            "http://\u2100/a.yml",
            "https://exa!mple.test/x.yml",
            "http://h!/x.yml",
            "https://user\u2100@host/x.yml",
            "https://user\uff0fpart@host/x.yml",
            "https://host/a\u0085b.yml",
            "https://host/a\u00a0b.yml",
            "https://[::1]:/x.yml",
            "https://h:/x.yml",
        )
        valid_v6_v4_idn = (
            "http://[::ffff:192.0.2.255]/x.yml",
            "http://[::192.0.2.1]/x.yml",
            "http://[2001:db8::1]:8080/x.yml",
            "http://\u4f8b.test/x.yml",
            "http://m\u00fcnchen.example/x.yml",
            "https://\u00e9.test/x.yml",
            "https://host/a\uff0fb.yml",
        )
        utf8_loc = self._detect_utf8_locale()
        with tempfile.TemporaryDirectory() as tmp_loc:
            os.chmod(tmp_loc, 0o700)
            for loc in ("C", utf8_loc):
                loc_env = {**self.bundle_env(tmp_loc), "LC_ALL": loc}
                py_pred = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        (
                            "import json, sys; sys.path.insert(0, sys.argv[1]); "
                            "from deploy_local.py import app; "
                            "bad = json.loads(sys.argv[2]); ok = json.loads(sys.argv[3]); "
                            "assert all(not app.legacy_wizard_arguments([u]) for u in bad); "
                            "assert all(app.legacy_wizard_arguments([u]) for u in ok)"
                        ),
                        str(STAGE / "scripts"),
                        json.dumps(list(malformed_urls)),
                        json.dumps(list(valid_v6_v4_idn)),
                    ],
                    env=loc_env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(py_pred.returncode, 0, (loc, py_pred.stderr))
                for bad_u in malformed_urls:
                    self.assertFalse(app.legacy_wizard_arguments([bad_u]), bad_u)
                    proc_bu = subprocess.run(
                        ["bash", str(SCRIPT), bad_u],
                        env=loc_env,
                        input="",
                        capture_output=True,
                        text=True,
                        timeout=30,
                        start_new_session=True,
                    )
                    self.assertEqual(proc_bu.returncode, 2, (bad_u, loc, proc_bu.stderr))
                    self.assertNotIn("interactive terminal", proc_bu.stderr, (bad_u, loc))
                    self.assertEqual(json.loads(proc_bu.stderr)["error"]["code"], "UNKNOWN_SUBCOMMAND", (bad_u, loc))
                for ok_u in valid_v6_v4_idn:
                    self.assertTrue(app.legacy_wizard_arguments([ok_u]), ok_u)
                    proc_oku = subprocess.run(
                        ["bash", str(SCRIPT), ok_u],
                        env=loc_env,
                        input="",
                        capture_output=True,
                        text=True,
                        timeout=30,
                        start_new_session=True,
                    )
                    self.assertEqual(proc_oku.returncode, 1, (ok_u, loc, proc_oku.stderr))
                    self.assertIn("interactive terminal", proc_oku.stderr, (ok_u, loc))

        # Fail closed cleanly when python3 is absent from PATH across URL validation and dispatch
        import shutil
        with tempfile.TemporaryDirectory() as tmp_nopy:
            os.chmod(tmp_nopy, 0o700)
            no_py_bin = Path(tmp_nopy) / "bin"
            no_py_bin.mkdir(mode=0o700)
            for tool in ("basename", "cat", "chmod", "dirname", "grep", "head", "id", "mkdir", "mktemp", "mv", "rm", "sed", "sh", "tail", "tr", "uname"):
                resolved = shutil.which(tool)
                if resolved:
                    (no_py_bin / tool).symlink_to(resolved)
            no_py_env = {**self.bundle_env(tmp_nopy), "PATH": str(no_py_bin), "LC_ALL": "C"}
            bash_bin = shutil.which("bash") or "/bin/bash"
            for probe_arg in (
                "https://host/a\u3000b.yml",
                "https://user\uff20name@host/x.yml",
                "https://host/a\uff0fb.yml",
                "backup",
            ):
                np_proc = subprocess.run(
                    [bash_bin, str(SCRIPT), probe_arg],
                    env=no_py_env,
                    input="",
                    capture_output=True,
                    text=True,
                    timeout=30,
                    start_new_session=True,
                )
                self.assertEqual(np_proc.returncode, 2, (probe_arg, np_proc.stdout, np_proc.stderr))
                self.assertNotIn("interactive terminal", np_proc.stderr, probe_arg)
                self.assertNotIn("checksum", np_proc.stderr, probe_arg)
                self.assertEqual(json.loads(np_proc.stderr)["error"]["code"], "MISSING_PREREQUISITE", (probe_arg, np_proc.stderr))
            src_probe = subprocess.run(
                [bash_bin, "-c", 'source "$1"; ! dl_cli_valid_http_url "$2" && ! dl_cli_handled_by_wizard "$2"', "bash", str(SCRIPT), "https://host/a\uff0fb.yml"],
                env=no_py_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(src_probe.returncode, 0, src_probe.stderr)

        self.assertFalse(app.legacy_wizard_arguments([" megaui\n"]))
        proc_nl, _ = self.run_bundle([" megaui\n"], stdin="", detach_tty=True, timeout=30)
        self.assertEqual(proc_nl.returncode, 2, proc_nl.stderr)
        self.assertEqual(json.loads(proc_nl.stderr)["error"]["code"], "UNKNOWN_SUBCOMMAND")

        # Trace actual dispatch boundary across set -- "$DL_NORMALIZED_ARG" into wizard main()
        bundle_text = SCRIPT.read_text(encoding="utf-8")
        anchor = 'if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]:-}" == "$0" ]]; then'
        head_part, sep, tail_part = bundle_text.rpartition(anchor)
        self.assertEqual(sep, anchor)
        stubbed_text = head_part + 'main() { printf "DISPATCHED:%s\\n" "${1-}"; exit 0; }\n' + anchor + tail_part
        with tempfile.TemporaryDirectory() as tmp_disp:
            stub_path = Path(tmp_disp) / "deploy-local-stub.sh"
            stub_path.write_text(stubbed_text, encoding="utf-8")
            os.chmod(stub_path, 0o755)
            disp_env = self.bundle_env(tmp_disp)
            for raw_arg, expected_main_arg in (
                ("HTTPS://Example.Test/Dir/Custom.yml", "https://Example.Test/Dir/Custom.yml"),
                (" megaui ", "megaui"),
                ("\tSTORAGE-ONLY\t", "STORAGE-ONLY"),
                ("My Local.yml", "My Local.yml"),
            ):
                traced = subprocess.run(
                    ["bash", str(stub_path), raw_arg],
                    env=disp_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(traced.returncode, 0, (raw_arg, traced.stderr))
                self.assertEqual(traced.stdout.strip(), f"DISPATCHED:{expected_main_arg}", raw_arg)

        # 4. Generic email compatibility (megaui.email_from) vs strict test.email rules + double-dot TLD + uppercase email
        with tempfile.TemporaryDirectory() as tmp:
            saved_path = Path(tmp) / "state.json"
            for saved_sender in ("o'connor@example.test", "", "Billing@Example.test"):
                st_save = schema.load_state(cli_values={"megaui.email_from": saved_sender}, environ={})
                schema.save_state(st_save, saved_path, environ={})
                reloaded = schema.load_state(saved_path=saved_path, environ={})
                self.assertEqual(reloaded["values"]["megaui.email_from"], saved_sender)
                expected_state = "explicit-empty" if saved_sender == "" else "explicit"
                self.assertEqual(reloaded["value_states"]["megaui.email_from"], expected_state)

        upper_state = schema.load_state(environ={"MEGA2_TEST_EMAIL": "UPPER@EXAMPLE.TEST"})
        self.assertEqual(upper_state["values"]["test.email"], "upper@example.test")
        with self.assertRaises(schema.ConfigError) as ctx_dd:
            schema.load_state(environ={"MEGA2_TEST_EMAIL": "a@b..test"})
        self.assertEqual(ctx_dd.exception.code, "INVALID_VALUE")

        # 5. Deprecated alias oci.max_layer_size value_states parity across load, apply, and reset
        st_alias = schema.load_state(environ={"MEGA2_OCI_MAX_LAYER_SIZE": "64M"})
        self.assertEqual(st_alias["value_states"]["oci.max_upload_chunk_bytes"], "explicit")
        self.assertEqual(st_alias["value_states"]["oci.max_layer_size"], "explicit")
        schema.apply_value(st_alias, "oci.max_layer_size", "32M", "tui")
        self.assertEqual(st_alias["value_states"]["oci.max_layer_size"], "explicit")
        schema.reset_value(st_alias, "oci.max_layer_size")
        self.assertEqual(st_alias["value_states"]["oci.max_layer_size"], "auto")

        orig_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            gone = Path(tmp) / "gone"
            gone.mkdir()
            clean_dep = str(Path(tmp) / "clean_deploy")
            try:
                os.chdir(gone)
                gone.rmdir()
                with self.assertRaises(schema.ConfigError) as ctx_cwd:
                    schema.load_state(environ={"MEGA2_DEPLOY_DIR": "rel/dir"})
                self.assertEqual(ctx_cwd.exception.code, "INVALID_VALUE")
            finally:
                os.chdir(orig_cwd)

            clean_over = schema.load_state(
                environ={"HOME": f"{tmp}\nX", "MEGA2_DEPLOY_DIR": clean_dep},
            )
            self.assertEqual(clean_over["values"]["deployment.deploy_dir"], os.path.abspath(clean_dep))
            self.assertEqual(clean_over["provenance"]["deployment.deploy_dir"], "env")

        tampered = schema.load_state(environ={})
        tampered["values"]["access.bind_ip"] = "evil.test"
        with self.assertRaises(schema.ConfigError) as ctx_bind:
            schema.derive_values(tampered, environ={})
        self.assertEqual(ctx_bind.exception.code, "INVALID_VALUE")

        with self.assertRaises(schema.ConfigError) as ctx_fctrl:
            schema.flatten_mapping({"bad\nkey": "1"})
        self.assertEqual(ctx_fctrl.exception.code, "CONTROL_CHARACTER")
        with self.assertRaises(schema.ConfigError) as ctx_fsur:
            schema.flatten_mapping({"bad\ud800key": "1"})
        self.assertEqual(ctx_fsur.exception.code, "INVALID_VALUE")


class WaveB1LifecycleFlagsTests(unittest.TestCase):
    """Ensure app._parse_lifecycle matches restore/update subcommand parsers."""

    def test_restore_yes_requires_confirm_destroy(self):
        proc = subprocess.run(
            [str(SCRIPT), "restore", "--yes", "/tmp/fake.tar.gz"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr + proc.stdout)
        self.assertEqual(json.loads(proc.stderr)["error"]["code"], "CONFIRM_DESTROY_REQUIRED")

    def test_parse_lifecycle_accepts_restore_and_update_flags(self):
        self.assertEqual(
            app._parse_lifecycle([
                "restore",
                "--non-interactive",
                "--confirm-destroy",
                "--target-server-address",
                "http://127.0.0.1:9310",
                "/tmp/fake.tar.gz",
            ]),
            ("RESTORE_NOT_YET_ENABLED", None),
        )
        self.assertEqual(
            app._parse_lifecycle(["update", "--non-interactive"]),
            ("UPDATE_NOT_YET_ENABLED", None),
        )
        self.assertEqual(
            app._parse_lifecycle(["update", "--non-interactive", "--check"]),
            ("UPDATE_CHECK_NOT_YET_ENABLED", None),
        )


if __name__ == "__main__":
    unittest.main()
