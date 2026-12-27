"""Public ./deploy-local.sh front door for disposable tests and migrate operands.

These checks go through app.py and the generated installer. They do not replace
the library tests owned by other shards.
"""
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = Path(__file__).resolve().parents[1]
_ROOT = Path(__file__).resolve().parents[2]
import sys

sys.path.insert(0, str(_SCRIPTS))
from deploy_local.py import app


SCRIPT = _ROOT / "deploy-local.sh"
SH00 = _ROOT / "scripts" / "deploy_local" / "sh_00_base.sh"
SH40 = _ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"
REVOKE_BARE = "migrate unfreeze --revoke-receipt needs a receipt file"


def _error(proc):
    text = (proc.stderr or "") + (proc.stdout or "")
    try:
        return json.loads(proc.stderr or proc.stdout or "{}")["error"]["code"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return text


class PublicCliRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="er05-e4-")
        self.root = Path(self.tmp.name)
        os.chmod(self.root, 0o700)
        self.home = self.root / "home"
        self.tmpdir = self.root / "tmp"
        self.deploy = self.root / "deploy"
        for path in (self.home, self.tmpdir, self.deploy):
            path.mkdir(mode=0o700)

    def tearDown(self):
        self.tmp.cleanup()

    def env(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        env.update({
            "HOME": str(self.home),
            "TMPDIR": str(self.tmpdir),
            "MEGA2_DEPLOY_DIR": str(self.deploy),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        return env

    def public(self, args, timeout=60, non_interactive=True):
        argv = ["bash", str(SCRIPT), *(["--non-interactive"] if non_interactive else []), *args]
        return subprocess.run(
            argv,
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )

    def source_shell(self, script, body, timeout=30):
        return subprocess.run(
            ["bash", "-c", 'source "$1"; shift; eval "$1"', "er05-e4", str(script), body],
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(_ROOT),
        )

    def test_dl18_public_full_disposable_preserves_dry_run_and_json(self):
        for args, non_interactive in (
            (["test", "--mode=full-disposable", "--dry-run", "--json"], True),
            (["test", "--mode", "full-disposable", "--json", "--dry-run"], True),
            (["test", "--mode=full-disposable", "--dry-run", "--json"], False),
        ):
            with self.subTest(args=args, non_interactive=non_interactive):
                proc = self.public(args, non_interactive=non_interactive)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                payload = json.loads(proc.stdout)
                self.assertEqual(payload["mode"], "full-disposable")
                self.assertTrue(payload["dryRun"])
                self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
                self.assertEqual(list(self.home.iterdir()), [])

    def test_dl18_shell_handoff_selects_full_disposable(self):
        selected = self.source_shell(
            SH00,
            'set +e; dl_sh40_subcommand test --mode=full-disposable --dry-run --json; printf "%s" "$?"',
        )
        self.assertEqual(selected.returncode, 0, selected.stderr)
        self.assertEqual(selected.stdout, "0")
        spaced = self.source_shell(
            SH00,
            'set +e; dl_sh40_subcommand test --mode full-disposable; printf "%s" "$?"',
        )
        self.assertEqual(spaced.stdout, "0", spaced.stderr)
        refused = self.source_shell(
            SH00,
            'set +e; dl_sh40_subcommand test --mode=not-a-mode; printf "%s" "$?"',
        )
        self.assertEqual(refused.stdout, "1", refused.stderr)

    def test_dl18_app_dispatch_runs_the_dry_run_matrix(self):
        out = io.StringIO()
        err = io.StringIO()
        rc = app.cli_main(
            ["test", "--mode=full-disposable", "--dry-run", "--json"],
            stdout=out,
            stderr=err,
            environ=self.env(),
        )
        self.assertEqual(rc, 0, err.getvalue() + out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["mode"], "full-disposable")
        self.assertTrue(payload["dryRun"])
        self.assertIsNone(app.evaluate_gate(["test", "--mode", "full-disposable"]))
        self.assertIsNone(app.evaluate_gate(["test", "--mode=full-disposable"], stage=5))

    def test_dl146_show_grant_pubkey_dispatches_and_dry_run_writes_nothing(self):
        code, refusal = app._parse_lifecycle(["migrate", "show-grant-pubkey", "--dry-run"])
        self.assertEqual((code, refusal), (None, None))
        self.assertIn("show-grant-pubkey", app.MIGRATE_FLAGS)
        before = sorted(path.name for path in self.deploy.rglob("*"))
        proc = self.public(["migrate", "show-grant-pubkey", "--dry-run"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["created"])
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
        after = sorted(path.name for path in self.deploy.rglob("*"))
        self.assertEqual(before, after)
        shell = self.source_shell(
            SH40,
            "declare -F dl_migrate_show_grant_pubkey >/dev/null; printf adapter",
        )
        self.assertEqual(shell.stdout, "adapter", shell.stderr)

    def test_dl95_and_dl53_import_and_cleanup_flags_reach_the_handler(self):
        missing = "/nonexistent-e4-drill.tar"
        mapped = "mega2@sha256:" + ("ab" * 32)
        forms = (
            ["migrate", "import", "--intent=drill", missing, "--passphrase-file", str(self.root / "secret")],
            ["migrate", "import", "--intent=drill", missing, "--passphrase-file=" + str(self.root / "secret")],
            ["migrate", "import", "--intent=drill", missing, "--drill-policy", "retain"],
            ["migrate", "import", "--intent=drill", missing, "--drill-policy=destroy"],
            ["migrate", "import", "--intent=drill", missing, "--map-image", mapped],
            ["migrate", "import", "--intent=drill", missing, "--map-image=" + mapped],
        )
        for args in forms:
            with self.subTest(args=args):
                gate, refusal = app._parse_lifecycle(args)
                self.assertIsNone(refusal, refusal)
                self.assertEqual(gate, "MIGRATE_DRILL_NOT_YET_ENABLED")
                proc = self.public(args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(_error(proc), "DRILL_ARCHIVE_REQUIRED")
        cleanup_forms = (
            ["migrate", "drill-cleanup", "--run-id", "dltest-e4"],
            ["migrate", "drill-cleanup", "--run-id=dltest-e4"],
        )
        for args in cleanup_forms:
            with self.subTest(args=args):
                gate, refusal = app._parse_lifecycle(args)
                self.assertIsNone(refusal, refusal)
                self.assertEqual(gate, "MIGRATE_DRILL_NOT_YET_ENABLED")
                proc = self.public(args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                report = json.loads(proc.stdout)
                self.assertEqual(report["scanned"], 0)
                self.assertEqual(report["cleaned"], [])

    def test_dl154_cutover_operands_are_forwarded(self):
        bundle = "/nonexistent-e4-cutover.tar"
        receipt = "/nonexistent-e4-grant.json"
        secret = str(self.root / "cutover-secret")
        cases = (
            (["migrate", "export", "--intent=cutover"], "CUTOVER_BUNDLE_REQUIRED"),
            (["migrate", "export", "--intent=cutover", bundle], "CUTOVER_BUNDLE_REQUIRED"),
            (["migrate", "export", bundle, "--intent=cutover"], "CUTOVER_BUNDLE_REQUIRED"),
            (["migrate", "authorize-cutover"], "CUTOVER_GRANT_REQUIRED"),
            (["migrate", "authorize-cutover", receipt], "CUTOVER_GRANT_REQUIRED"),
            (["migrate", "authorize-cutover", "--grant-receipt", receipt], "CUTOVER_GRANT_REQUIRED"),
            (["migrate", "authorize-cutover", "--grant-receipt=" + receipt], "CUTOVER_GRANT_REQUIRED"),
            (
                ["migrate", "import", "--intent=cutover", bundle, "--grant-receipt", receipt, "--passphrase-file", secret],
                "CUTOVER_BUNDLE_REQUIRED",
            ),
            (
                ["migrate", "import", "--intent=cutover", "--grant-receipt=" + receipt, "--passphrase-file=" + secret, bundle],
                "CUTOVER_BUNDLE_REQUIRED",
            ),
        )
        for args, code in cases:
            with self.subTest(args=args):
                gate, refusal = app._parse_lifecycle(args)
                self.assertIsNone(refusal, refusal)
                self.assertEqual(gate, "MIGRATE_CUTOVER_NOT_YET_ENABLED")
                self.assertIsNone(app.evaluate_gate(args))
                self.assertEqual(app.evaluate_gate(args, stage=5), "MIGRATE_CUTOVER_NOT_YET_ENABLED")
                proc = self.public(args)
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertEqual(_error(proc), code)
                self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)
                self.assertNotIn("UNKNOWN_ARGUMENT", proc.stderr)

    def test_dl94_bare_revoke_receipt_is_required_and_a_path_stays_on_the_gate(self):
        bare = ["migrate", "unfreeze", "--revoke-receipt"]
        self.assertEqual(
            app._parse_lifecycle(bare),
            ("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", None),
        )
        self.assertEqual(app.evaluate_gate(bare, stage=5), "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED")
        self.assertIsNone(app.evaluate_gate(bare))
        proc = self.public(bare)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        body = json.loads(proc.stderr)
        self.assertEqual(body["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        self.assertEqual(body["error"]["message"], REVOKE_BARE)
        self.assertNotIn("MISSING_VALUE", proc.stderr)
        shell = self.source_shell(SH40, "dl_migrate unfreeze --revoke-receipt")
        self.assertEqual(shell.returncode, 2, shell.stdout + shell.stderr)
        self.assertEqual(json.loads(shell.stderr)["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        wrapper = self.source_shell(SH40, "dl_migrate_unfreeze_revoke")
        self.assertEqual(wrapper.returncode, 2, wrapper.stdout + wrapper.stderr)
        self.assertEqual(json.loads(wrapper.stderr)["error"]["code"], "REVOKE_RECEIPT_REQUIRED")
        missing = self.public(["migrate", "unfreeze", "--revoke-receipt", "/nonexistent-e4-receipt.json"])
        self.assertEqual(_error(missing), "REVOKE_RECEIPT_REQUIRED")
        empty = self.public(["migrate", "unfreeze", "--revoke-receipt="])
        self.assertEqual(_error(empty), "UNKNOWN_ARGUMENT")

    def test_delivered_post_127_gates_stay_open(self):
        opened = (
            ["test", "--mode=reversible-write"],
            ["backup"],
            ["backup", "verify"],
            ["restore", "--confirm-destroy"],
            ["update", "--check"],
            ["update"],
            ["migrate", "unfreeze"],
            ["migrate", "export", "--intent=drill", "--quiesce-briefly"],
            ["migrate", "unfreeze", "--revoke-receipt", "/nonexistent-e4-receipt.json"],
            ["migrate", "import", "--intent=drill"],
            ["migrate", "drill-cleanup"],
            ["migrate", "prepare-target"],
            ["migrate", "revoke-cutover"],
            ["migrate", "export", "--intent=cutover"],
            ["migrate", "import", "--intent=cutover"],
            ["migrate", "authorize-cutover"],
        )
        for args in opened:
            with self.subTest(args=args):
                self.assertIsNone(app.evaluate_gate(args))
        self.assertTrue(app.DELIVERED_CLOSURES.issuperset({128, 131, 115, 136, 32, 77, 93, 114, 94, 95, 112, 154}))

    def test_dl97_cutover_import_accepts_target_server_address(self):
        """DL-97 AC4: a physically bound cutover archive names its rebind target."""
        bundle = "/nonexistent-e4-bound.tar"
        receipt = "/nonexistent-e4-grant.json"
        secret = str(self.root / "cutover-secret")
        address = "192.0.2.9"
        for form in (["--target-server-address", address], ["--target-server-address=" + address]):
            with self.subTest(form=form):
                args = ["migrate", "import", "--intent=cutover", bundle, "--grant-receipt", receipt,
                        "--passphrase-file", secret, *form]
                options = {}
                self.assertEqual(app._parse_lifecycle(args, migrate_options=options), ("MIGRATE_CUTOVER_NOT_YET_ENABLED", None))
                self.assertEqual(options["target_server_address"], address)
                self.assertEqual(options["archive"], bundle)
                self.assertIsNone(app.evaluate_gate(args))
                self.assertEqual(app.evaluate_gate(args, stage=5), "MIGRATE_CUTOVER_NOT_YET_ENABLED")
        refusals = (
            (["--target-server-address"], "The option requires a value."),
            (["--target-server-address", "--dry-run"], "The option requires a value."),
            (["--target-server-address="], "The option requires a non-empty value."),
            (["--target-server-address", address, "--target-server-address=" + address], "Duplicate option is not accepted."),
            (["--target-server-address", address, "--target-server-port", "443"], "The argument is not registered."),
        )
        for form, message in refusals:
            with self.subTest(form=form):
                args = ["migrate", "import", "--intent=cutover", bundle, *form]
                self.assertEqual(app._parse_lifecycle(args), (None, ("UNKNOWN_ARGUMENT", message)))
        # Other migrate routes keep their own registries.
        self.assertEqual(app._parse_lifecycle(["migrate", "export", "--intent=cutover", "--target-server-address", address]),
                         (None, ("UNKNOWN_ARGUMENT", "The argument is not registered.")))
        self.assertEqual(app._parse_lifecycle(["migrate", "drill-cleanup", "--target-server-address", address]),
                         (None, ("UNKNOWN_ARGUMENT", "The argument is not registered.")))

    def test_dl97_target_server_address_reaches_the_migrator_unchanged(self):
        from deploy_local.py import migrator

        captured = []

        def record(argv, **_kwargs):
            captured.append(list(argv))
            return 0

        address = "2001:db8::9"
        args = ["migrate", "import", "--intent=cutover", "--target-server-address", address, "/nonexistent-e4-bound.tar"]
        with mock.patch.object(migrator, "migrate_cli", record):
            err = io.StringIO()
            self.assertEqual(app._lifecycle_route(args, None, err), 0, err.getvalue())
            self.assertEqual(captured, [args[1:]])
            out = io.StringIO()
            err = io.StringIO()
            self.assertEqual(app.cli_main(args, stdout=out, stderr=err, environ=self.env()), 0, err.getvalue())
        self.assertEqual(captured, [args[1:], args[1:]])
        # The public front door does not reject the option at its own parser;
        # the migrator's registry decides what the bound archive needs next.
        proc = self.public(["migrate", "import", "--intent=cutover", "--target-server-address", address,
                            "/nonexistent-e4-bound.tar", "--grant-receipt", "/nonexistent-e4-grant.json"])
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertNotIn("The argument is not registered.", proc.stderr + proc.stdout)
        self.assertNotIn("UNKNOWN_SUBCOMMAND", proc.stderr)

    def test_authority_environ_forwards_the_state_pull_policy(self):
        environ = app._authority_environ({}, {"values": {"images.pull_policy": "never"}})
        self.assertEqual(environ["DEPLOY_PULL_POLICY"], "never")
        for key in ("MEGA2_DEPLOY_PULL_POLICY", "DL_PULL_POLICY", "DEPLOY_PULL_POLICY"):
            given = {key: "always"}
            self.assertEqual(app._authority_environ(given, {"values": {"images.pull_policy": "never"}}), given)
        self.assertNotIn("DEPLOY_PULL_POLICY", app._authority_environ({}, {"values": {"images.pull_policy": ""}}))
        self.assertNotIn("DEPLOY_PULL_POLICY", app._authority_environ({}, None))

    def test_public_help_lists_the_cli_entry_points_in_both_languages(self):
        for language in ("en", "zh"):
            with self.subTest(language=language):
                proc = subprocess.run(
                    ["bash", str(SCRIPT), "--help"], env={**self.env(), "MEGA2_DEPLOY_LANG": language},
                    capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                for token in ("platform compose", "platform volumes", "--print-config", "--dry-run", "--events ", "--json ", "--self-test"):
                    self.assertIn(token, proc.stdout)
                self.assertEqual(sorted(self.home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
