"""DL-28: MegaUI automation options and Feishu SSO (32B unpadded base64url HMAC)."""

import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.test_deploy_local_upgrade import upgrade_jobs
from deploy_local.py import app
from deploy_local.py import compose_gen
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema
from deploy_local.py import secrets_mgr as sm


ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy-local.sh"


# Direct apply fixtures use a simulated engine with no authority container
# or deployment manifest. Keep these adapters local to that shell.
_FAKE_AUTHORITY = """
dl15_precheck_write() { return 0; }
dl15_run_guarded() { shift; "$@"; }
dl15_authority_override_path() { return 1; }
dl_post_deploy_test() { return 0; }
"""


class _Stream:
    def __init__(self):
        self.text = ""

    def write(self, data):
        self.text += data

    def flush(self):
        return None


def _b64url(raw_bytes):
    return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii")


def _megaui_state(**cli):
    base = {
        "deployment.mode": "megaui",
        "deployment.deploy_dir": "/srv/mega2",
        "deployment.project_name": "mega2",
    }
    base.update(cli)
    return schema.load_state(cli_values=base, environ={})


def _parse_yaml_service_env(yaml_text, service):
    in_services = False
    in_service = False
    in_env = False
    env = {}
    for raw in yaml_text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if indent == 0:
            in_services = line == "services:"
            in_service = False
            in_env = False
        elif in_services and indent == 2 and line.endswith(":"):
            in_service = line[:-1] == service
            in_env = False
        elif in_service and indent == 4:
            in_env = line == "environment:"
        elif in_env and indent == 6 and ":" in line:
            key, raw_val = line.split(":", 1)
            val = raw_val.strip()
            if val.startswith('"') and val.endswith('"'):
                val = json.loads(val)
            env[key.strip()] = val.replace("$$", "$")
    return env


class MegauiFeishuTests(unittest.TestCase):
    def test_dl28_tui_only_megaui_options_are_registered_and_effective(self):
        for key, env in (
            ("megaui.feishu.enabled", "FEISHU_ENABLED"),
            ("megaui.feishu.app_id", "FEISHU_APP_ID"),
            ("megaui.feishu.app_secret", "FEISHU_APP_SECRET"),
            ("megaui.feishu.otp_hmac_key", "ENTERPRISE_OTP_HMAC_KEY"),
            ("megaui.auth.mode", "MEGA2_AUTH_MODE"),
            ("megaui.site_name", "MEGA2_SITE_NAME"),
            ("megaui.admin_emails", "MEGA2_ADMIN_EMAILS"),
            ("megaui.email_provider", "MEGA2_EMAIL_PROVIDER"),
            ("megaui.smtp_host", "MEGA2_SMTP_HOST"),
            ("megaui.oauth.enabled", "MEGA2_OAUTH_ENABLED"),
            ("megaui.sms.enabled", "MEGA2_SMS_ENABLED"),
            ("ai.api_key", "MEGA2_AI_API_KEY"),
        ):
            with self.subTest(key=key):
                self.assertIn(key, schema.OPTIONS)
                self.assertEqual(schema.OPTIONS[key]["env"], env)
                self.assertIn(env, schema.OPTIONS[key]["aliases"])
        ambient = {
            "AI_API_KEY": "sk-ambient",
            "AI_MODEL": "ambient-model",
            "AI_BASE_URL": "https://ambient.example/v1",
            "AUTH_MODE": "enterprise",
            "SMTP_HOST": "ambient.smtp.example",
            "SMTP_PORT": "2525",
            "SMTP_USER": "ambient-user",
            "SMTP_PASS": "ambient-pass",
            "EMAIL_PROVIDER": "resend",
            "SMS_ENABLED": "true",
            "GITHUB_CLIENT_SECRET": "gh-ambient",
            "MEGA_SITE_NAME": "AmbientSite",
        }
        ambient_state = schema.load_state(environ=ambient)
        self.assertEqual(ambient_state["provenance"]["ai.api_key"], "default")
        self.assertEqual(ambient_state["provenance"]["megaui.auth.mode"], "default")
        self.assertEqual(ambient_state["provenance"]["megaui.site_name"], "default")
        self.assertEqual(ambient_state["values"]["megaui.site_name"], "Mega")
        self.assertEqual(ambient_state["values"]["megaui.email_provider"], "test")
        self.assertEqual(compose_gen.dl28_megaui_env(ambient_state), {})

        state = schema.load_state(
            environ={
                "MEGA2_SITE_NAME": "Docs",
                "MEGA2_EMAIL_PROVIDER": "smtp",
                "MEGA2_OAUTH_ENABLED": "true",
            }
        )
        self.assertEqual(state["values"]["megaui.site_name"], "Docs")
        self.assertEqual(state["values"]["megaui.email_provider"], "smtp")
        self.assertIs(state["values"]["megaui.oauth.enabled"], True)
        env = compose_gen.dl28_megaui_env(state)
        self.assertEqual(env["MEGA_SITE_NAME"], "Docs")
        self.assertEqual(env["MEGA_WORKSPACE_NAME"], "Docs")
        self.assertEqual(env["EMAIL_PROVIDER"], "smtp")
        self.assertEqual(env["OAUTH_ENABLED"], "true")
        self.assertNotIn("AUTH_MODE", env)
        self.assertNotIn("AUTH_PROVIDER", env)

    def test_dl28_default_megaui_omits_defaults_and_preserves_dl_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            default_state = compose_gen.state_from_env(
                {
                    "DL_MODE": "megaui",
                    "DL_PLATFORM": "linux",
                    "DL_PROJECT": "p1",
                    "DL_DEPLOY_DIR_CLI": tmp,
                    "AI_API_KEY": "sk-ambient",
                    "AUTH_MODE": "enterprise",
                }
            )
            self.assertEqual(compose_gen.dl28_megaui_env(default_state), {})
            model = compose_gen.build_model(default_state)
            self.assertEqual(model["services"]["megaui-next"].get("environment", {}), {})

            wizard_state = compose_gen.state_from_env(
                {
                    "DL_MODE": "megaui",
                    "DL_PLATFORM": "linux",
                    "DL_PROJECT": "p1",
                    "DL_DEPLOY_DIR_CLI": tmp,
                    "DL_SITE_NAME": "Docs",
                    "DL_EMAIL_PROVIDER": "smtp",
                    "DL_SMTP_PORT": "2525",
                    "MEGA2_SITE_NAME": "EnvSite",
                }
            )
            env = compose_gen.dl28_megaui_env(wizard_state)
            self.assertEqual(env["MEGA_SITE_NAME"], "Docs")
            self.assertEqual(env["MEGA_WORKSPACE_NAME"], "Docs")
            self.assertEqual(env["EMAIL_PROVIDER"], "smtp")
            self.assertEqual(env["SMTP_PORT"], "2525")
            self.assertNotIn("AUTH_MODE", env)

    def test_dl28_feishu_requires_app_id_and_app_secret_including_late_updates(self):
        for cli in (
            {"megaui.feishu.enabled": True},
            {"megaui.feishu.enabled": True, "megaui.feishu.app_id": "cli_x"},
            {"megaui.feishu.enabled": True, "megaui.feishu.app_secret": "s3cret"},
            {"megaui.feishu.enabled": True, "megaui.feishu.app_id": "   ", "megaui.feishu.app_secret": "s3cret"},
            {"megaui.feishu.enabled": True, "megaui.feishu.app_id": "cli_x", "megaui.feishu.app_secret": "   "},
            {"feishu.enabled": True},
        ):
            with self.subTest(cli=sorted(cli)):
                with self.assertRaises(schema.ConfigError) as caught:
                    schema.load_state(cli_values=cli, environ={})
                self.assertEqual(caught.exception.code, "FEISHU_CREDENTIALS_REQUIRED")
        with self.assertRaises(schema.ConfigError) as bad_otp:
            schema.load_state(cli_values={"feishu.enabled": True, "feishu.otp_hmac_key": "abc="}, environ={})
        self.assertEqual(bad_otp.exception.code, "INVALID_OTP_HMAC_KEY")
        aliased = schema.load_state(
            cli_values={
                "feishu.enabled": True,
                "feishu.client_id": "cli_alias",
                "feishu.client_secret": "secret_alias",
            },
            environ={},
        )
        self.assertIs(aliased["values"]["megaui.feishu.enabled"], True)
        self.assertEqual(aliased["values"]["megaui.feishu.app_id"], "cli_alias")
        self.assertEqual(aliased["values"]["megaui.feishu.app_secret"], "secret_alias")
        self.assertEqual(schema.persistent_state(aliased), {"megaui.feishu.enabled": True})
        self.assertEqual(schema.state_document(aliased)["values"]["feishu.client_id"], "<redacted>")
        self.assertEqual(schema.state_document(aliased)["values"]["feishu.client_secret"], "<redacted>")
        state = schema.load_state(
            cli_values={
                "megaui.feishu.enabled": True,
                "megaui.feishu.app_id": "cli_x",
                "megaui.feishu.app_secret": "s3cret",
            },
            environ={},
        )
        self.assertIs(state["values"]["megaui.feishu.enabled"], True)

        # Late updates on both commit/prepare entry points must refuse before taking OTP lock or writing.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            for partial in (
                {},
                {"megaui.feishu.app_id": "cli_x"},
                {"megaui.feishu.app_secret": "s3cret"},
            ):
                for entry_name in ("commit_images", "prepare_dlwb_override"):
                    with self.subTest(entry=entry_name, partial=sorted(partial)):
                        st = _megaui_state(**{"deployment.deploy_dir": str(root), **partial})
                        dest = root / f"{entry_name}.yml"
                        if entry_name == "commit_images":
                            rc, err = compose_gen.commit_images(
                                st, dest, updates=[("megaui.feishu.enabled", True)]
                            )
                        else:
                            rc, info = compose_gen.prepare_dlwb_override(
                                st, dest, probe_ports=False, updates=[("megaui.feishu.enabled", True)]
                            )
                            err = info.get("error")
                        self.assertEqual(rc, 2)
                        self.assertIsNotNone(err)
                        self.assertEqual(err.code, "FEISHU_CREDENTIALS_REQUIRED")
                        self.assertFalse(dest.exists())
                        self.assertFalse((root / "secrets").exists())

    def test_dl28_generated_otp_key_is_32_byte_unpadded_base64url_and_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            authority = Path(tmp) / "deploy" / "secrets" / "mega2"
            authority.mkdir(parents=True, mode=0o700)
            path = authority / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            real_token_bytes = secrets.token_bytes
            token_calls = []

            def spy_token_bytes(n):
                raw = real_token_bytes(n)
                token_calls.append((n, raw))
                return raw

            with mock.patch.object(compose_gen._dl28_secrets, "token_bytes", side_effect=spy_token_bytes):
                out1 = Path(tmp) / "out1.yml"
                st1 = _megaui_state(
                    **{
                        "deployment.deploy_dir": str(Path(tmp) / "deploy"),
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_x",
                        "megaui.feishu.app_secret": "s3cret-value",
                    }
                )
                rc1, err1 = compose_gen.commit_images(st1, out1)
                self.assertEqual(rc1, 0, err1)
            key = path.read_text(encoding="utf-8").strip()
            self.assertEqual(len(token_calls), 1)
            self.assertEqual(token_calls[0][0], 32)
            self.assertEqual(
                key,
                base64.urlsafe_b64encode(token_calls[0][1]).decode("ascii").rstrip("="),
            )
            self.assertNotIn("=", key)
            self.assertEqual(len(base64.urlsafe_b64decode(key + "=")), 32)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), key)
            inode_before = path.stat().st_ino
            out1b = Path(tmp) / "out1b.yml"
            rc1b, err1b = compose_gen.commit_images(st1, out1b)
            self.assertEqual(rc1b, 0, err1b)
            self.assertEqual(path.read_text(encoding="utf-8").strip(), key)
            self.assertEqual(path.stat().st_ino, inode_before)

            authority2 = Path(tmp) / "deploy2" / "secrets" / "mega2"
            authority2.mkdir(parents=True, mode=0o700)
            path2 = authority2 / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            out2 = Path(tmp) / "out2.yml"
            st2 = _megaui_state(
                **{
                    "deployment.deploy_dir": str(Path(tmp) / "deploy2"),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            rc2, err2 = compose_gen.commit_images(st2, out2)
            self.assertEqual(rc2, 0, err2)
            key2 = path2.read_text(encoding="utf-8").strip()
            self.assertNotEqual(key2, key)

    def test_dl28_manual_otp_key_must_be_unpadded_32_byte_base64url(self):
        valid = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii").rstrip("=")
        self.assertEqual(schema.coerce_value("megaui.feishu.otp_hmac_key", valid), valid)
        non_canonical = "A" * 42 + "B"
        for bad in (
            valid + "=",
            "short",
            "x" * 44,
            "!" * 43,
            base64.b64encode(bytes(32)).decode("ascii"),
            non_canonical,
        ):
            with self.subTest(bad=bad[:12]):
                with self.assertRaises(schema.ConfigError) as caught:
                    schema.coerce_value("megaui.feishu.otp_hmac_key", bad)
                self.assertEqual(caught.exception.code, "INVALID_OTP_HMAC_KEY")
        with tempfile.TemporaryDirectory() as tmp:
            deploy = Path(tmp) / "deploy"
            authority = deploy / "secrets" / "mega2"
            authority.mkdir(parents=True, mode=0o700)
            path = authority / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            rc_bad, err_bad = compose_gen.commit_images(
                _megaui_state(
                    **{
                        "deployment.deploy_dir": str(deploy),
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_x",
                        "megaui.feishu.app_secret": "s3cret-value",
                    }
                ),
                Path(tmp) / "bad.yml",
                updates=[("megaui.feishu.otp_hmac_key", "not-base64url")],
            )
            self.assertEqual(rc_bad, 2)
            self.assertEqual(err_bad.code, "INVALID_OTP_HMAC_KEY")
            self.assertFalse(path.exists())

    def test_dl28_render_pure_and_failed_commit_preserves_prior_key_and_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            rendered = compose_gen.render_state(state)
            self.assertIn("ENTERPRISE_OTP_HMAC_KEY:", rendered)
            key_path = compose_gen.dl28_otp_key_path(root / "secrets" / "mega2")
            self.assertFalse(key_path.exists())

            initial_key = "A" * 43
            replacement_key = "A" * 42 + "E"
            key_path.parent.mkdir(mode=0o700, parents=True)
            key_path.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)

            replace_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            rc, err = compose_gen.commit_images(replace_state, root / compose_gen.ROOT_COMPOSE_NAMES[0])
            self.assertEqual(rc, 2)
            self.assertEqual(err.code, "ROOT_COMPOSE_IMMUTABLE")
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), initial_key)

            # Direction 1: invalid existing key file must abort before overwriting existing dest.
            bad_root = Path(tmp) / "bad_existing"
            bad_key = compose_gen.dl28_otp_key_path(bad_root / "secrets" / "mega2")
            bad_key.parent.mkdir(mode=0o700, parents=True)
            bad_key.write_text("invalid\n", encoding="utf-8")
            os.chmod(bad_key, 0o600)
            dest_keep = bad_root / "override.yml"
            dest_keep.write_text("old\n", encoding="utf-8")
            bad_replace_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(bad_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            rc_bad, err_bad = compose_gen.commit_images(bad_replace_state, dest_keep)
            self.assertEqual(rc_bad, 2)
            self.assertEqual(err_bad.code, "INVALID_OTP_HMAC_KEY")
            self.assertEqual(dest_keep.read_text(encoding="utf-8"), "old\n")

            # Direction 2: late os.replace failure on second swap rolls back key file too.
            rollback_root = Path(tmp) / "rollback_commit"
            rb_key = compose_gen.dl28_otp_key_path(rollback_root / "secrets" / "mega2")
            rb_key.parent.mkdir(mode=0o700, parents=True)
            rb_key.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(rb_key, 0o600)
            rb_dest = rollback_root / "override.yml"
            rb_dest.write_text("old\n", encoding="utf-8")
            rb_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(rollback_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            real_replace = os.replace
            calls = []

            def fail_dest_replace(src, dst):
                calls.append(Path(dst).name)
                if Path(dst).resolve() == rb_dest.resolve() and ".rollback-" not in str(src):
                    raise OSError("simulated swap failure")
                return real_replace(src, dst)

            with mock.patch("os.replace", side_effect=fail_dest_replace):
                with self.assertRaises(OSError):
                    compose_gen.commit_images(rb_state, rb_dest)
            self.assertEqual(rb_dest.read_text(encoding="utf-8"), "old\n")
            self.assertEqual(rb_key.read_text(encoding="utf-8").strip(), initial_key)

            # Direction 2a-reuse: KeyboardInterrupt after os.replace during key-reuse commit still restores rb_dest.
            state_with_existing_key = _megaui_state(
                **{
                    "deployment.deploy_dir": str(rollback_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            rb_key.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(rb_key, 0o600)
            rb_dest.write_text("old\n", encoding="utf-8")
            os.chmod(rb_dest, 0o600)
            fired = []

            def interrupt_after_rename(src, dst):
                real_replace(src, dst)
                if Path(dst).resolve() == rb_dest.resolve() and not fired:
                    fired.append(True)
                    raise KeyboardInterrupt()

            before = rb_dest.read_bytes()
            with mock.patch("os.replace", side_effect=interrupt_after_rename):
                with self.assertRaises(KeyboardInterrupt):
                    compose_gen.commit_images(state_with_existing_key, rb_dest)
            self.assertTrue(fired)
            self.assertEqual(rb_dest.read_bytes(), before)
            self.assertEqual(rb_key.read_text(encoding="utf-8").strip(), initial_key)

            # Direction 2b: faulting os.chmod on rb_dest or rb_key must not leave key/override mismatched.
            real_chmod = os.chmod
            for fault_target in (rb_dest, rb_key):
                rb_key.write_text(initial_key + "\n", encoding="utf-8")
                real_chmod(rb_key, 0o600)
                rb_dest.write_text("old\n", encoding="utf-8")
                real_chmod(rb_dest, 0o600)
                faulted = [False]

                def fail_chmod_once(path, mode, *args, _target=fault_target, _faulted=faulted, **kwargs):
                    if not _faulted[0] and Path(path).resolve() == _target.resolve():
                        _faulted[0] = True
                        raise OSError(f"simulated chmod failure on {_target.name}")
                    return real_chmod(path, mode, *args, **kwargs)

                with mock.patch("os.chmod", side_effect=fail_chmod_once):
                    try:
                        rc_ch, err_ch = compose_gen.commit_images(rb_state, rb_dest)
                        self.assertEqual(rc_ch, 0, err_ch)
                        self.assertEqual(rb_key.read_text(encoding="utf-8").strip(), replacement_key)
                        self.assertIn(replacement_key, rb_dest.read_text(encoding="utf-8"))
                        self.assertEqual(stat.S_IMODE(rb_key.stat().st_mode), 0o600)
                        self.assertEqual(stat.S_IMODE(rb_dest.stat().st_mode), 0o600)
                    except OSError:
                        self.assertEqual(rb_dest.read_text(encoding="utf-8"), "old\n")
                        self.assertEqual(rb_key.read_text(encoding="utf-8").strip(), initial_key)

            # Direction 2c: directory fsync failure after swaps rolls back both rb_key and rb_dest.
            rb_key.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(rb_key, 0o600)
            rb_dest.write_text("old\n", encoding="utf-8")
            os.chmod(rb_dest, 0o600)
            real_fsync_dir = compose_gen._dl28_fsync_dir
            fsync_faulted = [False]

            def fail_dir_fsync_after_swap(directory):
                if not fsync_faulted[0] and Path(directory).resolve() == rb_key.parent.resolve() and rb_key.read_text(encoding="utf-8").strip() == replacement_key:
                    fsync_faulted[0] = True
                    raise OSError("simulated dir fsync failure")
                return real_fsync_dir(directory)

            with mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=fail_dir_fsync_after_swap):
                with self.assertRaises(OSError):
                    compose_gen.commit_images(rb_state, rb_dest)
            self.assertEqual(rb_dest.read_text(encoding="utf-8"), "old\n")
            self.assertEqual(rb_key.read_text(encoding="utf-8").strip(), initial_key)

            # Direction 2d: crash between key replace and dest replace recovers via pending commit journal.
            crash_root = Path(tmp) / "crash_between_renames"
            cr_key = compose_gen.dl28_otp_key_path(crash_root / "secrets" / "mega2")
            cr_key.parent.mkdir(mode=0o700, parents=True)
            cr_key.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(cr_key, 0o600)
            cr_dest = crash_root / "override.yml"
            cr_dest.write_text("old\n", encoding="utf-8")
            cr_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(crash_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic") as skip_rb:
                # Simulate hard crash right after cr_key swap by failing cr_dest replace without running rollback.
                skip_rb.side_effect = SystemExit(99)

                def crash_before_dest(src, dst):
                    if Path(dst).resolve() == cr_dest.resolve():
                        raise SystemExit(99)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_before_dest):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(cr_state, cr_dest)
            # After hard crash between swaps, pending journal exists and recovery restores initial_key.
            self.assertTrue((cr_key.parent / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(cr_key.parent)]), 0)
            self.assertEqual(cr_key.read_text(encoding="utf-8").strip(), initial_key)
            self.assertEqual(cr_dest.read_text(encoding="utf-8"), "old\n")
            self.assertFalse((cr_key.parent / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertFalse((cr_key.parent / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())

            # P1-3: intervening third-generation mutation must refuse with OTP_GENERATION_MISMATCH
            # and preserve both live targets and journal evidence.
            third_key = _b64url(b"Z" * 32)
            for mismatch_case in ("both_mutated", "dest_only_mutated", "absent_prior_created"):
                with self.subTest(mismatch_case=mismatch_case):
                    m_root = Path(tmp) / f"pending_mismatch_{mismatch_case}"
                    m_key = compose_gen.dl28_otp_key_path(m_root / "secrets" / "mega2")
                    m_key.parent.mkdir(mode=0o700, parents=True)
                    m_dest = m_root / "override.yml"
                    if mismatch_case != "absent_prior_created":
                        m_key.write_text(initial_key + "\n", encoding="utf-8")
                        os.chmod(m_key, 0o600)
                        m_dest.write_text("old\n", encoding="utf-8")
                        os.chmod(m_dest, 0o600)
                    m_state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(m_root),
                            "megaui.feishu.enabled": True,
                            "megaui.feishu.app_id": "cli_x",
                            "megaui.feishu.app_secret": "s3cret-value",
                            "megaui.feishu.otp_hmac_key": replacement_key,
                        }
                    )
                    with (
                        mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)),
                        mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(99)),
                    ):
                        def crash_m_dest(src, dst):
                            if Path(dst).resolve() == m_dest.resolve():
                                raise SystemExit(99)
                            return real_replace(src, dst)

                        with mock.patch("os.replace", side_effect=crash_m_dest):
                            with self.assertRaises(SystemExit):
                                compose_gen.commit_images(m_state, m_dest)
                    pending_file = m_key.parent / compose_gen._DL28_PENDING_COMMIT_NAME
                    self.assertTrue(pending_file.exists())
                    if mismatch_case == "both_mutated":
                        m_key.write_text(third_key + "\n", encoding="utf-8")
                        os.chmod(m_key, 0o600)
                        m_dest.write_text("newer\n", encoding="utf-8")
                        os.chmod(m_dest, 0o600)
                    elif mismatch_case == "dest_only_mutated":
                        m_dest.write_text("newer\n", encoding="utf-8")
                        os.chmod(m_dest, 0o600)
                    else:
                        m_dest.write_text("newer\n", encoding="utf-8")
                        os.chmod(m_dest, 0o600)
                    with self.assertRaises(schema.ConfigError) as mm_err:
                        compose_gen._cli(["dl28-recover-pending", str(m_key.parent)])
                    self.assertEqual(mm_err.exception.code, "OTP_GENERATION_MISMATCH")
                    self.assertTrue(pending_file.exists())
                    if mismatch_case == "both_mutated":
                        self.assertEqual(m_key.read_text(encoding="utf-8").strip(), third_key)
                        self.assertTrue((m_key.parent / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())
                    else:
                        self.assertEqual(m_key.read_text(encoding="utf-8").strip(), replacement_key)
                    self.assertEqual(m_dest.read_text(encoding="utf-8"), "newer\n")

            # Direction 2e: interrupted rollback after restoring old key (before restoring override)
            # must still roll back BOTH key and override on recovery; pure _dl28_resolve_otp_key recovers
            # under lock or refuses when private dir is read-only.
            int_root = Path(tmp) / "interrupted_rollback"
            int_key = compose_gen.dl28_otp_key_path(int_root / "secrets" / "mega2")
            int_key.parent.mkdir(mode=0o700, parents=True)
            int_key.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(int_key, 0o600)
            int_dest = int_root / "override.yml"
            int_dest.write_text("old-override\n", encoding="utf-8")
            os.chmod(int_dest, 0o600)
            int_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(int_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            int_fsync_faulted = [False]
            int_restore_calls = [0]
            real_restore_target = compose_gen._dl28_restore_target

            def fail_after_both_swaps(directory):
                if (
                    not int_fsync_faulted[0]
                    and Path(directory).resolve() == int_key.parent.resolve()
                    and int_key.read_text(encoding="utf-8").strip() == replacement_key
                    and replacement_key in int_dest.read_text(encoding="utf-8")
                ):
                    int_fsync_faulted[0] = True
                    raise OSError("simulated post-swap dir fsync failure")
                return real_fsync_dir(directory)

            def crash_after_key_restore(target, prior_exists, prior_bytes, mode):
                int_restore_calls[0] += 1
                if Path(target).resolve() == int_dest.resolve():
                    raise SystemExit(98)
                return real_restore_target(target, prior_exists, prior_bytes, mode)

            with (
                mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=fail_after_both_swaps),
                mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=crash_after_key_restore),
            ):
                with self.assertRaises(SystemExit):
                    compose_gen.commit_images(int_state, int_dest)
            int_pending = int_key.parent / compose_gen._DL28_PENDING_COMMIT_NAME
            self.assertTrue(int_pending.exists())
            self.assertEqual(json.loads(int_pending.read_text(encoding="utf-8"))["phase"], "rolling_back")
            self.assertEqual(int_key.read_text(encoding="utf-8").strip(), initial_key)
            self.assertIn(replacement_key, int_dest.read_text(encoding="utf-8"))

            # Read-only private dir refuses pure resolution while pending journal exists.
            os.chmod(int_key.parent, 0o500)
            try:
                with self.assertRaises(schema.ConfigError) as ro_err:
                    compose_gen._dl28_resolve_otp_key(key_path=int_key)
                self.assertEqual(ro_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            finally:
                os.chmod(int_key.parent, 0o700)

            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(int_key.parent)]), 0)
            self.assertEqual(int_key.read_text(encoding="utf-8").strip(), initial_key)
            self.assertEqual(int_dest.read_text(encoding="utf-8"), "old-override\n")
            self.assertFalse(int_pending.exists())

            # Direction 3: wizard apply_stack failure writes replacement key then restores initial_key alongside override.
            wiz_root = Path(tmp) / "wiz_rollback"
            wiz_state = wiz_root / "state"
            wiz_auth = wiz_state / "secrets" / "p1"
            (wiz_auth / "private").mkdir(parents=True, mode=0o700)
            (wiz_auth / "private" / "ENTERPRISE_OTP_HMAC_KEY").write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(wiz_auth / "private" / "ENTERPRISE_OTP_HMAC_KEY", 0o600)
            (wiz_auth / "deploy-local.compose.yml").write_text("old-compose\n", encoding="utf-8")
            compose_file = wiz_root / "compose.yml"
            compose_file.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n  megaui-next:\n    image: genedna/megaui:latest\n", encoding="utf-8")
            env = {
                k: v for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR")
            }
            env.update({
                "TMPDIR": str(tmp), "HOME": str(wiz_root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(wiz_state),
                "FEISHU_ENABLED": "true", "FEISHU_APP_ID": "cli_x", "FEISHU_APP_SECRET": "s3cret-value",
                "ENTERPRISE_OTP_HMAC_KEY": replacement_key,
            })
            wiz_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                'DL28_FEISHU_OVERRIDE=true; '
                'make_py_runtime; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    if [[ -n "${DL06_LABELS_FILE:-}" ]]; then '
                '      cat "$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY" > "$TEST_ROOT/observed_key_before_fail"; '
                '      return 1; '
                '    fi; '
                '    printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            wiz_proc = subprocess.run(
                ["bash", "-c", wiz_script, "bash", str(DEPLOY), str(wiz_root)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(wiz_proc.returncode, 0)
            self.assertEqual((wiz_root / "observed_key_before_fail").read_text(encoding="utf-8").strip(), replacement_key)
            self.assertEqual((wiz_auth / "private" / "ENTERPRISE_OTP_HMAC_KEY").read_text(encoding="utf-8").strip(), initial_key)
            self.assertEqual((wiz_auth / "deploy-local.compose.yml").read_text(encoding="utf-8"), "old-compose\n")

            concurrent_root = root / "concurrent"
            concurrent_key = compose_gen.dl28_otp_key_path(concurrent_root / "secrets" / "mega2")
            concurrent_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(concurrent_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )

            def _commit_one(idx):
                dest = concurrent_root / f"ov-{idx}.yml"
                rc, err = compose_gen.commit_images(concurrent_state, dest)
                self.assertEqual(rc, 0, err)
                return concurrent_key.read_text(encoding="utf-8").strip()

            with ThreadPoolExecutor(max_workers=4) as pool:
                keys = list(pool.map(_commit_one, range(4)))
            self.assertEqual(len(set(keys)), 1)
            self.assertEqual(concurrent_key.read_text(encoding="utf-8").strip(), keys[0])

    def test_dl28_wipe_preserves_the_existing_otp_key(self):
        """wipe_managed only emits compose down -v (never deletes secrets/<project>/private/);
        prepare_dlwb_override() reuse here and the real apply_stack VOLUME_ACTION=wipe rerun guard AC5 end-to-end."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            out1 = root / "out1.yml"
            rc1, info1 = compose_gen.prepare_dlwb_override(state, out1, probe_ports=False)
            self.assertEqual(rc1, 0, info1)
            key_path = compose_gen.dl28_otp_key_path(root / "secrets" / "mega2")
            key = key_path.read_text(encoding="utf-8").strip()
            self.assertIn(key, out1.read_text(encoding="utf-8"))

            calls = []
            config_loader.wipe_managed(True, True, project="mega2", dry_run=False, runner=lambda argv: calls.append(list(argv)))
            self.assertTrue(calls)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key)

            out2 = root / "out2.yml"
            rc2, info2 = compose_gen.prepare_dlwb_override(state, out2, probe_ports=False)
            self.assertEqual(rc2, 0, info2)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key)
            self.assertIn(key, out2.read_text(encoding="utf-8"))

    def test_dl28_feishu_secrets_only_reach_megaui_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            dollar_secret = "demo${DL28_UNSET}"
            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": dollar_secret,
                    "megaui.sms.auth_token": "sms-tok",
                }
            )
            out = root / "dlwb-override.yml"
            rc, info = compose_gen.prepare_dlwb_override(state, out, probe_ports=False)
            self.assertEqual(rc, 0, info)
            yaml_text = out.read_text(encoding="utf-8")
            self.assertIn("demo$${DL28_UNSET}", yaml_text)

            img_render = compose_gen.render_state(state, images_only=True)
            img_out = root / "dlwb-override-images-only.yml"
            rc_img, info_img = compose_gen.prepare_dlwb_override(
                state, img_out, probe_ports=False, images_only=True
            )
            self.assertEqual(rc_img, 0, info_img)
            img_yaml = img_out.read_text(encoding="utf-8")
            for rendered_label, rendered_yaml in (("render_state", img_render), ("prepare_dlwb_override", img_yaml)):
                parsed_svcs = compose_gen._parse_rendered_override_services(rendered_yaml)
                self.assertIn("mega2", parsed_svcs, rendered_label)
                self.assertIn("megaui-next", parsed_svcs, rendered_label)
                img_web_env = _parse_yaml_service_env(rendered_yaml, "megaui-next")
                self.assertEqual(img_web_env["FEISHU_APP_ID"], "cli_x")
                self.assertEqual(img_web_env["FEISHU_APP_SECRET"], dollar_secret)
                self.assertEqual(img_web_env["SMS_AUTH_TOKEN"], "sms-tok")
                self.assertEqual(img_web_env["AUTH_PROVIDER"], "feishu")
                self.assertEqual(img_web_env["AUTH_MODE"], "enterprise")
                self.assertTrue(img_web_env.get("ENTERPRISE_OTP_HMAC_KEY"))
                for svc_name in parsed_svcs:
                    if svc_name != "megaui-next":
                        other_env = _parse_yaml_service_env(rendered_yaml, svc_name)
                        for sec_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY", "SMS_AUTH_TOKEN"):
                            self.assertNotIn(sec_key, other_env, f"{rendered_label}:{svc_name}")

            model = compose_gen.build_model(state)
            web = model["services"]["megaui-next"]["environment"]
            self.assertEqual(web["FEISHU_APP_ID"], "cli_x")
            self.assertEqual(web["FEISHU_APP_SECRET"], dollar_secret)
            self.assertEqual(web["AUTH_PROVIDER"], "feishu")
            self.assertEqual(web["AUTH_MODE"], "enterprise")
            self.assertTrue(web["ENTERPRISE_OTP_HMAC_KEY"])
            key_file = compose_gen.dl28_otp_key_path(root / "secrets" / "mega2")
            self.assertTrue(key_file.is_file())
            self.assertEqual(web["ENTERPRISE_OTP_HMAC_KEY"], key_file.read_text(encoding="utf-8").strip())
            for service, body in model["services"].items():
                if service != "megaui-next":
                    env_map = body.get("environment", {})
                    self.assertNotIn("FEISHU_APP_ID", env_map)
                    self.assertNotIn("FEISHU_APP_SECRET", env_map)
                    self.assertNotIn("ENTERPRISE_OTP_HMAC_KEY", env_map)

            # Real secrets_mgr publication: megaui-next.env receives the 4 secrets (0600) while
            # deploy-local.compose.yml strips them from every service's inline environment.
            auth_dir = root / "secrets" / "mega2"
            env = sm.ensure_project_secrets(auth_dir, mode="megaui")
            published_path = sm.write_model(auth_dir, model, env, state["values"])
            published_doc = json.loads(published_path.read_text(encoding="utf-8"))
            web_env_file = auth_dir / "megaui-next.env"
            self.assertEqual(stat.S_IMODE(web_env_file.stat().st_mode), 0o600)
            published_web_env = sm.read_env(web_env_file)
            self.assertEqual(published_web_env["FEISHU_APP_ID"], "cli_x")
            self.assertEqual(published_web_env["FEISHU_APP_SECRET"], dollar_secret)
            self.assertEqual(published_web_env["ENTERPRISE_OTP_HMAC_KEY"], web["ENTERPRISE_OTP_HMAC_KEY"])
            self.assertEqual(published_web_env["SMS_AUTH_TOKEN"], "sms-tok")

            # Wizard-style write_model (values omits secret options) also transfers them from model into megaui-next.env.
            wiz_auth_dir = root / "wiz" / "secrets" / "mega2"
            wiz_env = sm.service_env(
                "megaui",
                {
                    sm.PG: "pg-pass",
                    sm.ACCESS: "acc-key",
                    sm.S3: "sec-key",
                    sm.ADMIN: "adm-tok",
                    sm.AUTH: "auth-sec",
                    sm.MAIL: "mail-tok",
                    sm.COLLAB: "collab-tok",
                },
            )
            wiz_published = sm.write_model(wiz_auth_dir, model, wiz_env, {"deployment.mode": "megaui"})
            wiz_web_env = sm.read_env(wiz_auth_dir / "megaui-next.env")
            self.assertEqual(wiz_web_env["FEISHU_APP_ID"], "cli_x")
            self.assertEqual(wiz_web_env["FEISHU_APP_SECRET"], dollar_secret)
            self.assertEqual(wiz_web_env["ENTERPRISE_OTP_HMAC_KEY"], web["ENTERPRISE_OTP_HMAC_KEY"])
            self.assertEqual(wiz_web_env["SMS_AUTH_TOKEN"], "sms-tok")
            self.assertEqual(stat.S_IMODE((wiz_auth_dir / "megaui-next.env").stat().st_mode), 0o600)
            self.assertTrue(wiz_published.is_file())

            sec_web = published_doc["services"]["megaui-next"]
            self.assertEqual(sec_web["env_file"], [{"path": str(web_env_file), "format": "raw"}])
            self.assertEqual(sec_web["environment"]["AUTH_PROVIDER"], "feishu")
            self.assertEqual(sec_web["environment"]["AUTH_MODE"], "enterprise")
            for sec_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY", "SMS_AUTH_TOKEN"):
                self.assertNotIn(sec_key, sec_web["environment"])
            for other_svc, other_body in published_doc["services"].items():
                if other_svc != "megaui-next":
                    for sec_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY", "SMS_AUTH_TOKEN"):
                        self.assertNotIn(sec_key, other_body.get("environment", {}))
                    other_env_path = auth_dir / f"{other_svc}.env"
                    if other_env_path.exists():
                        other_env = sm.read_env(other_env_path)
                        for sec_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY", "SMS_AUTH_TOKEN"):
                            self.assertNotIn(sec_key, other_env)

            storage = _megaui_state(**{"deployment.mode": "storage-only"})
            self.assertNotIn("megaui-next", compose_gen.build_model(storage)["services"])

    def test_dl28_feishu_disable_clears_web_secrets_and_preserves_otp_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            auth = root / "secrets" / "mega2"
            on = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "sek",
                },
                environ={},
            )
            rc_on, info_on = compose_gen.prepare_dlwb_override(on, root / "on.yml", probe_ports=False)
            self.assertEqual(rc_on, 0, info_on)
            on_model = compose_gen.build_model(on)
            compose_gen.apply_images(on_model, on)
            sm.write_model(auth, on_model, sm.ensure_project_secrets(auth, mode="megaui"), on["values"])
            otp_key_file = compose_gen.dl28_otp_key_path(auth)
            first_published_key = sm.read_env(auth / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"]
            self.assertEqual(first_published_key, otp_key_file.read_text(encoding="utf-8").strip())
            self.assertEqual(sm.read_env(auth / "megaui-next.env")["FEISHU_APP_ID"], "cli_x")
            self.assertEqual(sm.read_env(auth / "megaui-next.env")["FEISHU_APP_SECRET"], "sek")

            off = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.feishu.enabled": False,
                },
                environ={},
            )
            off_model = compose_gen.build_model(off)
            compose_gen.apply_images(off_model, off)
            p = sm.write_model(
                auth,
                off_model,
                sm.service_env("megaui", sm.saved_values(auth)),
                off["values"],
            )
            after_web_env = sm.read_env(auth / "megaui-next.env")
            for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(k, after_web_env)
            self.assertTrue(otp_key_file.is_file())
            self.assertEqual(otp_key_file.read_text(encoding="utf-8").strip(), first_published_key)

            resolved = root / "resolved.json"
            app.resolve_saved_compose_json(str(p), str(resolved))
            raw_buf = io.BytesIO()
            buf = io.TextIOWrapper(raw_buf, encoding="utf-8")
            with contextlib.redirect_stdout(buf):
                app.load_choices(str(resolved), "megaui")
            buf.flush()
            tokens = raw_buf.getvalue().decode("utf-8").rstrip("\0").split("\0")
            choices = dict(zip(tokens[::2], tokens[1::2]))
            self.assertEqual(choices["FEISHU_ENABLED"], "0")

            re_on = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "sek",
                },
                environ={},
            )
            rc_re, info_re = compose_gen.prepare_dlwb_override(re_on, root / "re_on.yml", probe_ports=False)
            self.assertEqual(rc_re, 0, info_re)
            re_on_model = compose_gen.build_model(re_on)
            compose_gen.apply_images(re_on_model, re_on)
            sm.write_model(
                auth,
                re_on_model,
                sm.service_env("megaui", sm.saved_values(auth)),
                re_on["values"],
            )
            re_web_env = sm.read_env(auth / "megaui-next.env")
            self.assertEqual(re_web_env["ENTERPRISE_OTP_HMAC_KEY"], first_published_key)
            self.assertEqual(otp_key_file.read_text(encoding="utf-8").strip(), first_published_key)
            self.assertEqual(re_web_env["FEISHU_APP_ID"], "cli_x")
            self.assertEqual(re_web_env["FEISHU_APP_SECRET"], "sek")

    def test_dl28_secrets_are_redacted_in_print_config_and_diagnostics(self):
        state = schema.load_state(
            cli_values={
                "megaui.feishu.enabled": True,
                "megaui.feishu.app_id": "cli_sentinel_id",
                "megaui.feishu.app_secret": "s3cret-sentinel-value",
            },
            environ={},
        )
        document = schema.state_document(state)
        self.assertEqual(document["values"]["megaui.feishu.app_secret"], "<redacted>")
        self.assertEqual(document["values"]["megaui.feishu.app_id"], "<redacted>")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            env = compose_gen.dl28_megaui_env(state, key_path=root / "key")
            public = compose_gen.dl28_public_env(env)
            self.assertEqual(public["FEISHU_APP_SECRET"], "<redacted>")
            self.assertEqual(public["FEISHU_APP_ID"], "<redacted>")
            self.assertEqual(public["ENTERPRISE_OTP_HMAC_KEY"], "<redacted>")
            self.assertNotIn("s3cret-sentinel-value", json.dumps(public))
            self.assertNotIn("cli_sentinel_id", json.dumps(public))
            self.assertNotIn(env["ENTERPRISE_OTP_HMAC_KEY"], json.dumps(public))

            # Runtime log redaction: unquoted, single/double-quoted, JSON, MEGA2_* alias without unprefixed var,
            # generated OTP key file (not in env!), and live streaming before command exit.
            auth_root = root / "secrets" / "mega2"
            (auth_root / "private").mkdir(parents=True, mode=0o700)
            gen_otp = "B" * 43
            (auth_root / "private" / "ENTERPRISE_OTP_HMAC_KEY").write_text(gen_otp + "\n", encoding="utf-8")
            os.chmod(auth_root / "private" / "ENTERPRISE_OTP_HMAC_KEY", 0o600)

            log_file = root / "install.log"
            mid_file = root / "mid.log"
            shell_env = {
                key: value
                for key, value in os.environ.items()
                if key not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY", "NO_COLOR",
                )
            }
            shell_env.update({
                "TMPDIR": str(root),
                "HOME": str(root),
                "MEGA2_FEISHU_APP_SECRET": "alias-secret-val",
            })
            log_check = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TUI_LOG="$2"; : >"$TUI_LOG"; AUTHORITY_ROOT="$3"; GEN_OTP="$4"; MID_FILE="$5"; '
                    'stream_probe() { '
                    '  printf "FEISHU_APP_ID=cli_sentinel_id\\n"; '
                    '  printf "FEISHU_APP_SECRET: \\"quoted-s3cret\\"\\n"; '
                    '  printf "FEISHU_APP_SECRET=\\x27single-s3cret\\x27\\n"; '
                    '  printf "{\\"FEISHU_APP_SECRET\\":\\"json-s3cret\\",\\"OK\\":\\"yes\\"}\\n"; '
                    '  printf "raw-alias alias-secret-val raw-otp %s\\n" "$GEN_OTP"; '
                    '  sleep 0.2; '
                    '  cp "$TUI_LOG" "$MID_FILE"; '
                    '  printf "DONE=1\\n"; '
                    '}; '
                    'tui_run stream_probe; '
                    'stderr_probe() { echo std-out-ok; printf "FEISHU_APP_SECRET: \\"stderr-s3cret\\"\\n" >&2; }; '
                    'dl28_run_stderr_to_log stderr_probe',
                    "bash",
                    str(DEPLOY),
                    str(log_file),
                    str(auth_root),
                    gen_otp,
                    str(mid_file),
                ],
                env=shell_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(log_check.returncode, 0, log_check.stderr)
            self.assertEqual(log_check.stdout.strip(), "std-out-ok")
            # Streaming verification: mid_file captured mid-flight MUST already have redacted lines.
            mid_text = mid_file.read_text(encoding="utf-8")
            self.assertIn("FEISHU_APP_ID=<redacted>", mid_text)
            self.assertIn("FEISHU_APP_SECRET: <redacted>", mid_text)
            log_text = log_file.read_text(encoding="utf-8")
            for leaked in ("cli_sentinel_id", "quoted-s3cret", "single-s3cret", "json-s3cret", "alias-secret-val", gen_otp, "stderr-s3cret"):
                self.assertNotIn(leaked, log_text)
            self.assertIn('"OK":"yes"', log_text)
            self.assertIn("DONE=1", log_text)

            # Overlapping synthetic credentials: short ID prefix of longer secret must not leave "-private-suffix".
            overlap_log = root / "overlap.log"
            overlap_env = dict(shell_env)
            overlap_env.update({
                "FEISHU_APP_ID": "demo",
                "FEISHU_APP_SECRET": "demo-private-suffix",
                "DL_SMTP_PASS": "abcd",
                "DL_AI_KEY": "cdef",
            })
            overlap_check = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TUI_LOG="$2"; : >"$TUI_LOG"; '
                    'dl28_redact_line "diagnostic demo-private-suffix"; '
                    'overlap_stream() { '
                    '  printf "diagnostic demo-private-suffix\\n"; '
                    '  printf "FEISHU_APP_ID=demo FEISHU_APP_SECRET=demo-private-suffix\\n"; '
                    '  printf "partial abcdef ok\\n"; '
                    '}; '
                    'tui_run overlap_stream',
                    "bash",
                    str(DEPLOY),
                    str(overlap_log),
                ],
                env=overlap_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(overlap_check.returncode, 0, overlap_check.stderr)
            self.assertEqual(overlap_check.stdout.strip(), "diagnostic <redacted>")
            overlap_text = overlap_log.read_text(encoding="utf-8")
            self.assertNotIn("-private-suffix", overlap_text)
            self.assertNotIn("demo", overlap_text)
            self.assertNotIn("abcdef", overlap_text)
            self.assertIn("diagnostic <redacted>", overlap_text)
            self.assertIn("FEISHU_APP_ID=<redacted> FEISHU_APP_SECRET=<redacted>", overlap_text)
            self.assertIn("partial <redacted> ok", overlap_text)

            # Canonical OTP file without trailing LF at mode 0600 and no OTP env vars must still be cached and redacted.
            no_lf_root = root / "no_lf_otp"
            no_lf_auth = no_lf_root / "secrets" / "mega2"
            (no_lf_auth / "private").mkdir(parents=True, mode=0o700)
            gen_otp_nolf = "A" * 43
            nolf_key_file = no_lf_auth / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            nolf_key_file.write_text(gen_otp_nolf, encoding="utf-8")
            os.chmod(nolf_key_file, 0o600)
            nolf_log = no_lf_root / "install.log"
            nolf_mid = no_lf_root / "mid.log"
            nolf_env = {
                key: value
                for key, value in os.environ.items()
                if key not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "DL_FEISHU_OTP_KEY", "NO_COLOR",
                )
            }
            nolf_env.update({"TMPDIR": str(no_lf_root), "HOME": str(no_lf_root)})
            nolf_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TUI_LOG="$2"; : >"$TUI_LOG"; AUTHORITY_ROOT="$3"; GEN_OTP="$4"; MID_FILE="$5"; '
                    'probe_nolf() { '
                    '  printf "raw-otp %s\\n" "$GEN_OTP"; '
                    '  sleep 0.2; '
                    '  cp "$TUI_LOG" "$MID_FILE"; '
                    '  printf "DONE_NOLF=1\\n"; '
                    '}; '
                    'tui_run probe_nolf',
                    "bash",
                    str(DEPLOY),
                    str(nolf_log),
                    str(no_lf_auth),
                    gen_otp_nolf,
                    str(nolf_mid),
                ],
                env=nolf_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(nolf_proc.returncode, 0, nolf_proc.stderr)
            self.assertNotIn(gen_otp_nolf, nolf_mid.read_text(encoding="utf-8"))
            self.assertIn("raw-otp <redacted>", nolf_mid.read_text(encoding="utf-8"))
            nolf_final = nolf_log.read_text(encoding="utf-8")
            self.assertNotIn(gen_otp_nolf, nolf_final)
            self.assertIn("raw-otp <redacted>", nolf_final)
            self.assertIn("DONE_NOLF=1", nolf_final)

            # Compose-escaped ($$) bare variants of shell-held secrets containing '$' must also be redacted.
            esc_log = root / "escaped.log"
            esc_env = dict(shell_env)
            esc_env["FEISHU_APP_SECRET"] = "APPSEC_Y$z"
            esc_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TUI_LOG="$2"; : >"$TUI_LOG"; '
                    'esc_probe() { '
                    '  printf \x27escaped APPSEC_Y$$z end\\n\x27; '
                    '  printf \x27raw APPSEC_Y$z end\\n\x27; '
                    '  printf \x27FEISHU_APP_SECRET: "APPSEC_Y$$z"\\n\x27; '
                    '}; '
                    'tui_run esc_probe',
                    "bash",
                    str(DEPLOY),
                    str(esc_log),
                ],
                env=esc_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(esc_proc.returncode, 0, esc_proc.stderr)
            esc_text = esc_log.read_text(encoding="utf-8")
            self.assertNotIn("APPSEC_Y", esc_text)
            self.assertIn("escaped <redacted> end", esc_text)
            self.assertIn("raw <redacted> end", esc_text)
            self.assertIn("FEISHU_APP_SECRET: <redacted>", esc_text)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            secret_file = root / "app-secret"
            secret_file.write_text("s3cret-sentinel-value\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)
            id_file = root / "app-id"
            id_file.write_text("cli_sentinel_id\n", encoding="utf-8")
            os.chmod(id_file, 0o600)
            stdout = _Stream()
            stderr = _Stream()
            rc = app.cli_main(
                [
                    "--set", "megaui.feishu.enabled=true",
                    "--secret-file", "megaui.feishu.app_id=" + str(id_file),
                    "--secret-file", "megaui.feishu.app_secret=" + str(secret_file),
                    "--print-config",
                ],
                environ={"HOME": str(root)},
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(rc, 0, stderr.text)
            self.assertNotIn("s3cret-sentinel-value", stdout.text + stderr.text)
            self.assertNotIn("cli_sentinel_id", stdout.text + stderr.text)
            self.assertEqual(json.loads(stdout.text)["values"]["megaui.feishu.app_secret"], "<redacted>")

    def test_dl28_wizard_real_configure_project_and_rerun_wipe_preserve_feishu_creds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            root.mkdir(mode=0o700)
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "p1"
            compose_file = root / "compose.yml"
            compose_file.write_text(
                "name: p1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n"
                "  megaui-next:\n    network_mode: host\n    image: genedna/megaui:latest\n"
                "  megaui-collab:\n    network_mode: host\n    image: genedna/megaui-collab:latest\n"
                "  website-db-init:\n    network_mode: host\n    image: genedna/megaui-db-init:latest\n",
                encoding="utf-8",
            )
            base_services = {
                "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
                "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
                "megaui-next": {"network_mode": "host", "image": "genedna/megaui:latest", "environment": {}},
                "megaui-collab": {"network_mode": "host", "image": "genedna/megaui-collab:latest", "environment": {}},
                "website-db-init": {"network_mode": "host", "image": "genedna/megaui-db-init:latest", "environment": {}},
            }
            (root / "base_config.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")
            base_env = {
                key: value
                for key, value in os.environ.items()
                if key not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET", "NO_COLOR",
                )
            }
            base_env.update({
                "TMPDIR": str(root),
                "HOME": str(root),
                "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(deploy_dir),
            })

            # Run 1: drive REAL prepare_deployment + dlwb_prepare_override --from-apply-stack with FEISHU_ENABLED=true & credentials (including $).
            secret_with_dollar = "APPSECRET_Y$z"
            env_run1 = dict(base_env)
            env_run1.update({
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_demo",
                "FEISHU_APP_SECRET": secret_with_dollar,
            })
            run1_script = (
                'source "$1"; TEST_ROOT="$2"; '
                'TMP_DIR="$TEST_ROOT/tmp1"; mkdir -p "$TMP_DIR"; '
                'HOST_OS=linux MODE=megaui PLATFORM=linux STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'DL_PROJECT=p1 COMPOSE_DIR="$TEST_ROOT"; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    cat "$TEST_ROOT/base_config.json"; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'SITE_NAME=Docs EMAIL_PROVIDER=smtp SMTP_PORT=2525; '
                'dlwb_prepare_override --from-apply-stack --no-probe'
            )
            proc1 = subprocess.run(
                ["bash", "-c", run1_script, "bash", str(DEPLOY), str(root)],
                env=env_run1,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            rendered1 = (root / "tmp1" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertNotIn("ports: !override", rendered1)
            self.assertIn('MEGA_SITE_NAME: "Docs"', rendered1)
            self.assertIn('EMAIL_PROVIDER: "smtp"', rendered1)
            self.assertIn('SMTP_PORT: "2525"', rendered1)
            self.assertIn('AUTH_MODE: "enterprise"', rendered1)
            self.assertIn('AUTH_PROVIDER: "feishu"', rendered1)
            self.assertIn('FEISHU_APP_ID: "cli_demo"', rendered1)
            self.assertIn('FEISHU_APP_SECRET: "APPSECRET_Y$$z"', rendered1)
            key_file = auth_dir / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            self.assertTrue(key_file.is_file())
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
            otp_key_run1 = key_file.read_text(encoding="utf-8").strip()
            self.assertIn(otp_key_run1, rendered1)

            # Publish REAL write_model artifacts (megaui-next.env + stripped deploy-local.compose.yml)
            # from Run 1's rendered override, then rerun REAL prepare_deployment + wipe WITHOUT
            # FEISHU_ENABLED / FEISHU_APP_ID / FEISHU_APP_SECRET in env.
            final_services = json.loads(json.dumps(base_services))
            final_services["megaui-next"]["environment"] = _parse_yaml_service_env(rendered1, "megaui-next")
            final_model_run1 = {"name": "p1", "services": final_services}
            env1 = sm.ensure_project_secrets(auth_dir, mode="megaui")
            published_compose = sm.write_model(auth_dir, final_model_run1, env1, {"deployment.mode": "megaui"})
            self.assertEqual(stat.S_IMODE((auth_dir / "megaui-next.env").stat().st_mode), 0o600)
            web_env1 = sm.read_env(auth_dir / "megaui-next.env")
            self.assertEqual(web_env1["FEISHU_APP_ID"], "cli_demo")
            self.assertEqual(web_env1["FEISHU_APP_SECRET"], secret_with_dollar)
            self.assertEqual(web_env1["ENTERPRISE_OTP_HMAC_KEY"], otp_key_run1)

            published_doc = json.loads(published_compose.read_text(encoding="utf-8"))
            pub_web_env = published_doc["services"]["megaui-next"]["environment"]
            self.assertEqual(pub_web_env["AUTH_MODE"], "enterprise")
            self.assertEqual(pub_web_env["AUTH_PROVIDER"], "feishu")
            for sec_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(sec_key, pub_web_env)

            # saved_config.json uses ONLY the real write_model compose output (inline secrets stripped, $$ escaped in env).
            (root / "saved_config.json").write_text(json.dumps(published_doc), encoding="utf-8")

            run2_script = (
                'source "$1"; TEST_ROOT="$2"; '
                'TMP_DIR="$TEST_ROOT/tmp2"; mkdir -p "$TMP_DIR"; '
                'HOST_OS=linux MODE=megaui PLATFORM=linux STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'DL_PROJECT=p1 COMPOSE_DIR="$TEST_ROOT"; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    if [[ -n "${EXTRA_COMPOSE_FILE:-}" ]]; then cat "$TEST_ROOT/saved_config.json"; '
                '    else cat "$TEST_ROOT/base_config.json"; fi; '
                '    return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'VOLUME_ACTION=wipe; '
                '[[ "$FEISHU_ENABLED" == 1 ]] || exit 31; '
                '[[ "${DL28_SAVED_FEISHU_APP_ID:-}" == "cli_demo" ]] || exit 32; '
                '[[ "${DL28_SAVED_FEISHU_APP_SECRET:-}" == "APPSECRET_Y\\$z" ]] || exit 33; '
                'dlwb_prepare_override --from-apply-stack --no-probe'
            )
            proc2 = subprocess.run(
                ["bash", "-c", run2_script, "bash", str(DEPLOY), str(root)],
                env=base_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            rendered2 = (root / "tmp2" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('AUTH_PROVIDER: "feishu"', rendered2)
            self.assertIn('FEISHU_APP_ID: "cli_demo"', rendered2)
            self.assertIn('FEISHU_APP_SECRET: "APPSECRET_Y$$z"', rendered2)
            self.assertIn(otp_key_run1, rendered2)
            self.assertEqual(key_file.read_text(encoding="utf-8").strip(), otp_key_run1)

            # Republish via real write_model after wipe and verify megaui-next.env preserves uncorrupted $.
            final_services2 = json.loads(json.dumps(base_services))
            final_services2["megaui-next"]["environment"] = _parse_yaml_service_env(rendered2, "megaui-next")
            env2 = sm.service_env("megaui", sm.saved_values(auth_dir))
            sm.write_model(auth_dir, {"name": "p1", "services": final_services2}, env2, {"deployment.mode": "megaui"})
            web_env2 = sm.read_env(auth_dir / "megaui-next.env")
            self.assertEqual(web_env2["FEISHU_APP_ID"], "cli_demo")
            self.assertEqual(web_env2["FEISHU_APP_SECRET"], secret_with_dollar)
            self.assertEqual(web_env2["ENTERPRISE_OTP_HMAC_KEY"], otp_key_run1)

    def test_dl28_bundled_cli_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en"})
            missing = subprocess.run(
                ["bash", str(DEPLOY), "--set", "megaui.feishu.enabled=true", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(missing.returncode, 2)
            self.assertEqual(json.loads(missing.stderr)["error"]["code"], "FEISHU_CREDENTIALS_REQUIRED")
            secret_file = root / "app-secret"
            secret_file.write_text("s3cret-value\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)
            id_file = root / "app-id"
            id_file.write_text("cli_x\n", encoding="utf-8")
            os.chmod(id_file, 0o600)
            ok = subprocess.run(
                [
                    "bash", str(DEPLOY),
                    "--set", "megaui.feishu.enabled=true",
                    "--secret-file", "megaui.feishu.app_id=" + str(id_file),
                    "--secret-file", "megaui.feishu.app_secret=" + str(secret_file),
                    "--print-config",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertNotIn("s3cret-value", ok.stdout + ok.stderr)
            self.assertEqual(json.loads(ok.stdout)["values"]["megaui.feishu.app_secret"], "<redacted>")
            self.assertEqual(sorted(p.name for p in root.iterdir() if p.name.startswith("deploy-local")), [])

    def test_dl28_wizard_env_vs_tui_edit_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "work"
            root.mkdir(mode=0o700)
            compose_file = root / "compose.yml"
            compose_file.write_text(
                "name: p1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n"
                "  megaui-next:\n    network_mode: host\n    image: genedna/megaui:latest\n"
                "  megaui-collab:\n    network_mode: host\n    image: genedna/megaui-collab:latest\n"
                "  website-db-init:\n    network_mode: host\n    image: genedna/megaui-db-init:latest\n",
                encoding="utf-8",
            )
            base_services = {
                svc: ({"image": "x:1", "environment": {}} if svc in ("postgres", "redis", "rustfs") else {"network_mode": "host", "image": "x:1", "environment": {}})
                for svc in ("postgres", "redis", "rustfs", "rustfs-init", "mega2", "megaui-next", "megaui-collab", "website-db-init")
            }
            (root / "base_config.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")
            base_services_orig = {
                "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
                "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
                "megaui-next": {"network_mode": "host", "image": "genedna/megaui:latest", "environment": {}},
                "megaui-collab": {"network_mode": "host", "image": "genedna/megaui-collab:latest", "environment": {}},
                "website-db-init": {"network_mode": "host", "image": "genedna/megaui-db-init:latest", "environment": {}},
            }
            base_env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "MEGA2_SITE_NAME", "MEGA2_EMAIL_PROVIDER", "NO_COLOR",
                )
            }
            base_env.update({
                "TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(root / "deploy"),
                "MEGA2_SITE_NAME": "Docs", "MEGA2_EMAIL_PROVIDER": "smtp",
            })

            # Direction 1: unedited seeded defaults (Mega / test) must NOT override MEGA2_SITE_NAME / MEGA2_EMAIL_PROVIDER.
            script1 = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp1"; mkdir -p "$TMP_DIR"; '
                'HOST_OS=linux MODE=megaui PLATFORM=linux STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'DL_PROJECT=p1 COMPOSE_DIR="$TEST_ROOT"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base_config.json"; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'dlwb_prepare_override --from-apply-stack --no-probe'
            )
            p1 = subprocess.run(["bash", "-c", script1, "bash", str(DEPLOY), str(root)], env=base_env, capture_output=True, text=True, timeout=120)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            r1 = (root / "tmp1" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_SITE_NAME: "Docs"', r1)
            self.assertIn('EMAIL_PROVIDER: "smtp"', r1)

            # Direction 2: explicit TUI edit (even back to default spelling) MUST override MEGA2_SITE_NAME / MEGA2_EMAIL_PROVIDER.
            script2 = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp2"; mkdir -p "$TMP_DIR"; '
                'HOST_OS=linux MODE=megaui PLATFORM=linux STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'DL_PROJECT=p1 COMPOSE_DIR="$TEST_ROOT"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base_config.json"; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'DL28_WIZARD_SITE_NAME_EDITED=1; SITE_NAME=Mega; '
                'DL28_WIZARD_EMAIL_EDITED=1; EMAIL_PROVIDER=test; '
                'dlwb_prepare_override --from-apply-stack --no-probe'
            )
            p2 = subprocess.run(["bash", "-c", script2, "bash", str(DEPLOY), str(root)], env=base_env, capture_output=True, text=True, timeout=120)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            r2 = (root / "tmp2" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_SITE_NAME: "Mega"', r2)
            self.assertIn('EMAIL_PROVIDER: "test"', r2)

            # Direction 3: real apply_stack entry point must preserve wizard edit flags & defaults over MEGA2_* env.
            apply_state = root / "apply_state"
            (apply_state / "secrets" / "p1").mkdir(parents=True, mode=0o700)
            apply_env = dict(base_env)
            apply_env["MEGA2_DEPLOY_DIR"] = str(apply_state)
            script3 = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp3"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 '
                'STATE_DIR="$TEST_ROOT/apply_state" DEPLOY_DIR="$TEST_ROOT/apply_state" '
                'GATEWAY_DIR="$TEST_ROOT/apply_state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/apply_state/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                'OVERRIDE_FILE="$TEST_ROOT/apply_state/secrets/p1/deploy-local.compose.yml" '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                'DEPLOY_PULL_POLICY=always FEISHU_ENABLED=0; '
                'unset DL_SITE_NAME DL_EMAIL_PROVIDER DL_EMAIL_FROM; '
                'DL28_WIZARD_SITE_NAME_EDITED=1; SITE_NAME=Mega; '
                'DL28_WIZARD_EMAIL_EDITED=1; EMAIL_PROVIDER=test; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    cat "$TEST_ROOT/base_config.json"; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { cp "$TMP_DIR/dlwb-override.yml" "$TEST_ROOT/first_override.yml"; return 9; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            p3 = subprocess.run(["bash", "-c", script3, "bash", str(DEPLOY), str(root)], env=apply_env, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(p3.returncode, 0)
            r3 = (root / "first_override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_SITE_NAME: "Mega"', r3)
            self.assertIn('EMAIL_PROVIDER: "test"', r3)
            self.assertNotIn('MEGA_SITE_NAME: "Docs"', r3)
            self.assertNotIn('EMAIL_PROVIDER: "smtp"', r3)

            # Direction 4 (R59 P2-1): rerun with saved SMTP_HOST, AI_MODEL, OAuth fields must NOT promote
            # untouched saved fields via DL_* over fresh MEGA2_* env, while explicit TUI edits still win.
            rerun_root = root / "rerun_saved"
            rerun_state = rerun_root / "deploy"
            rerun_auth = rerun_state / "secrets" / "p1"
            rerun_auth.mkdir(parents=True, mode=0o700)
            (rerun_root / "compose.yml").write_text(compose_file.read_text(encoding="utf-8"), encoding="utf-8")
            saved_services = copy.deepcopy(base_services)
            saved_services["megaui-next"]["environment"] = {
                "MEGA_SITE_NAME": "SavedSite",
                "EMAIL_PROVIDER": "smtp",
                "EMAIL_DEFAULT_FROM": "saved@example.com",
                "SMTP_HOST": "saved-smtp.example",
                "SMTP_PORT": "2525",
                "GOOGLE_CLIENT_ID": "saved-gid",
                "AI_BASE_URL": "https://saved-ai.example/v1",
                "AI_MODEL": "saved-model",
            }
            (rerun_auth / "deploy-local.compose.yml").write_text(
                json.dumps({"name": "p1", "services": saved_services}, indent=2) + "\n",
                encoding="utf-8",
            )
            os.chmod(rerun_auth / "deploy-local.compose.yml", 0o600)
            (rerun_root / "base_config.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")

            env_no_new = {
                k: v for k, v in base_env.items()
                if k not in (
                    "MEGA2_SITE_NAME", "MEGA2_EMAIL_PROVIDER", "MEGA2_SMTP_HOST", "MEGA2_SMTP_PORT",
                    "MEGA2_AI_BASE_URL", "MEGA2_AI_MODEL", "MEGA2_GOOGLE_CLIENT_ID",
                )
            }
            env_no_new["MEGA2_DEPLOY_DIR"] = str(rerun_state)
            script4a = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp4a"; mkdir -p "$TMP_DIR"; '
                'HOST_OS=linux MODE=megaui PLATFORM=linux STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'GATEWAY_DIR="$TEST_ROOT/deploy/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/deploy/secrets/p1" '
                'OVERRIDE_FILE="$TEST_ROOT/deploy/secrets/p1/deploy-local.compose.yml" '
                'DL_PROJECT=p1 PROJECT=p1 COMPOSE_DIR="$TEST_ROOT"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base_config.json"; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'dlwb_prepare_override --from-apply-stack --no-probe'
            )
            p4a = subprocess.run(["bash", "-c", script4a, "bash", str(DEPLOY), str(rerun_root)], env=env_no_new, capture_output=True, text=True, timeout=120)
            self.assertEqual(p4a.returncode, 0, p4a.stdout + p4a.stderr)
            r4a = (rerun_root / "tmp4a" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('SMTP_HOST: "saved-smtp.example"', r4a)
            self.assertIn('AI_MODEL: "saved-model"', r4a)
            self.assertIn('GOOGLE_CLIENT_ID: "saved-gid"', r4a)

            env_with_new = dict(env_no_new)
            env_with_new.update({
                "MEGA2_SMTP_HOST": "env-smtp.example",
                "MEGA2_AI_MODEL": "env-model",
                "MEGA2_GOOGLE_CLIENT_ID": "env-gid",
            })
            script4b = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp4b"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 DL_PROJECT=p1 '
                'STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'GATEWAY_DIR="$TEST_ROOT/deploy/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/deploy/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                'OVERRIDE_FILE="$TEST_ROOT/deploy/secrets/p1/deploy-local.compose.yml"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base_config.json"; }; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { cp "$TMP_DIR/dlwb-override.yml" "$TEST_ROOT/env_override.yml"; return 9; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                'DEPLOY_PULL_POLICY=always FEISHU_ENABLED=0; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            p4b = subprocess.run(["bash", "-c", script4b, "bash", str(DEPLOY), str(rerun_root)], env=env_with_new, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(p4b.returncode, 0)
            self.assertTrue((rerun_root / "env_override.yml").is_file(), p4b.stdout + p4b.stderr)
            r4b = (rerun_root / "env_override.yml").read_text(encoding="utf-8")
            self.assertIn('SMTP_HOST: "env-smtp.example"', r4b)
            self.assertIn('AI_MODEL: "env-model"', r4b)
            self.assertIn('GOOGLE_CLIENT_ID: "env-gid"', r4b)
            self.assertNotIn('SMTP_HOST: "saved-smtp.example"', r4b)
            self.assertNotIn('AI_MODEL: "saved-model"', r4b)

            # Subsequent explicit TUI edits (even under MEGA2_* env) MUST win at tui precedence.
            script4c = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp4c"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 DL_PROJECT=p1 '
                'STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'GATEWAY_DIR="$TEST_ROOT/deploy/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/deploy/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                'OVERRIDE_FILE="$TEST_ROOT/deploy/secrets/p1/deploy-local.compose.yml"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base_config.json"; }; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { cp "$TMP_DIR/dlwb-override.yml" "$TEST_ROOT/tui_override.yml"; return 9; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                'DEPLOY_PULL_POLICY=always FEISHU_ENABLED=0; '
                'DL28_WIZARD_EMAIL_EDITED=1; SMTP_HOST="tui-smtp.example"; '
                'DL28_WIZARD_AI_EDITED=1; AI_MODEL="tui-model"; '
                'DL28_WIZARD_GOOGLE_EDITED=1; GOOGLE_ID="tui-gid"; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            p4c = subprocess.run(["bash", "-c", script4c, "bash", str(DEPLOY), str(rerun_root)], env=env_with_new, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(p4c.returncode, 0)
            self.assertTrue((rerun_root / "tui_override.yml").is_file(), p4c.stdout + p4c.stderr)
            r4c = (rerun_root / "tui_override.yml").read_text(encoding="utf-8")
            self.assertIn('SMTP_HOST: "tui-smtp.example"', r4c)
            self.assertIn('AI_MODEL: "tui-model"', r4c)
            self.assertIn('GOOGLE_CLIENT_ID: "tui-gid"', r4c)
            self.assertNotIn('SMTP_HOST: "env-smtp.example"', r4c)
            self.assertNotIn('AI_MODEL: "env-model"', r4c)

            # Direction 4d (P1-1): clearing Google OAuth (No branch), ADMIN_EMAILS, GitHub, AI, or Email
            # in the wizard must override MEGA2_* env and clear dependent credentials instead of dropping "".
            env_clear_test = dict(env_with_new)
            env_clear_test.update({
                "MEGA2_GOOGLE_CLIENT_SECRET": "demo-secret",
                "MEGA2_ADMIN_EMAILS": "env-admin@example.com",
                "MEGA2_GITHUB_CLIENT_ID": "env-ghid",
                "MEGA2_GITHUB_CLIENT_SECRET": "env-ghsecret",
                "MEGA2_AI_BASE_URL": "https://env-ai.example/v1",
                "MEGA2_AI_API_KEY": "env-aikey",
                "MEGA2_SMTP_PASS": "env-smtppass",
                "MEGA2_SMTP_PORT": "2525",
                "MEGA2_RESEND_API_KEY": "env-resend",
            })
            script4d = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp4d"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 DL_PROJECT=p1 '
                'STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" '
                'GATEWAY_DIR="$TEST_ROOT/deploy/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/deploy/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                'OVERRIDE_FILE="$TEST_ROOT/deploy/secrets/p1/deploy-local.compose.yml"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base_config.json"; }; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { cp "$TMP_DIR/dlwb-override.yml" "$TEST_ROOT/tui_clear_override.yml"; return 9; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                'DEPLOY_PULL_POLICY=always FEISHU_ENABLED=0; '
                'DL28_WIZARD_GOOGLE_EDITED=1; GOOGLE_ID=""; GOOGLE_SECRET=""; '
                'DL28_WIZARD_GITHUB_EDITED=1; GITHUB_ID=""; GITHUB_SECRET=""; '
                'DL28_WIZARD_ADMIN_EMAILS_EDITED=1; ADMIN_EMAILS=""; '
                'DL28_WIZARD_AI_EDITED=1; AI_BASE=""; AI_KEY=""; AI_MODEL=""; '
                'DL28_WIZARD_EMAIL_EDITED=1; EMAIL_PROVIDER="test"; EMAIL_FROM="noreply@mega2-local.test"; '
                'SMTP_HOST=""; SMTP_PORT=""; SMTP_USER=""; SMTP_PASS=""; RESEND_KEY=""; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            p4d = subprocess.run(["bash", "-c", script4d, "bash", str(DEPLOY), str(rerun_root)], env=env_clear_test, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(p4d.returncode, 0)
            self.assertTrue((rerun_root / "tui_clear_override.yml").is_file(), p4d.stdout + p4d.stderr)
            r4d = (rerun_root / "tui_clear_override.yml").read_text(encoding="utf-8")
            self.assertIn('GOOGLE_CLIENT_ID: ""', r4d)
            self.assertIn('MEGAUI_SYSTEM_ADMIN_EMAILS: ""', r4d)
            self.assertIn('EMAIL_PROVIDER: "test"', r4d)
            for forbidden in (
                "env-gid", "demo-secret", "env-admin@example.com",
                "env-ghid", "env-ghsecret", "https://env-ai.example/v1",
                "env-aikey", "env-model", "env-smtp.example",
                "env-smtppass", "2525", "env-resend",
            ):
                self.assertNotIn(forbidden, r4d)
            # Also verify dependent secret removal in megaui-next.env when Google is cleared via state_from_env.
            clear_state_env = dict(env_clear_test)
            clear_state_env.update({
                "DL_MODE": "megaui",
                "DL_PROJECT": "p1",
                "DL_DEPLOY_DIR_CLI": str(rerun_state),
                "DL28_WIZARD_GOOGLE_EDITED": "1",
                "DL_GOOGLE_ID": "",
                "DL_GOOGLE_SECRET": "stale-secret-should-clear",
                "DL28_WIZARD_ADMIN_EMAILS_EDITED": "1",
                "DL_ADMIN_EMAILS": "",
            })
            cleared_state = compose_gen.state_from_env(clear_state_env)
            self.assertEqual(cleared_state["values"]["megaui.google_id"], "")
            self.assertEqual(cleared_state["values"]["megaui.google_secret"], "")
            self.assertEqual(cleared_state["values"]["megaui.admin_emails"], "")
            cleared_model = compose_gen.build_model(cleared_state)
            auth_clear = rerun_root / "clear_auth"
            auth_clear.mkdir(mode=0o700)
            env_clear_sec = sm.ensure_project_secrets(auth_clear, mode="megaui")
            env_clear_sec["megaui-next"]["GOOGLE_CLIENT_SECRET"] = "prior-live-secret"
            resolved_clear = sm._resolve_web_secrets(auth_clear, cleared_model, env_clear_sec, cleared_state["values"])
            self.assertNotIn("GOOGLE_CLIENT_SECRET", resolved_clear["megaui-next"])

    def test_dl28_traces_rerender_redacts_stderr_and_preserves_pipestatus(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "traces_rerender"
            state_dir = root / "state"
            auth_dir = state_dir / "secrets" / "p1"
            auth_dir.mkdir(parents=True, mode=0o700)
            compose_file = root / "compose.yml"
            compose_file.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n  megaui-next:\n    image: genedna/megaui:latest\n", encoding="utf-8")
            env = {
                k: v for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR")
            }
            env.update({
                "TMPDIR": str(tmp), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(state_dir),
                "FEISHU_ENABLED": "true", "FEISHU_APP_ID": "fixture", "FEISHU_APP_SECRET": "fixture-secret",
            })
            clean_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; TUI_LOG_KEPT=1; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                'DL28_FEISHU_OVERRIDE=true; '
                'make_py_runtime; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    if [[ -n "${DL06_LABELS_FILE:-}" ]]; then printf "FEISHU_APP_ID=fixture\\n" >&2; fi; '
                '    printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == commit-traces-identity ]]; then '
                '    python3 -I -B -c \'import hashlib, json, sys; from pathlib import Path; p=Path(sys.argv[1]); args=sys.argv[2:]; '
                'meta=Path(args[args.index("--meta-out")+1]) if "--meta-out" in args else None; '
                'd=json.loads(p.read_text()); '
                'd.setdefault("values",{})["traces.enabled"]=True; d.setdefault("value_states",{})["traces.enabled"]="explicit"; d.setdefault("provenance",{})["traces.enabled"]="saved"; '
                'd["values"]["traces.server_id"]="11111111-1111-4111-8111-111111111111"; d["value_states"]["traces.server_id"]="explicit"; d["provenance"]["traces.server_id"]="generated"; '
                'p.write_text(json.dumps(d)); '
                'meta and meta.write_text(json.dumps({"path": str(p.parent / "saved.json"), "changed": True, "pre_exists": False, "post_exists": True, "post_sha256": hashlib.sha256(b"x").hexdigest()}))\' "$2" "${@:3}"; '
                '    return 0; '
                '  fi; '
                '  dl_ensure_modules; python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/compose_gen.py" "$@"; '
                '}; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                'dl06_verify_final_labels() { return 0; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                'dl83_probe_ports() { return 0; }; '
                'dl06_orb_dns_probe() { return 0; }; '
                'dl_credentials() { '
                '  if [[ "${1:-}" == stage-candidate ]]; then return 9; fi; '
                '  return 0; '
                '}; '
                'dl07_backup_publication() { return 0; }; '
                'dl07_arm_rollback_traps() { return 0; }; '
                'dl07_restore_publication() { return 0; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc = subprocess.run(["bash", "-c", clean_script, "bash", str(DEPLOY), str(root)], env=env, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(proc.returncode, 0)
            log_text = (root / "tmp" / "install.log").read_text(encoding="utf-8")
            self.assertIn("FEISHU_APP_ID=<redacted>", log_text)
            self.assertNotIn("fixture", log_text)

            # Also verify PIPESTATUS preserves failing rerender exit status through dl28_run_stderr_to_log.
            fail_script = clean_script.replace(
                'printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0;',
                'if [[ -n "${DL06_LABELS_FILE:-}" && -f "$TEST_ROOT/tmp/dlwb-override.yml" ]] && grep -q "11111111-1111-4111-8111-111111111111" "$TEST_ROOT/tmp/dlwb-override.yml"; then return 7; fi; '
                'printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0;'
            )
            fail_proc = subprocess.run(["bash", "-c", fail_script, "bash", str(DEPLOY), str(root)], env=env, capture_output=True, text=True, timeout=120)
            self.assertNotEqual(fail_proc.returncode, 0)
            self.assertIn("re-render override with committed Traces server identity", fail_proc.stderr)

    def test_dl28_traces_rerender_refuses_concurrent_otp_generation_and_preserves_rollback(self):
        key_a = "A" * 43
        key_e = "A" * 42 + "E"
        key_b = _b64url(b"\x8e" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "traces_race"
            state_dir = root / "state"
            auth_dir = state_dir / "secrets" / "p1"
            priv_dir = auth_dir / "private"
            priv_dir.mkdir(parents=True, mode=0o700)
            key_file = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
            key_file.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(key_file, 0o600)
            compose_file = root / "compose.yml"
            compose_file.write_text("services:\n  mega2:\n    image: genedna/mega2:latest\n  megaui-next:\n    image: genedna/megaui:latest\n", encoding="utf-8")
            env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                    "ENTERPRISE_OTP_HMAC_KEY", "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "DL_FEISHU_OTP_KEY",
                )
            }
            env.update({
                "TMPDIR": str(tmp), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(state_dir),
                "FEISHU_ENABLED": "true", "FEISHU_APP_ID": "fixture", "FEISHU_APP_SECRET": "fixture-secret",
            })
            race_script = (
                'source "$1"; TEST_ROOT="$2"; CONC_KEY="$3"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; TUI_LOG_KEPT=1; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                'DL28_FEISHU_OVERRIDE=true; '
                'make_py_runtime; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_run_compose_gen() { '
                '  dl_ensure_modules; '
                '  if [[ "${1:-}" == commit-traces-identity ]]; then '
                '    python3 -I -B -c \'import hashlib, json, sys; from pathlib import Path; p=Path(sys.argv[1]); args=sys.argv[2:]; '
                'meta=Path(args[args.index("--meta-out")+1]) if "--meta-out" in args else None; '
                'd=json.loads(p.read_text()); '
                'd.setdefault("values",{})["traces.enabled"]=True; d.setdefault("value_states",{})["traces.enabled"]="explicit"; d.setdefault("provenance",{})["traces.enabled"]="saved"; '
                'd["values"]["traces.server_id"]="11111111-1111-4111-8111-111111111111"; d["value_states"]["traces.server_id"]="explicit"; d["provenance"]["traces.server_id"]="generated"; '
                'p.write_text(json.dumps(d)); '
                'meta and meta.write_text(json.dumps({"path": str(p.parent / "saved.json"), "changed": True, "pre_exists": False, "post_exists": True, "post_sha256": hashlib.sha256(b"x").hexdigest()}))\' "$2" "${@:3}"; '
                '    ( '
                '      export DL_MODE=megaui DL_PLATFORM=linux DL_PROJECT=p1 DL_DEPLOY_DIR_CLI="$TEST_ROOT/state" '
                '        DL_FEISHU_ENABLED=true DL_FEISHU_APP_ID=fixture DL_FEISHU_APP_SECRET=fixture-secret '
                '        DL_FEISHU_OTP_KEY="$CONC_KEY"; '
                '      python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/compose_gen.py" state-from-env "$TEST_ROOT/conc-state.json" && '
                '      python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/compose_gen.py" prepare-state "$TEST_ROOT/conc-state.json" "$TEST_ROOT/conc-override.yml" --no-probe --ephemeral-dest --images-only '
                '    ) || return 1; '
                '    return 0; '
                '  fi; '
                '  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/compose_gen.py" "$@"; '
                '}; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                'dl06_verify_final_labels() { return 0; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                'dl83_probe_ports() { return 0; }; '
                'dl06_orb_dns_probe() { return 0; }; '
                'dl_credentials() { '
                '  if [[ "${1:-}" == stage-candidate ]]; then return 9; fi; '
                '  return 0; '
                '}; '
                'dl07_backup_publication() { return 0; }; '
                'dl07_arm_rollback_traps() { return 0; }; '
                'dl07_restore_publication() { return 0; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc = subprocess.run(
                ["bash", "-c", race_script, "bash", str(DEPLOY), str(root), key_e],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc.returncode, 0)
            log_text = (root / "tmp" / "install.log").read_text(encoding="utf-8")
            self.assertIn("OTP_GENERATION_MISMATCH", log_text)
            self.assertEqual(key_file.read_text(encoding="utf-8"), key_e + "\n")
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)

            # Also verify rollback ownership is preserved across BOTH prepare calls when the first prepare
            # rotates the key and the second prepare (Traces rerender) reuses that new key before a late failure.
            own_root = Path(tmp).resolve() / "traces_ownership"
            own_state_dir = own_root / "state"
            own_priv = own_state_dir / "secrets" / "p1" / "private"
            own_priv.mkdir(parents=True, mode=0o700)
            own_key = own_priv / "ENTERPRISE_OTP_HMAC_KEY"
            own_key.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(own_key, 0o600)
            (own_root / "compose.yml").write_text(
                "services:\n  mega2:\n    image: genedna/mega2:latest\n  megaui-next:\n    image: genedna/megaui:latest\n",
                encoding="utf-8",
            )
            own_env = dict(env)
            own_env.update({
                "HOME": str(own_root),
                "MEGA2_DEPLOY_DIR": str(own_state_dir),
                "ENTERPRISE_OTP_HMAC_KEY": key_b,
            })
            own_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; TUI_LOG_KEPT=1; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                'DL28_FEISHU_OVERRIDE=true; '
                'make_py_runtime; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_run_compose_gen() { '
                '  dl_ensure_modules; '
                '  if [[ "${1:-}" == commit-traces-identity ]]; then '
                '    python3 -I -B -c \'import hashlib, json, sys; from pathlib import Path; p=Path(sys.argv[1]); args=sys.argv[2:]; '
                'meta=Path(args[args.index("--meta-out")+1]) if "--meta-out" in args else None; '
                'd=json.loads(p.read_text()); '
                'd.setdefault("values",{})["traces.enabled"]=True; d.setdefault("value_states",{})["traces.enabled"]="explicit"; d.setdefault("provenance",{})["traces.enabled"]="saved"; '
                'd["values"]["traces.server_id"]="22222222-2222-4222-8222-222222222222"; d["value_states"]["traces.server_id"]="explicit"; d["provenance"]["traces.server_id"]="generated"; '
                'p.write_text(json.dumps(d)); '
                'meta and meta.write_text(json.dumps({"path": str(p.parent / "saved.json"), "changed": False, "pre_exists": False, "post_exists": True, "post_sha256": hashlib.sha256(b"x").hexdigest()}))\' "$2" "${@:3}"; '
                '    return 0; '
                '  fi; '
                '  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/compose_gen.py" "$@"; '
                '}; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                'dl06_verify_final_labels() { return 0; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                'dl83_probe_ports() { return 0; }; '
                'dl06_orb_dns_probe() { return 0; }; '
                'dl_credentials() { '
                '  if [[ "${1:-}" == stage-candidate ]]; then printf "stage-candidate\\n" >"$TEST_ROOT/stage_reached"; return 9; fi; '
                '  return 0; '
                '}; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            own_proc = subprocess.run(
                ["bash", "-c", own_script, "bash", str(DEPLOY), str(own_root)],
                env=own_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            own_log = (own_root / "tmp" / "install.log").read_text(encoding="utf-8")
            self.assertNotEqual(own_proc.returncode, 0)
            self.assertTrue((own_root / "stage_reached").is_file(), own_proc.stdout + own_proc.stderr + own_log)
            self.assertIn("22222222-2222-4222-8222-222222222222", (own_root / "tmp" / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertNotIn("INVALID_OTP_HMAC_KEY", own_proc.stdout + own_proc.stderr + own_log)
            self.assertEqual(own_key.read_text(encoding="utf-8"), key_a + "\n", own_proc.stdout + own_proc.stderr)
            self.assertEqual(stat.S_IMODE(own_key.stat().st_mode), 0o600)

    def test_dl28_wizard_recovers_pending_otp_before_snapshot_and_binds_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "p1_retry"
            state_dir = root / "state"
            auth = state_dir / "secrets" / "p1"
            key_path = compose_gen.dl28_otp_key_path(auth)
            key_path.parent.mkdir(parents=True, mode=0o700)
            initial_key = _b64url(b"\x21" * 32)
            replacement_key = _b64url(b"\x22" * 32)
            key_path.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)
            orig_dest = auth / "override.yml"
            orig_dest.write_text("old-override\n", encoding="utf-8")
            os.chmod(orig_dest, 0o600)

            cr_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(state_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            real_replace = os.replace
            with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)):
                def crash_before_dest(src, dst):
                    if Path(dst).resolve() == orig_dest.resolve():
                        raise SystemExit(99)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_before_dest):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(cr_state, orig_dest)

            # Replacement key B is on disk while A is in the pending commit journal.
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), replacement_key)
            self.assertTrue((key_path.parent / compose_gen._DL28_PENDING_COMMIT_NAME).exists())

            (root / "compose.yml").write_text(
                "services:\n  mega2:\n    image: genedna/mega2:latest\n  megaui-next:\n    image: genedna/megaui:latest\n",
                encoding="utf-8",
            )
            env = {
                k: v for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR")
            }
            env.update({
                "TMPDIR": str(tmp), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(state_dir),
                "FEISHU_ENABLED": "true", "FEISHU_APP_ID": "cli_x", "FEISHU_APP_SECRET": "s3cret-value",
            })
            wiz_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                'DL28_FEISHU_OVERRIDE=true; '
                'make_py_runtime; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    if [[ -n "${DL06_LABELS_FILE:-}" ]]; then '
                '      cat "$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY" > "$TEST_ROOT/observed_key_attempt"; '
                '      return 1; '
                '    fi; '
                '    printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            for attempt in (1, 2):
                proc = subprocess.run(
                    ["bash", "-c", wiz_script, "bash", str(DEPLOY), str(root)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual((root / "observed_key_attempt").read_text(encoding="utf-8").strip(), initial_key)
                self.assertEqual(key_path.read_text(encoding="utf-8").strip(), initial_key)
                self.assertFalse((key_path.parent / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertEqual(orig_dest.read_text(encoding="utf-8"), "old-override\n")

            # Generation-bound shell restore refuses to overwrite a newer concurrent key generation.
            third_key = _b64url(b"\x23" * 32)
            gen_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp_gen"; mkdir -p "$TMP_DIR"; TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1"; make_py_runtime; '
                'dl28_snapshot_otp_pre_bak || exit 11; '
                'DL28_OTP_POST_ARMED=1; DL28_OTP_POST_EXISTS=1; DL28_OTP_POST_SHA="$3"; '
                'printf "%s\\n" "$4" > "$GATEWAY_DIR/private/ENTERPRISE_OTP_HMAC_KEY"; chmod 600 "$GATEWAY_DIR/private/ENTERPRISE_OTP_HMAC_KEY"; '
                'dl28_restore_otp_pre_bak'
            )
            gen_proc = subprocess.run(
                [
                    "bash", "-c", gen_script, "bash", str(DEPLOY), str(root),
                    hashlib.sha256((replacement_key + "\n").encode("utf-8")).hexdigest(),
                    third_key,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(gen_proc.returncode, 3)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), third_key)

    def test_dl28_vanished_ephemeral_override_dir_recovers_both_prior_states(self):
        initial_key = _b64url(b"\x31" * 32)
        replacement_key = _b64url(b"\x32" * 32)
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as tmp:
            for prior_exists in (False, True):
                case_root = Path(tmp) / f"prior_{prior_exists}"
                auth = case_root / "secrets" / "mega2"
                key_path = compose_gen.dl28_otp_key_path(auth)
                key_path.parent.mkdir(parents=True, mode=0o700)
                key_path.write_text(initial_key + "\n", encoding="utf-8")
                os.chmod(key_path, 0o600)
                tmp1_dir = case_root / "tmp1"
                tmp1_dir.mkdir(mode=0o700)
                dest1 = tmp1_dir / "dlwb-override.yml"
                if prior_exists:
                    dest1.write_text("prior-ephemeral\n", encoding="utf-8")
                    os.chmod(dest1, 0o600)
                state1 = _megaui_state(
                    **{
                        "deployment.deploy_dir": str(case_root),
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_x",
                        "megaui.feishu.app_secret": "s3cret-value",
                        "megaui.feishu.otp_hmac_key": replacement_key,
                    }
                )
                with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)):
                    def crash_before_dest1(src, dst):
                        if Path(dst).resolve() == dest1.resolve():
                            raise SystemExit(99)
                        return real_replace(src, dst)

                    with mock.patch("os.replace", side_effect=crash_before_dest1):
                        with self.assertRaises(SystemExit):
                            compose_gen.commit_images(state1, dest1, dest_ephemeral=True)

                self.assertEqual(key_path.read_text(encoding="utf-8").strip(), replacement_key)
                self.assertTrue((key_path.parent / compose_gen._DL28_PENDING_COMMIT_NAME).exists())

                # Simulate per-run tmp1 cleanup before retrying in tmp2 without manual key.
                shutil.rmtree(tmp1_dir)
                tmp2_dir = case_root / "tmp2"
                tmp2_dir.mkdir(mode=0o700)
                dest2 = tmp2_dir / "dlwb-override.yml"
                state2 = _megaui_state(
                    **{
                        "deployment.deploy_dir": str(case_root),
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_x",
                        "megaui.feishu.app_secret": "s3cret-value",
                    }
                )
                rc2, info2 = compose_gen.prepare_dlwb_override(state2, dest2, probe_ports=False, dest_ephemeral=True)
                self.assertEqual(rc2, 0, info2)
                self.assertEqual(key_path.read_text(encoding="utf-8").strip(), initial_key)
                self.assertIn(initial_key, dest2.read_text(encoding="utf-8"))
                self.assertFalse((key_path.parent / compose_gen._DL28_PENDING_COMMIT_NAME).exists())

            # Durable targets with a prior file still fail closed if their parent dir vanishes.
            dur_root = Path(tmp) / "durable_missing"
            dur_auth = dur_root / "secrets" / "mega2"
            dur_key = compose_gen.dl28_otp_key_path(dur_auth)
            dur_key.parent.mkdir(parents=True, mode=0o700)
            dur_key.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(dur_key, 0o600)
            dur_sub = dur_root / "durable_dir"
            dur_sub.mkdir(mode=0o700)
            dur_dest = dur_sub / "override.yml"
            dur_dest.write_text("durable-old\n", encoding="utf-8")
            dur_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(dur_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)):
                def crash_dur(src, dst):
                    if Path(dst).resolve() == dur_dest.resolve():
                        raise SystemExit(99)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_dur):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(dur_state, dur_dest, dest_ephemeral=False)
            shutil.rmtree(dur_sub)
            with self.assertRaises(schema.ConfigError) as dur_err:
                compose_gen._cli(["dl28-recover-pending", str(dur_key.parent)])
            self.assertEqual(dur_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")

            # Copied journal from project A to project B must fail closed without touching A or B.
            proj_a_root = Path(tmp) / "proj_a"
            proj_a_priv = proj_a_root / "secrets" / "mega2" / "private"
            proj_a_key = proj_a_priv / "ENTERPRISE_OTP_HMAC_KEY"
            proj_a_priv.mkdir(parents=True, mode=0o700)
            proj_a_key.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(proj_a_key, 0o600)
            proj_a_tmp = proj_a_root / "tmp1"
            proj_a_tmp.mkdir(mode=0o700)
            proj_a_dest = proj_a_tmp / "dlwb-override.yml"
            state_a = _megaui_state(
                **{
                    "deployment.deploy_dir": str(proj_a_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)):
                def crash_proj_a_dest(src, dst):
                    if Path(dst).resolve() == proj_a_dest.resolve():
                        raise SystemExit(99)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_proj_a_dest):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(state_a, proj_a_dest, dest_ephemeral=True)
            a_pending = proj_a_priv / compose_gen._DL28_PENDING_COMMIT_NAME
            self.assertTrue(a_pending.exists())
            a_pending_bytes = a_pending.read_bytes()
            self.assertEqual(proj_a_key.read_text(encoding="utf-8").strip(), replacement_key)

            proj_b_root = Path(tmp) / "proj_b"
            proj_b_priv = proj_b_root / "secrets" / "mega2" / "private"
            proj_b_priv.parent.mkdir(parents=True, mode=0o700)
            shutil.copytree(proj_a_priv, proj_b_priv)
            os.chmod(proj_b_priv, 0o700)
            b_pending = proj_b_priv / compose_gen._DL28_PENDING_COMMIT_NAME
            proj_b_key = proj_b_priv / "ENTERPRISE_OTP_HMAC_KEY"
            with self.assertRaises(schema.ConfigError) as cross_err:
                compose_gen._cli(["dl28-recover-pending", str(proj_b_priv)])
            self.assertEqual(cross_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertEqual(proj_a_key.read_text(encoding="utf-8").strip(), replacement_key)
            self.assertEqual(a_pending.read_bytes(), a_pending_bytes)
            self.assertEqual(proj_b_key.read_text(encoding="utf-8").strip(), replacement_key)
            self.assertEqual(b_pending.read_bytes(), a_pending_bytes)

            # Recovery must also revalidate dest_path (assert_writable_output), collisions, and tmp parent ownership.
            sentinel_root_yml = proj_a_root / compose_gen.ROOT_COMPOSE_NAMES[0]
            sentinel_root_yml.write_bytes(b"PROTECTED_COMPOSE\n")
            os.chmod(sentinel_root_yml, 0o600)
            bad_dest_doc = json.loads(a_pending_bytes.decode("utf-8"))
            bad_dest_doc["dest_path"] = str(sentinel_root_yml)
            bad_dest_doc["tmp_dest_name"] = None
            a_pending.write_bytes(json.dumps(bad_dest_doc, sort_keys=True).encode("utf-8"))
            os.chmod(a_pending, 0o600)
            with self.assertRaises(schema.ConfigError) as imm_err:
                compose_gen._cli(["dl28-recover-pending", str(proj_a_priv)])
            self.assertEqual(imm_err.exception.code, "ROOT_COMPOSE_IMMUTABLE")
            self.assertEqual(sentinel_root_yml.read_bytes(), b"PROTECTED_COMPOSE\n")
            self.assertTrue(a_pending.exists())

            coll_doc = json.loads(a_pending_bytes.decode("utf-8"))
            coll_doc["dest_path"] = str(proj_a_priv / ".otp-key.lock")
            coll_doc["tmp_dest_name"] = None
            a_pending.write_bytes(json.dumps(coll_doc, sort_keys=True).encode("utf-8"))
            os.chmod(a_pending, 0o600)
            with self.assertRaises(schema.ConfigError) as coll_err:
                compose_gen._cli(["dl28-recover-pending", str(proj_a_priv)])
            self.assertEqual(coll_err.exception.code, "UNSAFE_CREDENTIAL_FILE")
            self.assertTrue(a_pending.exists())

            foreign_dir = proj_a_root / "foreign_tmp"
            foreign_dir.mkdir(mode=0o700)
            foreign_sentinel = foreign_dir / "keep.txt"
            foreign_sentinel.write_bytes(b"DO_NOT_UNLINK\n")
            bad_tmp_doc = json.loads(a_pending_bytes.decode("utf-8"))
            bad_tmp_doc["tmp_dest_name"] = str(foreign_sentinel)
            a_pending.write_bytes(json.dumps(bad_tmp_doc, sort_keys=True).encode("utf-8"))
            os.chmod(a_pending, 0o600)
            with self.assertRaises(schema.ConfigError) as tmp_err:
                compose_gen._cli(["dl28-recover-pending", str(proj_a_priv)])
            self.assertEqual(tmp_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertEqual(foreign_sentinel.read_bytes(), b"DO_NOT_UNLINK\n")
            self.assertTrue(a_pending.exists())

            same_dir_dest_foreign = proj_a_tmp / "dlwb-override.yml.keep"
            same_dir_dest_foreign.write_bytes(b"DO_NOT_UNLINK_SAME_DIR_DEST\n")
            os.chmod(same_dir_dest_foreign, 0o600)
            bad_same_dest_doc = json.loads(a_pending_bytes.decode("utf-8"))
            bad_same_dest_doc["tmp_dest_name"] = str(same_dir_dest_foreign)
            a_pending.write_bytes(json.dumps(bad_same_dest_doc, sort_keys=True).encode("utf-8"))
            os.chmod(a_pending, 0o600)
            with self.assertRaises(schema.ConfigError) as same_dest_err:
                compose_gen._cli(["dl28-recover-pending", str(proj_a_priv)])
            self.assertEqual(same_dest_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertEqual(same_dir_dest_foreign.read_bytes(), b"DO_NOT_UNLINK_SAME_DIR_DEST\n")
            self.assertTrue(a_pending.exists())

            same_dir_key_foreign = proj_a_priv / "ENTERPRISE_OTP_HMAC_KEY.keep"
            same_dir_key_foreign.write_bytes(b"DO_NOT_UNLINK_SAME_DIR_KEY\n")
            os.chmod(same_dir_key_foreign, 0o600)
            bad_same_key_doc = json.loads(a_pending_bytes.decode("utf-8"))
            bad_same_key_doc["tmp_key_name"] = str(same_dir_key_foreign)
            a_pending.write_bytes(json.dumps(bad_same_key_doc, sort_keys=True).encode("utf-8"))
            os.chmod(a_pending, 0o600)
            with self.assertRaises(schema.ConfigError) as same_key_err:
                compose_gen._cli(["dl28-recover-pending", str(proj_a_priv)])
            self.assertEqual(same_key_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertEqual(same_dir_key_foreign.read_bytes(), b"DO_NOT_UNLINK_SAME_DIR_KEY\n")
            self.assertTrue(a_pending.exists())

            # Restore original journal and confirm project A itself still recovers cleanly.
            a_pending.write_bytes(a_pending_bytes)
            os.chmod(a_pending, 0o600)
            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(proj_a_priv)]), 0)
            self.assertEqual(proj_a_key.read_text(encoding="utf-8").strip(), initial_key)
            self.assertFalse(a_pending.exists())
            self.assertEqual(same_dir_dest_foreign.read_bytes(), b"DO_NOT_UNLINK_SAME_DIR_DEST\n")
            self.assertEqual(same_dir_key_foreign.read_bytes(), b"DO_NOT_UNLINK_SAME_DIR_KEY\n")

    def test_dl28_failed_early_otp_restore_retains_backup_and_propagates_failure(self):
        initial_key = _b64url(b"\x41" * 32)
        replacement_key = _b64url(b"\x42" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            wiz_root = Path(tmp) / "wiz_restore_fail"
            wiz_state = wiz_root / "state"
            wiz_auth = wiz_state / "secrets" / "p1"
            (wiz_auth / "private").mkdir(parents=True, mode=0o700)
            key_file = wiz_auth / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            key_file.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(key_file, 0o600)
            (wiz_auth / "deploy-local.compose.yml").write_text("old-compose\n", encoding="utf-8")
            (wiz_root / "compose.yml").write_text(
                "services:\n  mega2:\n    image: genedna/mega2:latest\n  megaui-next:\n    image: genedna/megaui:latest\n",
                encoding="utf-8",
            )
            env = {
                k: v for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR")
            }
            env.update({
                "TMPDIR": str(tmp), "HOME": str(wiz_root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(wiz_state),
                "FEISHU_ENABLED": "true", "FEISHU_APP_ID": "cli_x", "FEISHU_APP_SECRET": "s3cret-value",
                "ENTERPRISE_OTP_HMAC_KEY": replacement_key,
            })
            wiz_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                'DL28_FEISHU_OVERRIDE=true; '
                'make_py_runtime; '
                'docker() { return 0; }; '
                'docker_compose() { '
                '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                '    if [[ -n "${DL06_LABELS_FILE:-}" ]]; then '
                '      cat "$AUTHORITY_ROOT/private/ENTERPRISE_OTP_HMAC_KEY" > "$TEST_ROOT/observed_key_before_fail"; '
                '      chmod 500 "$AUTHORITY_ROOT/private"; '
                '      return 1; '
                '    fi; '
                '    printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; return 0; '
                '  fi; '
                '  return 0; '
                '}; '
                'run_builder() { echo unchanged; return 0; }; '
                'dl06_validate_scope_evidence() { return 0; }; '
                'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                'dl08_cedar_install_guard() { return 0; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            try:
                proc = subprocess.run(
                    ["bash", "-c", wiz_script, "bash", str(DEPLOY), str(wiz_root)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            finally:
                if (wiz_auth / "private").exists():
                    os.chmod(wiz_auth / "private", 0o700)
            self.assertEqual(proc.returncode, 3)
            self.assertEqual((wiz_root / "observed_key_before_fail").read_text(encoding="utf-8").strip(), replacement_key)
            self.assertEqual(key_file.read_text(encoding="utf-8").strip(), replacement_key)
            self.assertIn("recovery backup retained at:", proc.stderr)
            bak_dirs = sorted(Path(tmp).glob("dl28-otp-bak.*"))
            self.assertEqual(len(bak_dirs), 1)
            self.assertIn(str(bak_dirs[0]), proc.stderr)
            self.assertEqual((bak_dirs[0] / "key").read_text(encoding="utf-8").strip(), initial_key)

    def test_dl28_sms_disable_clears_sms_auth_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "deploy"
            root.mkdir(mode=0o700)
            auth = root / "secrets" / "mega2"
            on = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.sms.enabled": True,
                    "megaui.sms.account_id": "acct-1",
                    "megaui.sms.auth_token": "sms-live-token",
                },
                environ={},
            )
            on_model = compose_gen.build_model(on)
            compose_gen.apply_images(on_model, on)
            sm.write_model(auth, on_model, sm.ensure_project_secrets(auth, mode="megaui"), on["values"])
            self.assertEqual(sm.read_env(auth / "megaui-next.env")["SMS_AUTH_TOKEN"], "sms-live-token")

            off = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.sms.enabled": False,
                },
                environ={},
            )
            off_model = compose_gen.build_model(off)
            compose_gen.apply_images(off_model, off)
            sm.write_model(
                auth,
                off_model,
                sm.service_env("megaui", sm.saved_values(auth)),
                off["values"],
            )
            self.assertNotIn("SMS_AUTH_TOKEN", sm.read_env(auth / "megaui-next.env"))

    def test_dl28_save_state_persists_feishu_enabled_while_live_load_stays_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "deploy-state.json"
            state = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "sek",
                },
                environ={},
            )
            payload = json.loads(schema._build_saved_state_payload(state, environ={}).decode("utf-8"))
            self.assertTrue(payload["values"]["megaui.feishu.enabled"])
            self.assertNotIn("megaui.feishu.app_id", payload["values"])
            self.assertNotIn("megaui.feishu.app_secret", payload["values"])
            schema.save_state(state, state_path, environ={})
            self.assertTrue(state_path.is_file())
            with self.assertRaises(schema.ConfigError) as live_err:
                schema.load_state(saved_path=state_path, environ={})
            self.assertEqual(live_err.exception.code, "FEISHU_CREDENTIALS_REQUIRED")
            bad_state = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "sek",
                },
                environ={},
            )
            bad_state["values"]["megaui.feishu.app_secret"] = ""
            with self.assertRaises(schema.ConfigError) as strict_err:
                schema.derive_values(bad_state, environ={}, require_external_secrets=False)
            self.assertEqual(strict_err.exception.code, "FEISHU_CREDENTIALS_REQUIRED")

    def test_dl28_wizard_rollback_refuses_concurrent_writer_after_post_arm_and_when_unarmed(self):
        key_a = _b64url(b"\x51" * 32)
        key_b = _b64url(b"\x52" * 32)
        key_c = _b64url(b"\x53" * 32)
        sha_b = hashlib.sha256((key_b + "\n").encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "NO_COLOR",
                )
            }
            env.update({"TMPDIR": str(tmp), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en"})

            # Scenario 1: Snapshot A, commit B and arm digest, concurrent writer installs C under lock ->
            # both dl28_restore_otp_pre_bak and dl07_restore_publication refuse and C survives with backup retained.
            s1_state_dir = root / "s1" / "state"
            s1_auth = s1_state_dir / "secrets" / "p1"
            s1_key = compose_gen.dl28_otp_key_path(s1_auth)
            s1_key.parent.mkdir(parents=True, mode=0o700)
            s1_key.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(s1_key, 0o600)

            s1_b_dest = root / "s1" / "b.yml"
            s1_c_dest = root / "s1" / "c.yml"
            # Snapshot A, then commit B, then concurrent C, then restore:
            script_s1 = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; SECURE_TMP_BASE="$TEST_ROOT/bakbase"; mkdir -p -m 700 "$SECURE_TMP_BASE"; '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1"; make_py_runtime; '
                'dl28_snapshot_otp_pre_bak || exit 11; '
                'python3 -I -B -c "import sys; sys.path.insert(0, sys.argv[1]); '
                'from deploy_local.py import compose_gen, options_schema as s; '
                'st=s.load_state(cli_values={\'deployment.mode\':\'megaui\',\'deployment.deploy_dir\':sys.argv[2],\'deployment.project_name\':\'p1\',\'megaui.feishu.enabled\':True,\'megaui.feishu.app_id\':\'cli_x\',\'megaui.feishu.app_secret\':\'s3cret\',\'megaui.feishu.otp_hmac_key\':sys.argv[3]},environ={}); '
                'rc,_=compose_gen.commit_images(st, sys.argv[4]); assert rc==0" "$3" "$TEST_ROOT/state" "$4" "$5"; '
                'DL28_OTP_POST_ARMED=1; DL28_OTP_POST_EXISTS=1; DL28_OTP_POST_SHA="$6"; '
                'python3 -I -B -c "import sys; sys.path.insert(0, sys.argv[1]); '
                'from deploy_local.py import compose_gen, options_schema as s; '
                'st=s.load_state(cli_values={\'deployment.mode\':\'megaui\',\'deployment.deploy_dir\':sys.argv[2],\'deployment.project_name\':\'p1\',\'megaui.feishu.enabled\':True,\'megaui.feishu.app_id\':\'cli_x\',\'megaui.feishu.app_secret\':\'s3cret\',\'megaui.feishu.otp_hmac_key\':sys.argv[3]},environ={}); '
                'rc,_=compose_gen.commit_images(st, sys.argv[4]); assert rc==0" "$3" "$TEST_ROOT/state" "$7" "$8"; '
                'dl28_restore_otp_pre_bak'
            )
            proc1 = subprocess.run(
                [
                    "bash", "-c", script_s1, "bash", str(DEPLOY), str(root / "s1"),
                    str(ROOT / "scripts"), key_b, str(s1_b_dest), sha_b, key_c, str(s1_c_dest),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc1.returncode, 3, proc1.stderr)
            self.assertEqual(s1_key.read_text(encoding="utf-8").strip(), key_c)
            self.assertIn("recovery backup retained at:", proc1.stderr)
            bak1 = sorted((root / "s1" / "bakbase").glob("dl28-otp-bak.*"))
            self.assertEqual(len(bak1), 1)
            self.assertEqual((bak1[0] / "key").read_text(encoding="utf-8").strip(), key_a)

            # Scenario 2: Snapshot A, concurrent writer installs C under lock, preparation fails before any swap (post_armed=0) ->
            # early rollback refuses, C survives, backup retained. Also verify dl07_restore_publication with post_armed=0.
            s2_state_dir = root / "s2" / "state"
            s2_auth = s2_state_dir / "secrets" / "p1"
            s2_key = compose_gen.dl28_otp_key_path(s2_auth)
            s2_key.parent.mkdir(parents=True, mode=0o700)
            s2_key.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(s2_key, 0o600)
            s2_c_dest = root / "s2" / "c.yml"
            script_s2 = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; SECURE_TMP_BASE="$TEST_ROOT/bakbase"; mkdir -p -m 700 "$SECURE_TMP_BASE"; '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1"; make_py_runtime; '
                'dl28_snapshot_otp_pre_bak || exit 11; '
                'python3 -I -B -c "import sys; sys.path.insert(0, sys.argv[1]); '
                'from deploy_local.py import compose_gen, options_schema as s; '
                'st=s.load_state(cli_values={\'deployment.mode\':\'megaui\',\'deployment.deploy_dir\':sys.argv[2],\'deployment.project_name\':\'p1\',\'megaui.feishu.enabled\':True,\'megaui.feishu.app_id\':\'cli_x\',\'megaui.feishu.app_secret\':\'s3cret\',\'megaui.feishu.otp_hmac_key\':sys.argv[3]},environ={}); '
                'rc,_=compose_gen.commit_images(st, sys.argv[4]); assert rc==0" "$3" "$TEST_ROOT/state" "$4" "$5"; '
                'DL28_OTP_POST_ARMED=0; DL28_OTP_POST_EXISTS=0; DL28_OTP_POST_SHA=""; '
                'dl28_restore_otp_pre_bak'
            )
            proc2 = subprocess.run(
                [
                    "bash", "-c", script_s2, "bash", str(DEPLOY), str(root / "s2"),
                    str(ROOT / "scripts"), key_c, str(s2_c_dest),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc2.returncode, 3, proc2.stderr)
            self.assertEqual(s2_key.read_text(encoding="utf-8").strip(), key_c)
            self.assertIn("recovery backup retained at:", proc2.stderr)
            bak2 = sorted((root / "s2" / "bakbase").glob("dl28-otp-bak.*"))
            self.assertEqual(len(bak2), 1)
            self.assertEqual((bak2[0] / "key").read_text(encoding="utf-8").strip(), key_a)

            # Scenario 2b: dl07_backup_publication snapshots A, concurrent writer installs C, dl07_restore_publication with post_armed=0
            # refuses via dl28-otp-restore and keeps C.
            s3_state_dir = root / "s3" / "state"
            s3_auth = s3_state_dir / "secrets" / "p1"
            s3_key = compose_gen.dl28_otp_key_path(s3_auth)
            s3_key.parent.mkdir(parents=True, mode=0o700)
            s3_key.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(s3_key, 0o600)
            s3_c_dest = root / "s3" / "c.yml"
            script_s3 = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; SECURE_TMP_BASE="$TEST_ROOT/bakbase"; mkdir -p -m 700 "$SECURE_TMP_BASE"; '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1"; STATE_DIR="$TEST_ROOT/state"; DEPLOY_DIR="$TEST_ROOT/state"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; make_py_runtime; '
                'dl07_backup_publication || exit 11; '
                'python3 -I -B -c "import sys; sys.path.insert(0, sys.argv[1]); '
                'from deploy_local.py import compose_gen, options_schema as s; '
                'st=s.load_state(cli_values={\'deployment.mode\':\'megaui\',\'deployment.deploy_dir\':sys.argv[2],\'deployment.project_name\':\'p1\',\'megaui.feishu.enabled\':True,\'megaui.feishu.app_id\':\'cli_x\',\'megaui.feishu.app_secret\':\'s3cret\',\'megaui.feishu.otp_hmac_key\':sys.argv[3]},environ={}); '
                'rc,_=compose_gen.commit_images(st, sys.argv[4]); assert rc==0" "$3" "$TEST_ROOT/state" "$4" "$5"; '
                'DL28_OTP_POST_ARMED=0; DL28_OTP_POST_EXISTS=0; DL28_OTP_POST_SHA=""; '
                'dl07_restore_publication'
            )
            proc3 = subprocess.run(
                [
                    "bash", "-c", script_s3, "bash", str(DEPLOY), str(root / "s3"),
                    str(ROOT / "scripts"), key_c, str(s3_c_dest),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc3.returncode, 0)
            self.assertEqual(s3_key.read_text(encoding="utf-8").strip(), key_c)

            # Scenario 3 (Codex R73 P1-2): Wizard publishes B and arms rollback with B's writer ID.
            # Two subsequent commit_images calls publish C then B (same digest as wizard's B, new writer ID).
            # Stale rollback via _dl28_otp_restore_locked (both 8-arg and stale-writer 9-arg) must refuse,
            # leaving B, last owner, and backup intact.
            s4_root = root / "s4"
            s4_state_dir = s4_root / "state"
            s4_auth = s4_state_dir / "secrets" / "p1"
            s4_priv = s4_auth / "private"
            s4_priv.mkdir(parents=True, mode=0o700)
            k1 = _b64url(bytes([1]) * 32)
            k2 = _b64url(bytes([2]) * 32)
            k3 = _b64url(bytes([3]) * 32)
            sha1 = hashlib.sha256((k1 + "\n").encode("utf-8")).hexdigest()
            sha2 = hashlib.sha256((k2 + "\n").encode("utf-8")).hexdigest()
            s4_key = compose_gen.dl28_otp_key_path(s4_auth)
            s4_key.write_text(k1 + "\n", encoding="utf-8")
            os.chmod(s4_key, 0o600)
            s4_bak = s4_root / "bak_a"
            s4_bak.write_bytes((k1 + "\n").encode("utf-8"))
            os.chmod(s4_bak, 0o600)

            s4_meta = s4_root / "wiz-meta.json"
            s4_wiz_dest = s4_root / "wiz.yml"
            wiz_st = _megaui_state(
                **{
                    "deployment.deploy_dir": str(s4_state_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": k2,
                }
            )
            rc_w, _ = compose_gen.prepare_dlwb_override(
                wiz_st, s4_wiz_dest, probe_ports=False, otp_meta_out=s4_meta
            )
            self.assertEqual(rc_w, 0)
            wiz_meta_doc = json.loads(s4_meta.read_text(encoding="utf-8"))
            self.assertTrue(wiz_meta_doc["key_changed"])
            wiz_writer_id = wiz_meta_doc["post_writer_id"]
            self.assertTrue(wiz_writer_id)

            for idx, (k_val, d_name) in enumerate(((k3, "c.yml"), (k2, "b2.yml")), start=1):
                st_cur = _megaui_state(
                    **{
                        "deployment.deploy_dir": str(s4_state_dir),
                        "deployment.project_name": "p1",
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_x",
                        "megaui.feishu.app_secret": "s3cret-value",
                        "megaui.feishu.otp_hmac_key": k_val,
                    }
                )
                rc_i, err_i = compose_gen.commit_images(st_cur, s4_root / d_name)
                self.assertEqual(rc_i, 0, f"commit {idx} failed: {err_i}")

            last_owner = compose_gen._dl28_read_otp_owner(s4_priv)
            self.assertIsInstance(last_owner, dict)
            self.assertNotEqual(last_owner["writer_id"], wiz_writer_id)
            self.assertEqual(last_owner["key_sha256"], sha2)

            for stale_call in (
                lambda: compose_gen._dl28_otp_restore_locked(
                    s4_priv, "present", sha1, "44", str(s4_bak), "1", "1", sha2
                ),
                lambda: compose_gen._dl28_otp_restore_locked(
                    s4_priv, "present", sha1, "44", str(s4_bak), "1", "1", sha2, wiz_writer_id
                ),
            ):
                with self.assertRaises(schema.ConfigError) as stale_err:
                    stale_call()
                self.assertEqual(stale_err.exception.code, "OTP_GENERATION_MISMATCH")
                self.assertEqual(s4_key.read_text(encoding="utf-8").strip(), k2)
                self.assertEqual(compose_gen._dl28_read_otp_owner(s4_priv), last_owner)
                self.assertEqual(s4_bak.read_bytes(), (k1 + "\n").encode("utf-8"))

            # Matching writer ID via dl28_record_otp_meta -> dl28_restore_otp_pre_bak succeeds when uncontended.
            s5_root = root / "s5"
            s5_state_dir = s5_root / "state"
            s5_auth = s5_state_dir / "secrets" / "p1"
            s5_key = compose_gen.dl28_otp_key_path(s5_auth)
            s5_key.parent.mkdir(parents=True, mode=0o700)
            s5_key.write_text(k1 + "\n", encoding="utf-8")
            os.chmod(s5_key, 0o600)
            s5_st_file = s5_root / "state.json"
            s5_st = _megaui_state(
                **{
                    "deployment.deploy_dir": str(s5_state_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": k2,
                }
            )
            s5_st_file.write_text(
                json.dumps(
                    {
                        "values": s5_st["values"],
                        "provenance": s5_st["provenance"],
                        "value_states": s5_st["value_states"],
                    }
                ),
                encoding="utf-8",
            )
            script_s5 = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; SECURE_TMP_BASE="$TEST_ROOT/bakbase"; mkdir -p -m 700 "$SECURE_TMP_BASE"; '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1"; make_py_runtime; '
                'dl28_snapshot_otp_pre_bak || exit 11; '
                'dl06_run_compose_gen prepare-state "$TEST_ROOT/state.json" "$TEST_ROOT/wiz.yml" --no-probe --otp-meta-out "$TMP_DIR/meta.json" || exit 12; '
                'dl28_record_otp_meta "$TMP_DIR/meta.json" || exit 13; '
                'dl28_restore_otp_pre_bak'
            )
            proc5 = subprocess.run(
                ["bash", "-c", script_s5, "bash", str(DEPLOY), str(s5_root)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc5.returncode, 0, proc5.stdout + proc5.stderr)
            self.assertEqual(s5_key.read_text(encoding="utf-8").strip(), k1)

    def test_dl28_relative_override_recovery_preserves_original_directory_and_rejects_relative_journal(self):
        key_a = _b64url(b"\x61" * 32)
        key_b = _b64url(b"\x62" * 32)
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            priv_dir = (deploy_dir / "secrets" / "p1" / "private").resolve()
            priv_dir.mkdir(parents=True, mode=0o700)
            key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
            key_path.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)

            dir_a = root / "dir_a"
            dir_b = root / "dir_b"
            dir_a.mkdir(mode=0o700)
            dir_b.mkdir(mode=0o700)
            (dir_a / "override.yml").write_text("old-A\n", encoding="utf-8")
            os.chmod(dir_a / "override.yml", 0o600)
            (dir_b / "override.yml").write_text("old-B\n", encoding="utf-8")
            os.chmod(dir_b / "override.yml", 0o600)

            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": key_b,
                }
            )
            orig_cwd = os.getcwd()
            try:
                os.chdir(dir_a)
                with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)):
                    def crash_before_dest(src, dst):
                        if Path(dst).resolve() == (dir_a / "override.yml").resolve():
                            raise SystemExit(99)
                        return real_replace(src, dst)

                    with mock.patch("os.replace", side_effect=crash_before_dest):
                        with self.assertRaises(SystemExit):
                            compose_gen.commit_images(state, Path("override.yml"))

                os.chdir(dir_b)
                self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(priv_dir)]), 0)
            finally:
                os.chdir(orig_cwd)

            self.assertEqual((dir_a / "override.yml").read_text(encoding="utf-8"), "old-A\n")
            self.assertEqual((dir_b / "override.yml").read_text(encoding="utf-8"), "old-B\n")
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_a)
            self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())

            # Ambiguous relative journal entries must be refused before any mutation.
            pending_path = priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
            bad_journal = {
                "version": 1,
                "phase": "committing",
                "key_path": str(key_path),
                "dest_path": "override.yml",
                "dest_ephemeral": False,
                "tmp_key_name": None,
                "tmp_dest_name": None,
                "expected_new_key_sha256": "0" * 64,
                "expected_new_override_sha256": "0" * 64,
                "prior_key_exists": True,
                "prior_key_b64": base64.b64encode((key_a + "\n").encode("utf-8")).decode("ascii"),
                "prior_key_sha256": hashlib.sha256((key_a + "\n").encode("utf-8")).hexdigest(),
                "prior_dest_exists": True,
                "prior_dest_b64": base64.b64encode(b"old-A\n").decode("ascii"),
                "prior_dest_sha256": hashlib.sha256(b"old-A\n").hexdigest(),
            }
            pending_bytes = json.dumps(bad_journal, sort_keys=True).encode("utf-8")
            pending_path.write_bytes(pending_bytes)
            os.chmod(pending_path, 0o600)
            try:
                os.chdir(dir_b)
                with self.assertRaises(schema.ConfigError) as rel_err:
                    compose_gen._cli(["dl28-recover-pending", str(priv_dir)])
                self.assertEqual(rel_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            finally:
                os.chdir(orig_cwd)
            self.assertEqual((dir_b / "override.yml").read_text(encoding="utf-8"), "old-B\n")
            self.assertEqual(pending_path.read_bytes(), pending_bytes)

    def test_dl28_large_prior_override_recovers_and_oversized_rejected_before_swap(self):
        key_a = _b64url(b"\x71" * 32)
        key_b = _b64url(b"\x72" * 32)
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            priv_dir = deploy_dir / "secrets" / "p1" / "private"
            priv_dir.mkdir(parents=True, mode=0o700)
            key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
            key_path.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)

            dest = deploy_dir / "secrets" / "p1" / "override.yml"
            prior_800k = b"#" + (b"x" * 819198) + b"\n"
            self.assertEqual(len(prior_800k), 819200)
            dest.write_bytes(prior_800k)
            os.chmod(dest, 0o600)

            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": key_b,
                }
            )
            with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)):
                def crash_before_dest(src, dst):
                    if Path(dst).resolve() == dest.resolve():
                        raise SystemExit(99)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_before_dest):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(state, dest)

            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_b)
            self.assertTrue((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(priv_dir)]), 0)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_a)
            self.assertEqual(dest.read_bytes(), prior_800k)
            self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())

            # Oversized prior override past bound is rejected before the first swap.
            oversized = b"#" + (b"y" * compose_gen._DL28_MAX_PRIOR_OVERRIDE_BYTES)
            dest.write_bytes(oversized)
            os.chmod(dest, 0o600)
            rc_over, err_over = compose_gen.commit_images(state, dest)
            self.assertEqual(rc_over, 2)
            self.assertEqual(err_over.code, "UNSAFE_CREDENTIAL_FILE")
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_a)
            self.assertEqual(len(dest.read_bytes()), len(oversized))
            self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())

    def test_dl28_prepare_deployment_reselection_does_not_leak_stale_feishu_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)

            # Project s1: storage-only (no Feishu)
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_docker, 0o700)
            s1_compose = root / "s1-compose.yml"
            s1_compose.write_text(
                "name: s1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n",
                encoding="utf-8",
            )
            s1_base = {
                "name": "s1",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
                    "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
                },
            }
            (root / "s1_base.json").write_text(json.dumps(s1_base), encoding="utf-8")

            # Project p1: megaui with saved Feishu enabled + saved megaui-next.env
            p1_compose = root / "p1-compose.yml"
            p1_compose.write_text(
                "name: p1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n"
                "  megaui-next:\n    network_mode: host\n    image: genedna/megaui:latest\n"
                "  megaui-collab:\n    network_mode: host\n    image: genedna/megaui-collab:latest\n"
                "  website-db-init:\n    network_mode: host\n    image: genedna/megaui-db-init:latest\n",
                encoding="utf-8",
            )
            p1_auth = deploy_dir / "secrets" / "p1"
            p1_auth.mkdir(parents=True, mode=0o700)
            p1_base = {
                "name": "p1",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
                    "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"network_mode": "host", "image": "genedna/megaui:latest", "environment": {}},
                    "megaui-collab": {"network_mode": "host", "image": "genedna/megaui-collab:latest", "environment": {}},
                    "website-db-init": {"network_mode": "host", "image": "genedna/megaui-db-init:latest", "environment": {}},
                },
            }
            (root / "p1_base.json").write_text(json.dumps(p1_base), encoding="utf-8")
            p1_saved_doc = json.loads(json.dumps(p1_base))
            p1_saved_doc["services"]["megaui-next"]["environment"] = {
                "AUTH_MODE": "enterprise",
                "AUTH_PROVIDER": "feishu",
            }
            (root / "p1_saved.json").write_text(json.dumps(p1_saved_doc), encoding="utf-8")
            (p1_auth / "deploy-local.compose.yml").write_text(json.dumps(p1_saved_doc), encoding="utf-8")
            os.chmod(p1_auth / "deploy-local.compose.yml", 0o600)
            (p1_auth / "megaui-next.env").write_text("FEISHU_APP_ID=cli_saved\nFEISHU_APP_SECRET=sek_saved\n", encoding="utf-8")
            os.chmod(p1_auth / "megaui-next.env", 0o600)

            env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET", "NO_COLOR",
                )
            }
            env.update({
                "PATH": str(bin_dir) + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(tmp), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(deploy_dir),
            })

            for order in ("sm", "ms"):
                with self.subTest(order=order):
                    first, second = ("s1", "p1") if order == "sm" else ("p1", "s1")
                    script = (
                        'source "$1"; TEST_ROOT="$2"; ORDER="$3"; FIRST="$4"; SECOND="$5"; '
                        'TMP_DIR="$TEST_ROOT/tmp_$ORDER"; mkdir -p "$TMP_DIR"; '
                        'HOST_OS=linux PLATFORM=linux STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" COMPOSE_DIR="$TEST_ROOT"; '
                        'docker() { '
                        '  if [[ "${1:-}" == volume && "${2:-}" == inspect ]]; then return 1; fi; '
                        '  return 0; '
                        '}; '
                        'docker_compose() { '
                        '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                        '    if [[ "$COMPOSE_FILE" == */p1-compose.yml ]]; then '
                        '      if [[ -n "${EXTRA_COMPOSE_FILE:-}" ]]; then cat "$TEST_ROOT/p1_saved.json"; '
                        '      else cat "$TEST_ROOT/p1_base.json"; fi; '
                        '    else cat "$TEST_ROOT/s1_base.json"; fi; '
                        '    return 0; '
                        '  fi; '
                        '  return 0; '
                        '}; '
                        'prepare_deployment "$TEST_ROOT/${FIRST}-compose.yml"; '
                        'prepare_deployment "$TEST_ROOT/${SECOND}-compose.yml"; '
                        'printf "AFTER2 MODE=%s PROJECT=%s FEISHU_ENABLED=%s OVR=%s TEST_ACCOUNT=%s\\n" '
                        '"$MODE" "$PROJECT" "$FEISHU_ENABLED" "${DL28_FEISHU_OVERRIDE:-}" "$TEST_ACCOUNT_ENABLED"; '
                        'dlwb_prepare_override --from-apply-stack --no-probe'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(root), order, first, second],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    dlwb_text = (root / f"tmp_{order}" / "dlwb-override.yml").read_text(encoding="utf-8")
                    if order == "sm":
                        self.assertIn("AFTER2 MODE=megaui PROJECT=p1 FEISHU_ENABLED=1 OVR=true TEST_ACCOUNT=false", proc.stdout)
                        self.assertIn('AUTH_PROVIDER: "feishu"', dlwb_text)
                        self.assertIn('FEISHU_APP_ID: "cli_saved"', dlwb_text)
                    else:
                        self.assertIn("AFTER2 MODE=storage PROJECT=mega2 FEISHU_ENABLED=0 OVR= TEST_ACCOUNT=false", proc.stdout)
                        self.assertNotIn("FEISHU_APP_ID", dlwb_text)
                        self.assertNotIn("AUTH_PROVIDER", dlwb_text)

    def test_dl28_apply_stack_strips_inline_web_secrets_from_persisted_dlwb_override(self):
        self.assertEqual(set(compose_gen._DL28_WEB_SECRET_ENV_KEYS), set(sm.WEB_SECRETS))
        self.assertEqual(set(compose_gen._DL28_SECRET_ENV), set(sm.WEB_SECRETS))
        merge_helper = (
            "import json, pathlib, sys\n"
            "doc = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
            "txt = pathlib.Path(sys.argv[2]).read_text(encoding='utf-8')\n"
            "svc = None\n"
            "in_env = False\n"
            "env_d = dict(((doc.get('services') or {}).get('megaui-next') or {}).get('environment') or {})\n"
            "for ln in txt.splitlines():\n"
            "    s = ln.lstrip(' ')\n"
            "    ind = len(ln) - len(s)\n"
            "    if not s or s.startswith('#'):\n"
            "        continue\n"
            "    if ind == 2 and s.endswith(':'):\n"
            "        svc = s[:-1]\n"
            "        in_env = False\n"
            "        continue\n"
            "    if svc == 'megaui-next' and ind == 4 and s == 'environment:':\n"
            "        in_env = True\n"
            "        continue\n"
            "    if svc == 'megaui-next' and in_env and ind > 4 and ':' in s:\n"
            "        k, v = s.split(':', 1)\n"
            "        v = v.strip()\n"
            "        if v.startswith('\"') and v.endswith('\"'):\n"
            "            v = json.loads(v)\n"
            "        env_d[k.strip()] = v\n"
            "    elif in_env and ind <= 4:\n"
            "        in_env = False\n"
            "doc['services']['megaui-next']['environment'] = env_d\n"
            "print(json.dumps(doc))\n"
        )
        cases = [
            ("smtp_alone", {
                "MEGA2_EMAIL_PROVIDER": "smtp",
                "MEGA2_SMTP_HOST": "smtp.example.com",
                "MEGA2_SMTP_USER": "mailer",
                "MEGA2_SMTP_PASS": "smtp-pass-secret-1",
            }, {"SMTP_PASS": "smtp-pass-secret-1"}, ('SMTP_HOST: "smtp.example.com"',), False),
            ("resend_alone", {
                "MEGA2_EMAIL_PROVIDER": "resend",
                "MEGA2_RESEND_API_KEY": "resend-key-secret-2",
            }, {"RESEND_API_KEY": "resend-key-secret-2"}, ('EMAIL_PROVIDER: "resend"',), False),
            ("google_alone", {
                "MEGA2_GOOGLE_CLIENT_ID": "gid-pub",
                "MEGA2_GOOGLE_CLIENT_SECRET": "gsec-secret-3",
            }, {"GOOGLE_CLIENT_SECRET": "gsec-secret-3"}, ('GOOGLE_CLIENT_ID: "gid-pub"',), False),
            ("github_alone", {
                "MEGA2_GITHUB_CLIENT_ID": "ghid-pub",
                "MEGA2_GITHUB_CLIENT_SECRET": "ghsec-secret-4",
            }, {"GITHUB_CLIENT_SECRET": "ghsec-secret-4"}, ('GITHUB_CLIENT_ID: "ghid-pub"',), False),
            ("ai_alone", {
                "MEGA2_AI_BASE_URL": "https://ai.example.com/v1",
                "MEGA2_AI_MODEL": "gpt-test",
                "MEGA2_AI_API_KEY": "ai-key-secret-5",
            }, {"AI_API_KEY": "ai-key-secret-5"}, ('AI_MODEL: "gpt-test"',), False),
            ("mixed_with_feishu", {
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_pub",
                "FEISHU_APP_SECRET": "sec_pub",
                "MEGA2_SMS_ENABLED": "true",
                "MEGA2_SMS_ACCOUNT_ID": "acct_pub",
                "MEGA2_SMS_AUTH_TOKEN": "sms_pub",
                "MEGA2_EMAIL_PROVIDER": "smtp",
                "MEGA2_SMTP_HOST": "smtp.mixed.example",
                "MEGA2_SMTP_USER": "mixed-user",
                "MEGA2_SMTP_PASS": "smtp-pass-mixed",
                "MEGA2_RESEND_API_KEY": "resend-key-mixed",
                "MEGA2_GOOGLE_CLIENT_ID": "gid-mixed",
                "MEGA2_GOOGLE_CLIENT_SECRET": "gsec-mixed",
                "MEGA2_GITHUB_CLIENT_ID": "ghid-mixed",
                "MEGA2_GITHUB_CLIENT_SECRET": "ghsec-mixed",
                "MEGA2_AI_BASE_URL": "https://ai.mixed.example/v1",
                "MEGA2_AI_MODEL": "gpt-mixed",
                "MEGA2_AI_API_KEY": "ai-key-mixed",
            }, {
                "FEISHU_APP_ID": "cli_pub",
                "FEISHU_APP_SECRET": "sec_pub",
                "SMS_AUTH_TOKEN": "sms_pub",
                "SMTP_PASS": "smtp-pass-mixed",
                "RESEND_API_KEY": "resend-key-mixed",
                "GOOGLE_CLIENT_SECRET": "gsec-mixed",
                "GITHUB_CLIENT_SECRET": "ghsec-mixed",
                "AI_API_KEY": "ai-key-mixed",
            }, ('AUTH_PROVIDER: "feishu"', 'AUTH_MODE: "enterprise"', 'SMTP_HOST: "smtp.mixed.example"', 'AI_MODEL: "gpt-mixed"'), True),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_docker, 0o700)
            (root / "merge_env.py").write_text(merge_helper, encoding="utf-8")
            for case_name, extra_env, expected_secrets, expected_pub_lines, feishu_on in cases:
                with self.subTest(case=case_name):
                    c_root = root / case_name
                    c_root.mkdir(mode=0o700)
                    state_dir = c_root / "state"
                    auth = state_dir / "secrets" / "p1"
                    auth.mkdir(parents=True, mode=0o700)
                    (auth / "private").mkdir(mode=0o700)
                    (c_root / "compose.yml").write_text(
                        "name: p1\n"
                        "services:\n"
                        "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                        "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                        "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                        "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                        "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n"
                        "  megaui-next:\n    network_mode: host\n    image: genedna/megaui:latest\n"
                        "  megaui-collab:\n    network_mode: host\n    image: genedna/megaui-collab:latest\n"
                        "  website-db-init:\n    network_mode: host\n    image: genedna/megaui-db-init:latest\n",
                        encoding="utf-8",
                    )
                    base_services = {
                        "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                        "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                        "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                        "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                        "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                        "megaui-next": {"image": "genedna/megaui:latest", "environment": {}},
                        "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},
                        "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},
                    }
                    (c_root / "base.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")
                    env = {
                        k: v for k, v in os.environ.items()
                        if k not in (
                            "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                            "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                            "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                            "MEGA2_ENTERPRISE_OTP_HMAC_KEY",
                        )
                    }
                    env.update({
                        "PATH": str(bin_dir) + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
                        "TMPDIR": str(tmp), "HOME": str(c_root), "MEGA2_DEPLOY_LANG": "en",
                        "MEGA2_DEPLOY_DIR": str(state_dir),
                    })
                    env.update(extra_env)
                    feishu_ovr = "true" if feishu_on else "false"
                    script = (
                        'source "$1"; TEST_ROOT="$2"; MERGE_PY="$3"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                        'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                        'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 BIND_IP=127.0.0.1 '
                        'STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                        'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                        'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                        'OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                        'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                        'VOLUME_ACTION=keep RECREATE=0 SSH_ENABLED=false ARTIFACTS_ENABLED=false OCI_ENABLED=false '
                        'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                        'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                        f'DL28_FEISHU_OVERRIDE={feishu_ovr}; '
                        'make_py_runtime; '
                        'docker() { return 0; }; '
                        'wait_http() { return 0; }; '
                        'check_health() { return 0; }; '
                        'curl() { printf \'{"paths":{}}\\n\'; return 0; }; '
                        'docker_compose() { '
                        '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                        '    if [[ -f "$TMP_DIR/dlwb-override.yml" ]]; then '
                        '      python3 -I -B "$MERGE_PY" "$TEST_ROOT/base.json" "$TMP_DIR/dlwb-override.yml"; '
                        '    else cat "$TEST_ROOT/base.json"; fi; '
                        '    return 0; '
                        '  fi; '
                        '  return 0; '
                        '}; '
                        'run_builder() { echo unchanged; return 0; }; '
                        'dl06_validate_scope_evidence() { return 0; }; '
                        'dl06_stamp_scope_labels() { :; }; '
                        'dl06_verify_final_labels() { return 0; }; '
                        'dl08_cedar_install_guard() { return 0; }; '
                        + _FAKE_AUTHORITY
                        + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(c_root), str(root / "merge_env.py")],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    log = c_root / "tmp" / "install.log"
                    self.assertEqual(
                        proc.returncode, 0,
                        proc.stdout + proc.stderr + (log.read_text() if proc.returncode and log.is_file() else ""),
                    )
                    pub_dlwb = auth / "dlwb-override.yml"
                    self.assertTrue(pub_dlwb.is_file())
                    self.assertEqual(stat.S_IMODE(pub_dlwb.stat().st_mode), 0o600)
                    pub_text = pub_dlwb.read_text(encoding="utf-8")
                    for exp_line in expected_pub_lines:
                        self.assertIn(exp_line, pub_text)
                    for sec_key in sm.WEB_SECRETS:
                        self.assertNotIn(sec_key, pub_text)
                    for sec_val in expected_secrets.values():
                        self.assertNotIn(sec_val, pub_text)
                    full_ovr_text = (auth / "deploy-local.compose.yml").read_text(encoding="utf-8")
                    for sec_key in sm.WEB_SECRETS:
                        self.assertNotIn(sec_key, full_ovr_text)
                    web_env = sm.read_env(auth / "megaui-next.env")
                    for sec_k, sec_v in expected_secrets.items():
                        self.assertEqual(web_env.get(sec_k), sec_v)
                    if feishu_on:
                        self.assertTrue((auth / "private" / "ENTERPRISE_OTP_HMAC_KEY").is_file())
                        self.assertEqual(
                            web_env.get("ENTERPRISE_OTP_HMAC_KEY"),
                            (auth / "private" / "ENTERPRISE_OTP_HMAC_KEY").read_text(encoding="utf-8").strip(),
                        )

            # Verify full-mode (images_only=0) override stripping and fail-closed on invalid/unreadable input.
            full_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(root / "full_strip"),
                    "megaui.smtp_password": "full-smtp-secret",
                    "ai.api_key": "full-ai-secret",
                }
            )
            full_staged = root / "full_staged.yml"
            full_clean = root / "full_clean.yml"
            rc_full, _ = compose_gen.prepare_dlwb_override(full_state, full_staged, probe_ports=False, images_only=False)
            self.assertEqual(rc_full, 0)
            self.assertIn("SMTP_PASS", full_staged.read_text(encoding="utf-8"))
            self.assertIn("AI_API_KEY", full_staged.read_text(encoding="utf-8"))
            self.assertEqual(compose_gen._cli(["dl28-strip-web-secrets", str(full_staged), str(full_clean)]), 0)
            full_clean_text = full_clean.read_text(encoding="utf-8")
            self.assertNotIn("SMTP_PASS", full_clean_text)
            self.assertNotIn("AI_API_KEY", full_clean_text)
            self.assertNotIn("full-smtp-secret", full_clean_text)
            self.assertNotIn("full-ai-secret", full_clean_text)
            bad_src = root / "bad_override.bin"
            bad_src.write_bytes(b"\xff\xfe\xfd")
            with self.assertRaises(compose_gen.ConfigError):
                compose_gen._cli(["dl28-strip-web-secrets", str(bad_src), str(root / "bad_out.yml")])
            self.assertFalse((root / "bad_out.yml").exists())

    def test_dl28_local_interruption_restores_unpublished_otp_key_and_preserves_traps(self):
        orig_key = "A" * 43
        manual_key = "A" * 42 + "E"
        conc_key = "A" * 42 + "F"
        merge_helper = (
            "import json, pathlib, sys\n"
            "doc = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
            "txt = pathlib.Path(sys.argv[2]).read_text(encoding='utf-8')\n"
            "svc = None\n"
            "in_env = False\n"
            "env_d = dict(((doc.get('services') or {}).get('megaui-next') or {}).get('environment') or {})\n"
            "for ln in txt.splitlines():\n"
            "    s = ln.lstrip(' ')\n"
            "    ind = len(ln) - len(s)\n"
            "    if not s or s.startswith('#'):\n"
            "        continue\n"
            "    if ind == 2 and s.endswith(':'):\n"
            "        svc = s[:-1]\n"
            "        in_env = False\n"
            "        continue\n"
            "    if svc == 'megaui-next' and ind == 4 and s == 'environment:':\n"
            "        in_env = True\n"
            "        continue\n"
            "    if svc == 'megaui-next' and in_env and ind > 4 and ':' in s:\n"
            "        k, v = s.split(':', 1)\n"
            "        v = v.strip()\n"
            "        if v.startswith('\"') and v.endswith('\"'):\n"
            "            v = json.loads(v)\n"
            "        env_d[k.strip()] = v\n"
            "    elif in_env and ind <= 4:\n"
            "        in_env = False\n"
            "doc['services']['megaui-next']['environment'] = env_d\n"
            "print(json.dumps(doc))\n"
        )
        base_compose = (
            "name: p1\n"
            "services:\n"
            "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
            "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
            "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
            "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
            "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n"
            "  megaui-next:\n    network_mode: host\n    image: genedna/megaui:latest\n"
            "  megaui-collab:\n    network_mode: host\n    image: genedna/megaui-collab:latest\n"
            "  website-db-init:\n    network_mode: host\n    image: genedna/megaui-db-init:latest\n"
        )
        base_services = {
            "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
            "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
            "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
            "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
            "mega2": {"image": "genedna/mega2:latest", "environment": {}},
            "megaui-next": {"image": "genedna/megaui:latest", "environment": {}},
            "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},
            "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},
        }
        mixed_env = {
            "FEISHU_ENABLED": "true",
            "FEISHU_APP_ID": "cli_pub",
            "FEISHU_APP_SECRET": "sec_pub",
            "MEGA2_SMS_ENABLED": "true",
            "MEGA2_SMS_ACCOUNT_ID": "acct_pub",
            "MEGA2_SMS_AUTH_TOKEN": "sms_pub",
            "MEGA2_EMAIL_PROVIDER": "smtp",
            "MEGA2_SMTP_HOST": "smtp.mixed.example",
            "MEGA2_SMTP_USER": "mixed-user",
            "MEGA2_SMTP_PASS": "smtp-pass-mixed",
            "MEGA2_RESEND_API_KEY": "resend-key-mixed",
            "MEGA2_GOOGLE_CLIENT_ID": "gid-mixed",
            "MEGA2_GOOGLE_CLIENT_SECRET": "gsec-mixed",
            "MEGA2_GITHUB_CLIENT_ID": "ghid-mixed",
            "MEGA2_GITHUB_CLIENT_SECRET": "ghsec-mixed",
            "MEGA2_AI_BASE_URL": "https://ai.mixed.example/v1",
            "MEGA2_AI_MODEL": "gpt-mixed",
            "MEGA2_AI_API_KEY": "ai-key-mixed",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_docker, 0o700)
            (root / "merge_env.py").write_text(merge_helper, encoding="utf-8")

            c_root = root / "mixed_interrupt"
            c_root.mkdir(mode=0o700)
            state_dir = c_root / "state"
            auth = state_dir / "secrets" / "p1"
            priv = auth / "private"
            priv.mkdir(parents=True, mode=0o700)
            key_path = priv / "ENTERPRISE_OTP_HMAC_KEY"
            key_path.write_text(orig_key + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)
            (c_root / "compose.yml").write_text(base_compose, encoding="utf-8")
            (c_root / "base.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")

            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "DL_FEISHU_OTP_KEY",
                )
            }
            clean_env.update({
                "PATH": str(bin_dir) + os.pathsep + clean_env.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(tmp), "HOME": str(c_root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(state_dir),
            })
            clean_env.update(mixed_env)

            def make_wizard_script(stamp_body, post_runtime_trap=""):
                return (
                    'source "$1"; TEST_ROOT="$2"; MERGE_PY="$3"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                    'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                    'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 BIND_IP=127.0.0.1 '
                    'STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                    'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                    'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                    'OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                    'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                    'VOLUME_ACTION=keep RECREATE=0 SSH_ENABLED=false ARTIFACTS_ENABLED=false OCI_ENABLED=false '
                    'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                    'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                    'DL28_FEISHU_OVERRIDE=true; '
                    'make_py_runtime; '
                    'docker() { return 0; }; '
                    'wait_http() { return 0; }; '
                    'check_health() { return 0; }; '
                    'curl() { printf \'{"paths":{}}\\n\'; return 0; }; '
                    'docker_compose() { '
                    '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                    '    if [[ -f "$TMP_DIR/dlwb-override.yml" ]]; then '
                    '      python3 -I -B "$MERGE_PY" "$TEST_ROOT/base.json" "$TMP_DIR/dlwb-override.yml"; '
                    '    else cat "$TEST_ROOT/base.json"; fi; '
                    '    return 0; '
                    '  fi; '
                    '  return 0; '
                    '}; '
                    'run_builder() { echo unchanged; return 0; }; '
                    'dl06_validate_scope_evidence() { return 0; }; '
                    f'dl06_stamp_scope_labels() {{ {stamp_body} }}; '
                    'dl06_verify_final_labels() { return 0; }; '
                    'dl08_cedar_install_guard() { return 0; }; '
                    f'{post_runtime_trap}'
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )

            # 1) Exit 77 during dl06_stamp_scope_labels after prepare replaced the OTP key.
            env_replace = dict(clean_env)
            env_replace["ENTERPRISE_OTP_HMAC_KEY"] = manual_key
            proc1 = subprocess.run(
                ["bash", "-c", make_wizard_script("exit 77;"), "bash", str(DEPLOY), str(c_root), str(root / "merge_env.py")],
                env=env_replace,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc1.returncode, 77, proc1.stdout + proc1.stderr)
            self.assertEqual(key_path.read_text(encoding="utf-8"), orig_key + "\n")
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
            self.assertFalse((priv / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertFalse((priv / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())
            self.assertFalse((auth / "dlwb-override.yml").exists())

            # 2) Retry without manual input: selects the restored original key, transfers traps cleanly,
            #    and preserves caller's original EXIT trap after disarm.
            proc2 = subprocess.run(
                [
                    "bash",
                    "-c",
                    make_wizard_script(
                        ":;",
                        post_runtime_trap=r'''if declare -F cleanup_tmp >/dev/null; then eval "$(declare -f cleanup_tmp | sed '1s/cleanup_tmp/orig_cleanup_tmp/')"; fi; cleanup_tmp() { echo CALLER_EXIT_OK; if declare -F orig_cleanup_tmp >/dev/null; then orig_cleanup_tmp "$@"; fi; }; trap cleanup_tmp EXIT; ''',
                    )
                    + r'''; [[ "$(trap -p EXIT)" == *cleanup_tmp* && "$(trap -p EXIT)" != *dl07_on_exit_trap* ]]''',
                    "bash",
                    str(DEPLOY),
                    str(c_root),
                    str(root / "merge_env.py"),
                ],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            self.assertIn("CALLER_EXIT_OK", proc2.stdout)
            self.assertEqual(key_path.read_text(encoding="utf-8"), orig_key + "\n")
            self.assertEqual(sm.read_env(auth / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), orig_key)

            # 3) SIGTERM interruption before full backup also restores original key; concurrent key change
            #    before rollback refuses overwrite and reports incomplete restoration.
            sig_root = root / "sig_interrupt"
            sig_root.mkdir(mode=0o700)
            sig_state = sig_root / "state"
            sig_priv = sig_state / "secrets" / "p1" / "private"
            sig_priv.mkdir(parents=True, mode=0o700)
            sig_key = sig_priv / "ENTERPRISE_OTP_HMAC_KEY"
            sig_key.write_text(orig_key + "\n", encoding="utf-8")
            os.chmod(sig_key, 0o600)
            (sig_root / "compose.yml").write_text(base_compose, encoding="utf-8")
            (sig_root / "base.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")
            sig_env = dict(clean_env)
            sig_env.update({"HOME": str(sig_root), "MEGA2_DEPLOY_DIR": str(sig_state), "ENTERPRISE_OTP_HMAC_KEY": manual_key})
            proc_term = subprocess.run(
                ["bash", "-c", make_wizard_script("kill -TERM $$;"), "bash", str(DEPLOY), str(sig_root), str(root / "merge_env.py")],
                env=sig_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc_term.returncode, 143, proc_term.stdout + proc_term.stderr)
            self.assertEqual(sig_key.read_text(encoding="utf-8"), orig_key + "\n")
            self.assertEqual(stat.S_IMODE(sig_key.stat().st_mode), 0o600)

            conc_stamp = (
                f'python3 -I -B -c \'from pathlib import Path; Path("{sig_key}").write_text("{conc_key}\\n", encoding="utf-8")\'; '
                'return 77;'
            )
            proc_inc = subprocess.run(
                ["bash", "-c", make_wizard_script(conc_stamp), "bash", str(DEPLOY), str(sig_root), str(root / "merge_env.py")],
                env=sig_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc_inc.returncode, 0)
            self.assertEqual(sig_key.read_text(encoding="utf-8"), conc_key + "\n")
            self.assertIn("OTP key rollback was incomplete", proc_inc.stderr)

    def test_dl28_wizard_concurrent_commit_images_race_between_verify_commit_finalize_and_wipe(self):
        key_a = _b64url(b"\x01" * 32)
        key_b = _b64url(b"\x02" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_docker, 0o700)
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "NO_COLOR",
                )
            }
            clean_env.update({
                "PATH": str(bin_dir) + os.pathsep + clean_env.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(root),
                "MEGA2_DEPLOY_LANG": "en",
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_race",
                "FEISHU_APP_SECRET": "race-secret-value",
                "ENTERPRISE_OTP_HMAC_KEY": key_a,
            })

            base_services = {
                "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                "megaui-next": {"image": "genedna/megaui:latest", "environment": {}},
                "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},
                "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},
            }
            merge_helper = root / "merge_env.py"
            merge_helper.write_text(
                "import json, pathlib, sys\n"
                "base = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
                "ovr_path = pathlib.Path(sys.argv[2])\n"
                "if ovr_path.is_file():\n"
                "    in_s = False; cur = None; in_env = False\n"
                "    for raw in ovr_path.read_text(encoding='utf-8').splitlines():\n"
                "        if not raw.strip() or raw.lstrip().startswith('#'):\n"
                "            continue\n"
                "        ind = len(raw) - len(raw.lstrip(' '))\n"
                "        ln = raw.strip()\n"
                "        if ind == 0:\n"
                "            in_s = (ln == 'services:'); cur = None; in_env = False\n"
                "        elif in_s and ind == 2 and ln.endswith(':'):\n"
                "            cur = ln[:-1]; in_env = False\n"
                "        elif cur and ind == 4:\n"
                "            in_env = (ln == 'environment:')\n"
                "        elif cur and in_env and ind == 6 and ':' in ln:\n"
                "            k, v = ln.split(':', 1)\n"
                "            val = v.strip()\n"
                "            if val.startswith('\"') and val.endswith('\"'):\n"
                "                val = json.loads(val)\n"
                "            base['services'][cur].setdefault('environment', {})[k.strip()] = val\n"
                "print(json.dumps(base))\n",
                encoding="utf-8",
            )
            rotate_helper = root / "rotate_to_b.py"
            rotate_helper.write_text(
                "import sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from deploy_local.py import compose_gen, options_schema as schema\n"
                "st = schema.load_state(\n"
                "    cli_values={\n"
                "        'deployment.mode': 'megaui',\n"
                "        'deployment.deploy_dir': sys.argv[2],\n"
                "        'deployment.project_name': 'p1',\n"
                "        'megaui.feishu.enabled': True,\n"
                "        'megaui.feishu.app_id': 'cli_race',\n"
                "        'megaui.feishu.app_secret': 'race-secret-value',\n"
                "        'megaui.feishu.otp_hmac_key': sys.argv[3],\n"
                "    },\n"
                "    environ={},\n"
                ")\n"
                "rc, err = compose_gen.commit_images(st, sys.argv[4])\n"
                "assert rc == 0, err\n",
                encoding="utf-8",
            )

            def setup_existing_install(case_dir):
                case_dir.mkdir(mode=0o700)
                state_dir = case_dir / "state"
                auth_dir = state_dir / "secrets" / "p1"
                priv_dir = auth_dir / "private"
                priv_dir.mkdir(parents=True, mode=0o700)
                (case_dir / "compose.yml").write_text(
                    "name: p1\nservices:\n" + "".join(
                        f"  {svc}:\n    image: {spec['image']}\n"
                        for svc, spec in base_services.items()
                    ),
                    encoding="utf-8",
                )
                (case_dir / "base.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")
                init_state = _megaui_state(
                    **{
                        "deployment.deploy_dir": str(state_dir),
                        "deployment.project_name": "p1",
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_race",
                        "megaui.feishu.app_secret": "race-secret-value",
                        "megaui.feishu.otp_hmac_key": key_a,
                    }
                )
                rc_i, err_i = compose_gen.commit_images(init_state, case_dir / "init_ovr.yml")
                self.assertEqual(rc_i, 0, err_i)
                init_model = copy.deepcopy({"name": "p1", "services": base_services})
                init_model["services"]["megaui-next"]["environment"] = {
                    "AUTH_MODE": "enterprise",
                    "AUTH_PROVIDER": "feishu",
                    "FEISHU_APP_ID": "cli_race",
                    "FEISHU_APP_SECRET": "race-secret-value",
                    "ENTERPRISE_OTP_HMAC_KEY": key_a,
                }
                init_env = sm.ensure_project_secrets(auth_dir, mode="megaui")
                sm.write_model(auth_dir, init_model, init_env, {"deployment.mode": "megaui"})
                return state_dir, auth_dir, priv_dir / "ENTERPRISE_OTP_HMAC_KEY"

            def run_apply_case(case_dir, volume_action, hook_point):
                state_dir, auth_dir, key_path = setup_existing_install(case_dir)
                case_env = dict(clean_env)
                case_env.update({"HOME": str(case_dir), "MEGA2_DEPLOY_DIR": str(state_dir)})
                b_dest = case_dir / "concurrent_b.yml"
                rotate_cmd = (
                    f'python3 -I -B "{rotate_helper}" "{ROOT / "scripts"}" '
                    f'"{state_dir}" "{key_b}" "{b_dest}"'
                )
                dc_hook = (
                    f'MERGE_HELPER="{merge_helper}"; '
                    'docker_compose() { '
                    '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                    '    python3 -I -B "$MERGE_HELPER" "$TEST_ROOT/base.json" "${DLWB_OVERRIDE_FILE:-$TMP_DIR/missing}"; return 0; '
                    '  fi; '
                    '  if [[ "${1:-}" == down && "${2:-}" == -v ]]; then '
                    '    : >"$TEST_ROOT/down_v_called"; '
                    '  fi; '
                    '  return 0; '
                    '}; '
                )
                if hook_point == "before_commit_staged":
                    if volume_action == "wipe":
                        gw_hook = f'remove_our_gateway() {{ {rotate_cmd}; return 0; }}; '
                        strip_hook = ""
                    else:
                        gw_hook = 'remove_our_gateway() { return 0; }; '
                        strip_hook = (
                            'eval "orig_$(declare -f dl_credentials)"; '
                            'dl_credentials() { '
                            '  if [[ "${1:-}" == commit-staged && ! -f "$TEST_ROOT/rotated_once" ]]; then '
                            '    : >"$TEST_ROOT/rotated_once"; '
                            f'    {rotate_cmd}; '
                            '  fi; '
                            '  orig_dl_credentials "$@"; '
                            '}; '
                        )
                else:
                    gw_hook = 'remove_our_gateway() { return 0; }; '
                    strip_hook = (
                        'eval "orig_$(declare -f dl06_run_compose_gen)"; '
                        'dl06_run_compose_gen() { '
                        '  orig_dl06_run_compose_gen "$@"; local rc=$?; '
                        '  if [[ "${1:-}" == dl28-strip-web-secrets && "$rc" == 0 ]]; then '
                        f'    {rotate_cmd}; '
                        '  fi; '
                        '  return "$rc"; '
                        '}; '
                    )
                wiz_script = (
                    'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                    'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                    'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 '
                    'STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                    'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                    'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                    'OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                    'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                    f'VOLUME_ACTION={volume_action} RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                    'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                    'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                    'DEPLOY_PULL_POLICY=always DL28_FEISHU_OVERRIDE=true; '
                    'make_py_runtime; '
                    'docker() { return 0; }; '
                    + dc_hook +
                    'run_builder() { echo unchanged; return 0; }; '
                    'dl06_validate_scope_evidence() { return 0; }; '
                    'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                    'dl06_verify_final_labels() { return 0; }; '
                    'dl08_cedar_install_guard() { return 0; }; '
                    + gw_hook + strip_hook + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )
                proc = subprocess.run(
                    ["bash", "-c", wiz_script, "bash", str(DEPLOY), str(case_dir), str(merge_helper)],
                    env=case_env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                return proc, auth_dir, key_path

            # 1) keep run: race between second verify-staged and commit-staged refuses cleanly and keeps B.
            proc_keep_commit, auth1, key1 = run_apply_case(root / "keep_before_commit", "keep", "before_commit_staged")
            self.assertNotEqual(proc_keep_commit.returncode, 0)
            self.assertIn("OTP_GENERATION_MISMATCH", proc_keep_commit.stderr)
            self.assertEqual(key1.read_text(encoding="utf-8").strip(), key_b)
            self.assertEqual(sm.read_env(auth1 / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), key_a)
            self.assertIs(sm._read_generation(auth1).get("complete"), True)

            # 2) keep run: race between commit-staged --pending and finalize-staged refuses at finalize, rolls back env, keeps B.
            proc_keep_fin, auth2, key2 = run_apply_case(root / "keep_before_finalize", "keep", "between_commit_and_finalize")
            self.assertNotEqual(proc_keep_fin.returncode, 0)
            self.assertIn("OTP_GENERATION_MISMATCH", proc_keep_fin.stderr)
            self.assertEqual(key2.read_text(encoding="utf-8").strip(), key_b)
            self.assertIs(sm._read_generation(auth2).get("complete"), True)
            self.assertEqual(sm.read_env(auth2 / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), key_a)

            # 3) wipe run: race after second verify-staged aborts BEFORE destructive docker compose down -v and keeps B.
            wipe_dir = root / "wipe_before_down_v"
            proc_wipe, auth3, key3 = run_apply_case(wipe_dir, "wipe", "before_commit_staged")
            self.assertNotEqual(proc_wipe.returncode, 0)
            self.assertIn("OTP_GENERATION_MISMATCH", proc_wipe.stderr)
            self.assertFalse((wipe_dir / "down_v_called").exists())
            self.assertEqual(key3.read_text(encoding="utf-8").strip(), key_b)
            self.assertEqual(sm.read_env(auth3 / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), key_a)

            # 4) Serialization: finalize_staged holds OTP lock across verification + _mark_generation_complete,
            # blocking concurrent commit_images(B) until finalization completes.
            ser_dir = root / "serialize_finalize"
            ser_state_dir, ser_auth, ser_key = setup_existing_install(ser_dir)
            ser_final = ser_dir / "final.json"
            ser_final_doc = copy.deepcopy({"name": "p1", "services": base_services})
            ser_final_doc["services"]["megaui-next"]["environment"] = {
                "AUTH_MODE": "enterprise",
                "AUTH_PROVIDER": "feishu",
                "FEISHU_APP_ID": "cli_race",
                "FEISHU_APP_SECRET": "race-secret-value",
                "ENTERPRISE_OTP_HMAC_KEY": key_a,
            }
            ser_final.write_text(json.dumps(ser_final_doc), encoding="utf-8")
            ser_staged_compose = ser_dir / "staged.yml"
            ser_stage_dir = ser_dir / "stage"
            ser_args = [
                str(ser_auth), "megaui", "postgres:5432", "keep", "", "", str(ser_final),
                str(ser_staged_compose), str(ser_stage_dir),
            ]
            with mock.patch.object(sm, "inspect_volumes", return_value=False):
                sm.stage_candidate(ser_args)
                sm.verify_staged(ser_args)
                sm.commit_staged([*ser_args, "--pending"])
            self.assertIs(sm._read_generation(ser_auth).get("complete"), False)

            events = []
            fin_in_mark = threading.Event()
            b_started = threading.Event()
            b_result = {}
            real_mark = sm._mark_generation_complete

            def pause_mark(p_root):
                if Path(p_root) == ser_auth:
                    events.append("fin_in_mark")
                    fin_in_mark.set()
                    b_started.wait(timeout=5.0)
                    threading.Event().wait(0.15)
                res = real_mark(p_root)
                if Path(p_root) == ser_auth:
                    events.append("fin_marked")
                return res

            def run_b():
                b_state = _megaui_state(
                    **{
                        "deployment.deploy_dir": str(ser_state_dir),
                        "deployment.project_name": "p1",
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_race",
                        "megaui.feishu.app_secret": "race-secret-value",
                        "megaui.feishu.otp_hmac_key": key_b,
                    }
                )
                b_started.set()
                events.append("b_start")
                rc_b, err_b = compose_gen.commit_images(b_state, ser_dir / "ser_b.yml")
                events.append("b_done")
                b_result["rc"] = rc_b
                b_result["err"] = err_b

            t_b = threading.Thread(target=run_b)
            with mock.patch.object(sm, "_mark_generation_complete", side_effect=pause_mark):
                def waiter():
                    self.assertTrue(fin_in_mark.wait(timeout=5.0))
                    t_b.start()

                t_w = threading.Thread(target=waiter)
                t_w.start()
                try:
                    sm.finalize_staged([str(ser_auth), "megaui", str(ser_auth / "deploy-local.compose.yml"), "postgres:5432"])
                    events.append("fin_exit")
                finally:
                    t_w.join(timeout=5.0)
                    t_b.join(timeout=15.0)

            self.assertEqual(b_result.get("rc"), 0, b_result.get("err"))
            self.assertLess(events.index("fin_exit"), events.index("b_done"))
            self.assertIs(sm._read_generation(ser_auth).get("complete"), True)
            self.assertEqual(ser_key.read_text(encoding="utf-8").strip(), key_b)

    def test_dl28_wizard_concurrent_writer_between_snapshot_and_prepare_never_overwritten(self):
        key_a = _b64url(b"\x81" * 32)
        key_b = _b64url(b"\x82" * 32)
        key_c = _b64url(b"\x8c" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "NO_COLOR",
                )
            }
            env.update({
                "TMPDIR": str(tmp),
                "HOME": str(root),
                "MEGA2_DEPLOY_LANG": "en",
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_x",
                "FEISHU_APP_SECRET": "s3cret-value",
            })

            for scenario, has_prior_a, manual_c in (
                ("prior_a_generated", True, ""),
                ("prior_absent_generated", False, ""),
                ("prior_a_manual_c", True, key_c),
                ("prior_absent_manual_c", False, key_c),
            ):
                with self.subTest(scenario=scenario):
                    s_root = root / scenario
                    state_dir = s_root / "state"
                    auth = state_dir / "secrets" / "p1"
                    priv_dir = auth / "private"
                    priv_dir.mkdir(parents=True, mode=0o700)
                    key_file = compose_gen.dl28_otp_key_path(auth)
                    if has_prior_a:
                        key_file.write_text(key_a + "\n", encoding="utf-8")
                        os.chmod(key_file, 0o600)
                    (s_root / "compose.yml").write_text(
                        "name: p1\nservices:\n  mega2:\n    image: genedna/mega2:latest\n"
                        "  megaui-next:\n    image: genedna/megaui:latest\n",
                        encoding="utf-8",
                    )
                    tmp_dir = s_root / "tmp"
                    tmp_dir.mkdir(mode=0o700)
                    sentinel_dest = tmp_dir / "dlwb-override.yml"
                    sentinel_dest.write_text("sentinel-unchanged\n", encoding="utf-8")
                    os.chmod(sentinel_dest, 0o600)
                    b_dest = s_root / "b.yml"
                    case_env = dict(env)
                    if manual_c:
                        case_env["MEGA2_ENTERPRISE_OTP_HMAC_KEY"] = manual_c
                    script = (
                        'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                        'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                        'SECURE_TMP_BASE="$TEST_ROOT/bakbase"; mkdir -p -m 700 "$SECURE_TMP_BASE"; '
                        'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 BIND_IP=127.0.0.1 '
                        'STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                        'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                        'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                        'OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                        'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                        'VOLUME_ACTION=keep RECREATE=0 SSH_ENABLED=false ARTIFACTS_ENABLED=false OCI_ENABLED=false '
                        'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                        'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                        'DEPLOY_PULL_POLICY=always DL28_FEISHU_OVERRIDE=true; '
                        'make_py_runtime; '
                        'dl28_snapshot_otp_pre_bak || exit 11; '
                        'python3 -I -B -c "import sys; sys.path.insert(0, sys.argv[1]); '
                        'from deploy_local.py import compose_gen, options_schema as s; '
                        'st=s.load_state(cli_values={\'deployment.mode\':\'megaui\',\'deployment.deploy_dir\':sys.argv[2],\'deployment.project_name\':\'p1\',\'megaui.feishu.enabled\':True,\'megaui.feishu.app_id\':\'cli_x\',\'megaui.feishu.app_secret\':\'s3cret\',\'megaui.feishu.otp_hmac_key\':sys.argv[3]},environ={}); '
                        'rc,_=compose_gen.commit_images(st, sys.argv[4]); assert rc==0" "$3" "$TEST_ROOT/state" "$4" "$5"; '
                        'prep_rc=0; DL_ACCESS=local dlwb_prepare_override --from-apply-stack --no-probe || prep_rc=$?; '
                        'printf "PREP_RC=%s\\n" "$prep_rc"; '
                        'printf "POST_ARMED=%s\\n" "${DL28_OTP_POST_ARMED:-0}"; '
                        'dl28_restore_otp_pre_bak'
                    )
                    proc = subprocess.run(
                        [
                            "bash", "-c", script, "bash", str(DEPLOY), str(s_root),
                            str(ROOT / "scripts"), key_b, str(b_dest),
                        ],
                        env=case_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
                    self.assertIn("PREP_RC=2", proc.stdout)
                    self.assertIn("OTP_GENERATION_MISMATCH", proc.stderr)
                    self.assertIn("POST_ARMED=0", proc.stdout)
                    self.assertEqual(sentinel_dest.read_text(encoding="utf-8"), "sentinel-unchanged\n")
                    self.assertFalse((tmp_dir / "dl28-otp-meta.json").exists())
                    self.assertEqual(key_file.read_text(encoding="utf-8").strip(), key_b)

    def test_dl28_disabled_commit_recovers_pending_under_lock_before_writing_dest(self):
        initial_key = _b64url(b"\x83" * 32)
        replacement_key = _b64url(b"\x84" * 32)
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for with_meta in (False, True):
                with self.subTest(with_meta=with_meta):
                    deploy_dir = root / f"case_{with_meta}"
                    priv_dir = deploy_dir / "secrets" / "mega2" / "private"
                    priv_dir.mkdir(mode=0o700, parents=True)
                    key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                    key_path.write_text(initial_key + "\n", encoding="utf-8")
                    os.chmod(key_path, 0o600)
                    dest = deploy_dir / "override.yml"
                    dest.write_text("old-override\n", encoding="utf-8")
                    os.chmod(dest, 0o600)

                    enabled_state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(deploy_dir),
                            "megaui.feishu.enabled": True,
                            "megaui.feishu.app_id": "cli_x",
                            "megaui.feishu.app_secret": "s3cret-value",
                            "megaui.feishu.otp_hmac_key": replacement_key,
                        }
                    )
                    with mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)):
                        def crash_before_dest(src, dst):
                            if Path(dst).resolve() == dest.resolve():
                                raise SystemExit(99)
                            return real_replace(src, dst)

                        with mock.patch("os.replace", side_effect=crash_before_dest):
                            with self.assertRaises(SystemExit):
                                compose_gen.commit_images(enabled_state, dest)

                    self.assertTrue((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                    self.assertEqual(key_path.read_text(encoding="utf-8").strip(), replacement_key)

                    disabled_state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(deploy_dir),
                            "megaui.feishu.enabled": False,
                        }
                    )
                    meta_out = (deploy_dir / "meta.json") if with_meta else None
                    rc, info = compose_gen._dl28_commit_rendered(disabled_state, dest, otp_meta_out=meta_out)
                    self.assertEqual(rc, 0, info)
                    disabled_text = dest.read_text(encoding="utf-8")
                    self.assertNotIn("FEISHU_APP_ID", disabled_text)
                    self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                    self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())
                    self.assertEqual(key_path.read_text(encoding="utf-8").strip(), initial_key)
                    if with_meta:
                        meta = json.loads(meta_out.read_text(encoding="utf-8"))
                        self.assertFalse(meta["key_changed"])

                    self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(priv_dir)]), 0)
                    self.assertEqual(dest.read_text(encoding="utf-8"), disabled_text)

    def test_dl28_journal_rename_followed_by_dir_fsync_failure_preserves_backup_and_recovers(self):
        initial_key = _b64url(b"\x85" * 32)
        replacement_key = _b64url(b"\x86" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            priv_dir = deploy_dir / "secrets" / "mega2" / "private"
            priv_dir.mkdir(mode=0o700, parents=True)
            key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
            key_path.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)
            dest = deploy_dir / "override.yml"
            dest.write_text("old\n", encoding="utf-8")
            os.chmod(dest, 0o600)

            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            real_fsync_dir = compose_gen._dl28_fsync_dir
            faulted = [False]
            pending_path = priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
            bak_path = priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME

            def fail_after_journal_rename(directory):
                if (
                    not faulted[0]
                    and Path(directory).resolve() == priv_dir.resolve()
                    and pending_path.exists()
                    and key_path.read_text(encoding="utf-8").strip() == initial_key
                ):
                    faulted[0] = True
                    raise OSError("simulated dir fsync failure after journal rename")
                return real_fsync_dir(directory)

            with mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=fail_after_journal_rename):
                with self.assertRaises(OSError):
                    compose_gen.commit_images(state, dest)

            self.assertTrue(faulted[0])
            self.assertTrue(pending_path.exists())
            self.assertTrue(bak_path.exists())
            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(priv_dir)]), 0)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), initial_key)
            self.assertEqual(dest.read_text(encoding="utf-8"), "old\n")
            self.assertFalse(pending_path.exists())
            self.assertFalse(bak_path.exists())

    def test_dl28_otp_meta_out_failure_and_crash_roll_back_both_existing_and_absent_key(self):
        key_a = _b64url(b"\x87" * 32)
        key_b = _b64url(b"\x88" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for prior_exists in (True, False):
                with self.subTest(prior_exists=prior_exists, mode="meta_is_dir"):
                    deploy_dir = root / f"dir_{prior_exists}"
                    priv_dir = deploy_dir / "secrets" / "mega2" / "private"
                    priv_dir.mkdir(mode=0o700, parents=True)
                    key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                    if prior_exists:
                        key_path.write_text(key_a + "\n", encoding="utf-8")
                        os.chmod(key_path, 0o600)
                    dest = deploy_dir / "override.yml"
                    dest.write_text("old-override\n", encoding="utf-8")
                    os.chmod(dest, 0o600)
                    meta_dir = deploy_dir / "meta_as_dir"
                    meta_dir.mkdir(mode=0o700)
                    state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(deploy_dir),
                            "megaui.feishu.enabled": True,
                            "megaui.feishu.app_id": "cli_x",
                            "megaui.feishu.app_secret": "s3cret-value",
                            "megaui.feishu.otp_hmac_key": key_b,
                        }
                    )
                    with self.assertRaises(OSError):
                        compose_gen.prepare_dlwb_override(
                            state, dest, probe_ports=False, otp_meta_out=meta_dir
                        )
                    self.assertEqual(dest.read_text(encoding="utf-8"), "old-override\n")
                    if prior_exists:
                        self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_a)
                    else:
                        self.assertFalse(key_path.exists())
                    self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                    self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())

                with self.subTest(prior_exists=prior_exists, mode="crash_during_meta"):
                    deploy_dir = root / f"crash_{prior_exists}"
                    priv_dir = deploy_dir / "secrets" / "mega2" / "private"
                    priv_dir.mkdir(mode=0o700, parents=True)
                    key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                    if prior_exists:
                        key_path.write_text(key_a + "\n", encoding="utf-8")
                        os.chmod(key_path, 0o600)
                    dest = deploy_dir / "override.yml"
                    dest.write_text("old-override\n", encoding="utf-8")
                    os.chmod(dest, 0o600)
                    meta_file = deploy_dir / "meta.json"
                    state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(deploy_dir),
                            "megaui.feishu.enabled": True,
                            "megaui.feishu.app_id": "cli_x",
                            "megaui.feishu.app_secret": "s3cret-value",
                            "megaui.feishu.otp_hmac_key": key_b,
                        }
                    )
                    # Simulate hard crash during _dl28_write_otp_meta (no in-process rollback runs).
                    real_write_atomic = compose_gen._dl28_write_bytes_atomic
                    meta_entered = [False]

                    def enter_meta_and_crash(*args, **kwargs):
                        meta_entered[0] = True
                        raise SystemExit(97)

                    def crash_without_rollback(target, *args, **kwargs):
                        if meta_entered[0] and Path(target).resolve() == (priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).resolve():
                            raise SystemExit(97)
                        return real_write_atomic(target, *args, **kwargs)

                    with (
                        mock.patch.object(compose_gen, "_dl28_write_otp_meta", side_effect=enter_meta_and_crash),
                        mock.patch.object(compose_gen, "_dl28_write_bytes_atomic", side_effect=crash_without_rollback),
                    ):
                        with self.assertRaises(SystemExit):
                            compose_gen.prepare_dlwb_override(
                                state, dest, probe_ports=False, otp_meta_out=meta_file
                            )
                    self.assertTrue((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                    self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_b)
                    self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(priv_dir)]), 0)
                    self.assertEqual(dest.read_text(encoding="utf-8"), "old-override\n")
                    if prior_exists:
                        self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_a)
                    else:
                        self.assertFalse(key_path.exists())
                    self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                    self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())

    def test_dl28_rejects_path_collisions_before_staging(self):
        key_a = _b64url(b"\x89" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            authority = deploy_dir / "secrets" / "mega2"
            key_path = compose_gen.dl28_otp_key_path(authority)
            key_path.parent.mkdir(parents=True, mode=0o700)
            key_path.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)
            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            for bad_dest in (
                key_path,
                key_path.parent / ".otp-key.lock",
                key_path.parent / compose_gen._DL28_PENDING_COMMIT_NAME,
                key_path.parent / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME,
            ):
                rc, err = compose_gen.commit_images(state, bad_dest)
                self.assertEqual(rc, 2)
                self.assertEqual(err.code, "UNSAFE_CREDENTIAL_FILE")
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_a)

            valid_dest = deploy_dir / "override.yml"
            for bad_meta in (valid_dest, key_path, key_path.parent / ".otp-key.lock"):
                rc, info = compose_gen.prepare_dlwb_override(
                    state, valid_dest, probe_ports=False, otp_meta_out=bad_meta
                )
                self.assertEqual(rc, 2)
                self.assertEqual(info["error"].code, "UNSAFE_CREDENTIAL_FILE")
                self.assertFalse(valid_dest.exists())

            # Project-level install.lock and publication control files must also be reserved for both
            # override destination and otp_meta_out (Codex R73 P1-3).
            lock_path = authority / "install.lock"
            with sm._install_lock(authority, create=True):
                lock_ino = lock_path.stat().st_ino
                lock_bytes = lock_path.read_bytes()
                rc_lock_dest, err_lock_dest = compose_gen.commit_images(state, lock_path)
                self.assertEqual(rc_lock_dest, 2)
                self.assertEqual(err_lock_dest.code, "UNSAFE_CREDENTIAL_FILE")
                self.assertEqual(lock_path.stat().st_ino, lock_ino)
                self.assertEqual(lock_path.read_bytes(), lock_bytes)

                rc_lock_meta, info_lock_meta = compose_gen.prepare_dlwb_override(
                    state, valid_dest, probe_ports=False, otp_meta_out=lock_path
                )
                self.assertEqual(rc_lock_meta, 2)
                self.assertEqual(info_lock_meta["error"].code, "UNSAFE_CREDENTIAL_FILE")
                self.assertFalse(valid_dest.exists())
                self.assertEqual(lock_path.stat().st_ino, lock_ino)
                self.assertEqual(lock_path.read_bytes(), lock_bytes)

                # A second process/thread still cannot acquire install.lock while the first holds it.
                with self.assertRaises(BlockingIOError):
                    with sm._install_lock(authority, create=False, non_blocking=True):
                        pass

            for ctrl_name in (sm.PUBLISH_TX, sm.GENERATION_FILE, sm.PUBLISH_COMPOSE_SNAP):
                ctrl_path = authority / ctrl_name
                rc_cd, err_cd = compose_gen.commit_images(state, ctrl_path)
                self.assertEqual(rc_cd, 2)
                self.assertEqual(err_cd.code, "UNSAFE_CREDENTIAL_FILE")
                rc_cm, info_cm = compose_gen.prepare_dlwb_override(
                    state, valid_dest, probe_ports=False, otp_meta_out=ctrl_path
                )
                self.assertEqual(rc_cm, 2)
                self.assertEqual(info_cm["error"].code, "UNSAFE_CREDENTIAL_FILE")
                self.assertFalse(valid_dest.exists())

            # Managed service env files and live Compose output must be reserved for both
            # override destination and otp_meta_out before staging (Codex R74 P2).
            managed_targets = (
                (authority / "megaui-next.env", b"FEISHU_APP_ID=fixture\n"),
                (authority / "mega2.env", b"MEGA_ADMIN=fixture\n"),
                (authority / "deploy-local.compose.yml", b"services:\n  mega2: {}\n"),
            )
            for target_path, target_bytes in managed_targets:
                target_path.write_bytes(target_bytes)
                os.chmod(target_path, 0o600)
                rc_td, err_td = compose_gen.commit_images(state, target_path)
                self.assertEqual(rc_td, 2)
                self.assertEqual(err_td.code, "UNSAFE_CREDENTIAL_FILE")
                self.assertEqual(target_path.read_bytes(), target_bytes)
                self.assertEqual(stat.S_IMODE(target_path.lstat().st_mode), 0o600)

                rc_tpd, info_tpd = compose_gen.prepare_dlwb_override(
                    state, target_path, probe_ports=False
                )
                self.assertEqual(rc_tpd, 2)
                self.assertEqual(info_tpd["error"].code, "UNSAFE_CREDENTIAL_FILE")
                self.assertEqual(target_path.read_bytes(), target_bytes)
                self.assertEqual(stat.S_IMODE(target_path.lstat().st_mode), 0o600)

                rc_tm, info_tm = compose_gen.prepare_dlwb_override(
                    state, valid_dest, probe_ports=False, otp_meta_out=target_path
                )
                self.assertEqual(rc_tm, 2)
                self.assertEqual(info_tm["error"].code, "UNSAFE_CREDENTIAL_FILE")
                self.assertEqual(target_path.read_bytes(), target_bytes)
                self.assertEqual(stat.S_IMODE(target_path.lstat().st_mode), 0o600)
                self.assertFalse(valid_dest.exists())

            absent_env = authority / "postgres.env"
            self.assertFalse(absent_env.exists())
            rc_ad, info_ad = compose_gen.prepare_dlwb_override(state, absent_env, probe_ports=False)
            self.assertEqual(rc_ad, 2)
            self.assertEqual(info_ad["error"].code, "UNSAFE_CREDENTIAL_FILE")
            self.assertFalse(absent_env.exists())
            rc_am, info_am = compose_gen.prepare_dlwb_override(
                state, valid_dest, probe_ports=False, otp_meta_out=absent_env
            )
            self.assertEqual(rc_am, 2)
            self.assertEqual(info_am["error"].code, "UNSAFE_CREDENTIAL_FILE")
            self.assertFalse(absent_env.exists())
            self.assertFalse(valid_dest.exists())

            # Protected root Compose filenames and checkout paths must be rejected for otp_meta_out
            # before creating directories or staging outputs, with Feishu both enabled and disabled.
            for feishu_on in (True, False):
                case_dir = root / f"immutable_meta_{feishu_on}"
                case_dir.mkdir(mode=0o700)
                case_deploy = case_dir / "deploy"
                case_deploy.mkdir(mode=0o700)
                case_state_kw = {
                    "deployment.deploy_dir": str(case_deploy),
                    "megaui.feishu.enabled": feishu_on,
                }
                if feishu_on:
                    case_state_kw.update({"megaui.feishu.app_id": "cli_x", "megaui.feishu.app_secret": "s3cret-value"})
                case_state = _megaui_state(**case_state_kw)
                case_dest = case_dir / "staged_parent" / "override.yml"
                bad_root_meta = case_deploy / "linux-megaui-compose.yml"
                sentinel = b"SENTINEL_ROOT_COMPOSE_DO_NOT_TOUCH\n"
                bad_root_meta.write_bytes(sentinel)
                os.chmod(bad_root_meta, 0o600)
                rc_r, info_r = compose_gen.prepare_dlwb_override(
                    case_state, case_dest, probe_ports=False, otp_meta_out=bad_root_meta
                )
                self.assertEqual(rc_r, 2)
                self.assertEqual(info_r["error"].code, "ROOT_COMPOSE_IMMUTABLE")
                self.assertEqual(bad_root_meta.read_bytes(), sentinel)
                self.assertFalse(case_dest.parent.exists())
                self.assertFalse((case_deploy / "secrets").exists())

                checkout_nonexistent_meta = ROOT / "scripts" / f"dl28-nonexistent-meta-{feishu_on}.json"
                self.assertFalse(checkout_nonexistent_meta.exists())
                rc_c1, info_c1 = compose_gen.prepare_dlwb_override(
                    case_state, case_dest, probe_ports=False, otp_meta_out=checkout_nonexistent_meta
                )
                self.assertEqual(rc_c1, 2)
                self.assertEqual(info_c1["error"].code, "ROOT_COMPOSE_IMMUTABLE")
                self.assertFalse(checkout_nonexistent_meta.exists())
                self.assertFalse(case_dest.parent.exists())

                fake_checkout = case_dir / "fake_checkout"
                (fake_checkout / "sub").mkdir(parents=True, mode=0o700)
                (fake_checkout / compose_gen.ROOT_COMPOSE_NAMES[0]).write_bytes(b"root: 1\n")
                fake_meta = fake_checkout / "sub" / "meta.json"
                fake_meta.write_bytes(sentinel)
                with mock.patch.object(compose_gen, "_detect_repo_root", return_value=fake_checkout):
                    rc_c2, info_c2 = compose_gen.prepare_dlwb_override(
                        case_state, case_dest, probe_ports=False, otp_meta_out=fake_meta
                    )
                self.assertEqual(rc_c2, 2)
                self.assertEqual(info_c2["error"].code, "ROOT_COMPOSE_IMMUTABLE")
                self.assertEqual(fake_meta.read_bytes(), sentinel)
                self.assertFalse(case_dest.parent.exists())
                self.assertFalse((case_deploy / "secrets").exists())

    def test_dl28_feishu_credential_shape_rejected_when_enabled(self):
        for field, bad_val in (
            ("megaui.feishu.app_id", " cli_x "),
            ("megaui.feishu.app_id", "cli x"),
            ("megaui.feishu.app_id", "cli\tx"),
            ("megaui.feishu.app_id", "a" * 257),
            ("megaui.feishu.app_secret", " s3cret "),
            ("megaui.feishu.app_secret", "s3c ret"),
            ("megaui.feishu.app_secret", "s" * 257),
        ):
            with self.subTest(field=field, length=len(bad_val)):
                cli = {
                    "deployment.mode": "megaui",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_ok",
                    "megaui.feishu.app_secret": "sec_ok",
                }
                cli[field] = bad_val
                with self.assertRaises(schema.ConfigError) as ctx:
                    schema.load_state(cli_values=cli, environ={})
                if "\t" in bad_val:
                    self.assertEqual(ctx.exception.code, "CONTROL_CHARACTER")
                else:
                    self.assertEqual(ctx.exception.code, "INVALID_VALUE")
                    self.assertEqual(ctx.exception.key, field)

                direct_state = schema.load_state(
                    cli_values={
                        "deployment.mode": "megaui",
                        "megaui.feishu.enabled": True,
                        "megaui.feishu.app_id": "cli_ok",
                        "megaui.feishu.app_secret": "sec_ok",
                    },
                    environ={},
                )
                direct_state["values"][field] = bad_val
                with self.assertRaises(schema.ConfigError) as direct_ctx:
                    schema.derive_values(direct_state, environ={})
                self.assertEqual(direct_ctx.exception.code, "INVALID_VALUE")
                self.assertEqual(direct_ctx.exception.key, field)

        # When Feishu is disabled, non-control padded values are not rejected by Feishu validation.
        disabled_state = schema.load_state(
            cli_values={
                "deployment.mode": "megaui",
                "megaui.feishu.enabled": False,
                "megaui.feishu.app_id": " cli_x ",
                "megaui.feishu.app_secret": " s3cret ",
            },
            environ={},
        )
        self.assertFalse(disabled_state["values"]["megaui.feishu.enabled"])

    def test_dl28_pre_dl28_compose_otp_key_adopted_across_keep_and_wipe_and_invalid_rejected(self):
        key_k0 = _b64url(b"\x91" * 32)
        merge_helper = (
            "import json, pathlib, sys\n"
            "doc = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
            "txt = pathlib.Path(sys.argv[2]).read_text(encoding='utf-8')\n"
            "svc = None\n"
            "in_env = False\n"
            "env_d = dict(((doc.get('services') or {}).get('megaui-next') or {}).get('environment') or {})\n"
            "for ln in txt.splitlines():\n"
            "    s = ln.lstrip(' ')\n"
            "    ind = len(ln) - len(s)\n"
            "    if not s or s.startswith('#'):\n"
            "        continue\n"
            "    if ind == 2 and s.endswith(':'):\n"
            "        svc = s[:-1]\n"
            "        in_env = False\n"
            "        continue\n"
            "    if svc == 'megaui-next' and ind == 4 and s == 'environment:':\n"
            "        in_env = True\n"
            "        continue\n"
            "    if svc == 'megaui-next' and in_env and ind > 4 and ':' in s:\n"
            "        k, v = s.split(':', 1)\n"
            "        v = v.strip()\n"
            "        if v.startswith('\"') and v.endswith('\"'):\n"
            "            v = json.loads(v)\n"
            "        env_d[k.strip()] = v\n"
            "    elif in_env and ind <= 4:\n"
            "        in_env = False\n"
            "doc['services']['megaui-next']['environment'] = env_d\n"
            "print(json.dumps(doc))\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_docker, 0o700)
            (root / "merge_env.py").write_text(merge_helper, encoding="utf-8")
            state_dir = root / "state"
            auth = state_dir / "secrets" / "p1"
            auth.mkdir(parents=True, mode=0o700)
            (root / "compose.yml").write_text(
                "name: p1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n"
                "  megaui-next:\n    network_mode: host\n    image: genedna/megaui:latest\n"
                "    environment:\n"
                '      AUTH_MODE: "enterprise"\n'
                '      AUTH_PROVIDER: "feishu"\n'
                '      FEISHU_APP_ID: "cli_legacy"\n'
                '      FEISHU_APP_SECRET: "sec_legacy"\n'
                f'      ENTERPRISE_OTP_HMAC_KEY: "{key_k0}"\n'
                "  megaui-collab:\n    network_mode: host\n    image: genedna/megaui-collab:latest\n"
                "  website-db-init:\n    network_mode: host\n    image: genedna/megaui-db-init:latest\n",
                encoding="utf-8",
            )
            base_services = {
                "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                "megaui-next": {
                    "image": "genedna/megaui:latest",
                    "environment": {
                        "AUTH_MODE": "enterprise",
                        "AUTH_PROVIDER": "feishu",
                        "FEISHU_APP_ID": "cli_legacy",
                        "FEISHU_APP_SECRET": "sec_legacy",
                        "ENTERPRISE_OTP_HMAC_KEY": key_k0,
                    },
                },
                "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},
                "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},
            }
            (root / "base.json").write_text(json.dumps({"name": "p1", "services": base_services}), encoding="utf-8")
            env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY",
                )
            }
            env.update({
                "PATH": str(bin_dir) + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(tmp), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(state_dir),
            })

            def run_action(vol_action, tag):
                script = (
                    'source "$1"; TEST_ROOT="$2"; MERGE_PY="$3"; TMP_DIR="$TEST_ROOT/tmp_' + tag + '"; mkdir -p "$TMP_DIR"; '
                    'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                    'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 DL_PROJECT=p1 '
                    'STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                    'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                    'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                    'OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                    'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                    f'VOLUME_ACTION={vol_action} RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=false OCI_ENABLED=false '
                    'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" IMAGE_DBINIT="genedna/megaui-db-init:latest" '
                    'IMAGE_COLLAB="genedna/megaui-collab:latest" DEPLOY_PULL_POLICY=always; '
                    'make_py_runtime; '
                    'docker() { return 0; }; '
                    'wait_http() { return 0; }; '
                    'check_health() { return 0; }; '
                    'curl() { printf \'{"paths":{}}\\n\'; return 0; }; '
                    'docker_compose() { '
                    '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                    '    if [[ -f "$TMP_DIR/dlwb-override.yml" ]]; then '
                    '      python3 -I -B "$MERGE_PY" "$TEST_ROOT/base.json" "$TMP_DIR/dlwb-override.yml"; '
                    '    else cat "$TEST_ROOT/base.json"; fi; '
                    '    return 0; '
                    '  fi; '
                    '  return 0; '
                    '}; '
                    'run_builder() { echo unchanged; return 0; }; '
                    'dl06_validate_scope_evidence() { return 0; }; '
                    'dl06_stamp_scope_labels() { :; }; '
                    'dl06_verify_final_labels() { return 0; }; '
                    'dl08_cedar_install_guard() { return 0; }; '
                    'prepare_deployment "$TEST_ROOT/compose.yml"; '
                    f'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 VOLUME_ACTION={vol_action} SSH_ENABLED=false ARTIFACTS_ENABLED=false OCI_ENABLED=false; '
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )
                return subprocess.run(
                    ["bash", "-c", script, "bash", str(DEPLOY), str(root), str(root / "merge_env.py")],
                    env=env, capture_output=True, text=True, timeout=120,
                )

            p_keep = run_action("keep", "keep1")
            self.assertEqual(p_keep.returncode, 0, p_keep.stdout + p_keep.stderr)
            key_file = auth / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            self.assertTrue(key_file.is_file())
            self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
            self.assertEqual(key_file.read_text(encoding="utf-8").strip(), key_k0)
            self.assertEqual(sm.read_env(auth / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), key_k0)

            p_wipe = run_action("wipe", "wipe1")
            self.assertEqual(p_wipe.returncode, 0, p_wipe.stdout + p_wipe.stderr)
            self.assertEqual(key_file.read_text(encoding="utf-8").strip(), key_k0)
            self.assertEqual(sm.read_env(auth / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), key_k0)

            # Non-canonical inherited ENTERPRISE_OTP_HMAC_KEY must be refused fail-closed when no key file exists.
            bad_root = root / "bad_inherited"
            bad_state = bad_root / "state"
            (bad_state / "secrets" / "p1").mkdir(parents=True, mode=0o700)
            bad_base = copy.deepcopy(base_services)
            bad_base["megaui-next"]["environment"]["ENTERPRISE_OTP_HMAC_KEY"] = "not-canonical-otp-key"
            (bad_root / "compose.yml").write_text((root / "compose.yml").read_text(encoding="utf-8"), encoding="utf-8")
            (bad_root / "base.json").write_text(json.dumps({"name": "p1", "services": bad_base}), encoding="utf-8")
            bad_env = dict(env)
            bad_env["MEGA2_DEPLOY_DIR"] = str(bad_state)
            bad_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'HOST_OS=linux MODE=megaui PLATFORM=linux STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                'DL_PROJECT=p1 PROJECT=p1 COMPOSE_DIR="$TEST_ROOT"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base.json"; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"'
            )
            p_bad = subprocess.run(["bash", "-c", bad_script, "bash", str(DEPLOY), str(bad_root)], env=bad_env, capture_output=True, text=True, timeout=60)
            self.assertNotEqual(p_bad.returncode, 0)
            self.assertIn("INVALID_OTP_HMAC_KEY", p_bad.stderr)
            self.assertFalse((bad_state / "secrets" / "p1" / "private" / "ENTERPRISE_OTP_HMAC_KEY").exists())

    def test_dl28_ambient_feishu_enabled_ignored_in_storage_only_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY",
                )
            }
            env.update({
                "TMPDIR": str(tmp),
                "HOME": str(root),
                "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(root / "state"),
                "FEISHU_ENABLED": "true",
            })
            ok = subprocess.run(
                [str(DEPLOY), "--set", "deployment.mode=storage-only", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertNotIn("FEISHU_CREDENTIALS_REQUIRED", ok.stdout + ok.stderr)
            doc = json.loads(ok.stdout)
            self.assertEqual(doc["values"]["deployment.mode"], "storage-only")
            self.assertIs(doc["values"]["megaui.feishu.enabled"], False)

            env_only_st = schema.load_state(
                cli_values={"deployment.mode": "storage-only"},
                environ={"FEISHU_ENABLED": "true"},
            )
            self.assertIs(env_only_st["values"]["megaui.feishu.enabled"], False)
            self.assertEqual(env_only_st["provenance"]["megaui.feishu.enabled"], "default")
            self.assertNotIn("megaui.feishu.enabled", schema.persistent_state(env_only_st))

            saved_dir = root / "saved_storage_state"
            saved_dir.mkdir(mode=0o700)
            saved_path = saved_dir / "deploy-state.json"
            for saved_doc, cli_override in (
                ({"schema_version": 1, "values": {"deployment.mode": "storage-only", "megaui.feishu.enabled": True}}, {}),
                ({"schema_version": 1, "values": {"megaui.feishu.enabled": True}}, {"deployment.mode": "storage-only"}),
            ):
                saved_path.write_text(json.dumps(saved_doc), encoding="utf-8")
                os.chmod(saved_path, 0o600)
                saved_st = config_loader.load_state(saved_path=saved_path, cli_values=cli_override, environ={})
                self.assertIs(saved_st["values"]["megaui.feishu.enabled"], False)
                self.assertEqual(saved_st["provenance"]["megaui.feishu.enabled"], "default")
                self.assertNotIn("megaui.feishu.enabled", schema.persistent_state(saved_st))
                saved_cli = subprocess.run(
                    [str(DEPLOY), "--set", f"deployment.deploy_dir={saved_dir}", *(
                        ["--set", "deployment.mode=storage-only"] if cli_override else []
                    ), "--print-config"],
                    env={**env, "FEISHU_ENABLED": ""},
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(saved_cli.returncode, 0, saved_cli.stdout + saved_cli.stderr)
                saved_cli_doc = json.loads(saved_cli.stdout)
                self.assertEqual(saved_cli_doc["values"]["deployment.mode"], "storage-only")
                self.assertIs(saved_cli_doc["values"]["megaui.feishu.enabled"], False)

            # Explicit CLI/config/tui megaui.feishu.enabled=True in storage-only mode must still enforce
            # both app_id and app_secret separately.
            for partial_creds in (
                {},
                {"megaui.feishu.app_id": "cli_x"},
                {"megaui.feishu.app_secret": "s3cret"},
            ):
                with self.assertRaises(schema.ConfigError) as exp_storage_err:
                    schema.load_state(
                        cli_values={"deployment.mode": "storage-only", "megaui.feishu.enabled": True, **partial_creds},
                        environ={},
                    )
                self.assertEqual(exp_storage_err.exception.code, "FEISHU_CREDENTIALS_REQUIRED")
            with self.assertRaises(schema.ConfigError) as exp_cfg_err:
                schema.load_state(
                    cli_values={"deployment.mode": "storage-only"},
                    config_values={"megaui.feishu.enabled": True, "megaui.feishu.app_id": "cli_x"},
                    environ={},
                )
            self.assertEqual(exp_cfg_err.exception.code, "FEISHU_CREDENTIALS_REQUIRED")
            with self.assertRaises(schema.ConfigError) as exp_tui_err:
                schema.load_state(
                    cli_values={"deployment.mode": "storage-only"},
                    tui_values={"megaui.feishu.enabled": True, "megaui.feishu.app_secret": "s3cret"},
                    environ={},
                )
            self.assertEqual(exp_tui_err.exception.code, "FEISHU_CREDENTIALS_REQUIRED")
            ok_explicit_storage = schema.load_state(
                cli_values={
                    "deployment.mode": "storage-only",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret",
                },
                environ={},
            )
            self.assertIs(ok_explicit_storage["values"]["megaui.feishu.enabled"], True)

            fail_megaui = subprocess.run(
                [str(DEPLOY), "--set", "deployment.mode=megaui", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(fail_megaui.returncode, 0)
            self.assertIn("FEISHU_CREDENTIALS_REQUIRED", fail_megaui.stderr)

            (root / "compose.yml").write_text(
                "name: p1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n",
                encoding="utf-8",
            )
            (root / "base.json").write_text(
                json.dumps({
                    "name": "p1",
                    "services": {
                        svc: ({"image": "x:1", "environment": {}} if svc in ("postgres", "redis", "rustfs") else {"network_mode": "host", "image": "x:1", "environment": {}})
                        for svc in ("postgres", "redis", "rustfs", "rustfs-init", "mega2")
                    },
                }),
                encoding="utf-8",
            )
            wiz_script = (
                'source "$1"; TEST_ROOT="$2"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                'HOST_OS=linux MODE=storage PLATFORM=linux STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                'DL_PROJECT=p1 PROJECT=p1 COMPOSE_DIR="$TEST_ROOT"; '
                'docker() { return 0; }; '
                'docker_compose() { cat "$TEST_ROOT/base.json"; }; '
                'prepare_deployment "$TEST_ROOT/compose.yml"; '
                'printf "FEISHU_ENABLED=%s OVERRIDE=%s\\n" "$FEISHU_ENABLED" "${DL28_FEISHU_OVERRIDE:-}"'
            )
            wiz_proc = subprocess.run(["bash", "-c", wiz_script, "bash", str(DEPLOY), str(root)], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(wiz_proc.returncode, 0, wiz_proc.stdout + wiz_proc.stderr)
            self.assertIn("FEISHU_ENABLED=0 OVERRIDE=", wiz_proc.stdout)

    def test_dl28_late_backup_cleanup_fsync_failure_and_exit_keeps_committed_outputs_together(self):
        initial_key = _b64url(b"\x89" * 32)
        replacement_key = _b64url(b"\x8a" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for mode in ("os_error", "system_exit"):
                with self.subTest(mode=mode):
                    deploy_dir = root / f"late_{mode}"
                    priv_dir = deploy_dir / "secrets" / "mega2" / "private"
                    priv_dir.mkdir(mode=0o700, parents=True)
                    key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                    key_path.write_text(initial_key + "\n", encoding="utf-8")
                    os.chmod(key_path, 0o600)
                    dest = deploy_dir / "override.yml"
                    dest.write_text("old\n", encoding="utf-8")
                    os.chmod(dest, 0o600)

                    state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(deploy_dir),
                            "megaui.feishu.enabled": True,
                            "megaui.feishu.app_id": "cli_x",
                            "megaui.feishu.app_secret": "s3cret-value",
                            "megaui.feishu.otp_hmac_key": replacement_key,
                        }
                    )
                    real_fsync_dir = compose_gen._dl28_fsync_dir
                    real_restore_target = compose_gen._dl28_restore_target
                    pending_path = priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
                    bak_path = priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME
                    faulted = [False]
                    restore_calls = []

                    def fail_late_cleanup_fsync(directory):
                        if (
                            not faulted[0]
                            and Path(directory).resolve() == priv_dir.resolve()
                            and not pending_path.exists()
                            and not bak_path.exists()
                            and key_path.read_text(encoding="utf-8").strip() == replacement_key
                        ):
                            faulted[0] = True
                            if mode == "os_error":
                                raise OSError("simulated late dir fsync failure after backup unlink")
                            raise SystemExit(95)
                        return real_fsync_dir(directory)

                    def trap_restore(target, prior_exists, prior_bytes, mode_bits):
                        restore_calls.append(Path(target).resolve())
                        if len(restore_calls) == 1:
                            return real_restore_target(target, prior_exists, prior_bytes, mode_bits)
                        raise SystemExit(96)

                    with (
                        mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=fail_late_cleanup_fsync),
                        mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=trap_restore),
                    ):
                        if mode == "os_error":
                            rc, err = compose_gen.commit_images(state, dest)
                            self.assertEqual(rc, 0, err)
                        else:
                            with self.assertRaises(SystemExit) as ctx:
                                compose_gen.commit_images(state, dest)
                            self.assertEqual(ctx.exception.code, 95)

                    self.assertTrue(faulted[0])
                    self.assertEqual(restore_calls, [])
                    self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(priv_dir)]), 0)
                    self.assertEqual(key_path.read_text(encoding="utf-8").strip(), replacement_key)
                    self.assertIn(replacement_key, dest.read_text(encoding="utf-8"))
                    self.assertFalse(pending_path.exists())
                    self.assertFalse(bak_path.exists())

    def test_dl28_disabled_feishu_meta_failure_preserves_prior_override(self):
        key_a = _b64url(b"\x8b" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for priv_exists in (True, False):
                for prior_dest_exists in (True, False):
                    with self.subTest(priv_exists=priv_exists, prior_dest_exists=prior_dest_exists):
                        deploy_dir = root / f"disabled_{priv_exists}_{prior_dest_exists}"
                        deploy_dir.mkdir(mode=0o700, parents=True)
                        priv_dir = deploy_dir / "secrets" / "mega2" / "private"
                        key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                        if priv_exists:
                            priv_dir.mkdir(mode=0o700, parents=True)
                            key_path.write_text(key_a + "\n", encoding="utf-8")
                            os.chmod(key_path, 0o600)
                        dest = deploy_dir / "override.yml"
                        if prior_dest_exists:
                            dest.write_text("old-override\n", encoding="utf-8")
                            os.chmod(dest, 0o600)
                        meta_dir = deploy_dir / "meta_as_dir"
                        meta_dir.mkdir(mode=0o700)
                        disabled_state = _megaui_state(
                            **{
                                "deployment.deploy_dir": str(deploy_dir),
                                "megaui.feishu.enabled": False,
                            }
                        )
                        with self.assertRaises(OSError):
                            compose_gen.prepare_dlwb_override(
                                disabled_state, dest, probe_ports=False, otp_meta_out=meta_dir
                            )
                        if prior_dest_exists:
                            self.assertEqual(dest.read_text(encoding="utf-8"), "old-override\n")
                        else:
                            self.assertFalse(dest.exists())
                        if priv_exists:
                            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_a)
                            self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                            self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())
                        else:
                            self.assertFalse(key_path.exists())
                            self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                            self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())

    def test_dl28_existing_key_file_beats_dl_saved_feishu_otp_key(self):
        k1 = _b64url(b"\x8c" * 32)
        k2 = _b64url(b"\x8d" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            priv_dir = deploy_dir / "secrets" / "mega2" / "private"
            priv_dir.mkdir(mode=0o700, parents=True)
            key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
            key_path.write_text(k1 + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)
            dest = deploy_dir / "override.yml"
            env = {
                "DL_MODE": "megaui",
                "DL_PROJECT": "mega2",
                "DL_DEPLOY_DIR_CLI": str(deploy_dir),
                "DL_FEISHU_ENABLED": "true",
                "DL_FEISHU_APP_ID": "cli_x",
                "DL_FEISHU_APP_SECRET": "s3cret-value",
                "DL_SAVED_FEISHU_OTP_KEY": k2,
            }
            state = compose_gen.state_from_env(env)
            self.assertEqual(state["provenance"].get(schema.FEISHU_OTP_KEY), "saved")
            self.assertEqual(state["values"].get(schema.FEISHU_OTP_KEY), k2)
            model_env = compose_gen.build_model(state)["services"]["megaui-next"]["environment"]
            self.assertEqual(model_env["ENTERPRISE_OTP_HMAC_KEY"], k1)
            full_render = compose_gen.render_state(state, images_only=False)
            img_render = compose_gen.render_state(state, images_only=True)
            self.assertIn(k1, full_render)
            self.assertNotIn(k2, full_render)
            self.assertIn(k1, img_render)
            self.assertNotIn(k2, img_render)
            rc, info = compose_gen.prepare_dlwb_override(state, dest, probe_ports=False)
            self.assertEqual(rc, 0, info)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), k1)
            rendered = dest.read_text(encoding="utf-8")
            self.assertIn(k1, rendered)
            self.assertNotIn(k2, rendered)

            # P1-4: normal publication via sm.write_model must publish resolved live K1 into megaui-next.env,
            # not stale saved K2 from state["values"].
            auth_dir = priv_dir.parent
            model = compose_gen.build_model(state)
            env_pub = sm.ensure_project_secrets(auth_dir, mode="megaui")
            sm.write_model(auth_dir, model, env_pub, state["values"])
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), k1)

            # First-adoption conflict check remains enforced when _strict_web_conflict is active.
            conflict_vals = dict(state["values"])
            conflict_vals["_strict_web_conflict"] = True
            with self.assertRaisesRegex(sm.Refusal, "^CREDENTIAL_CONFLICT$"):
                sm.write_model(auth_dir, model, env_pub, conflict_vals)

            # Explicit manual rotation still wins across build_model, render_state, and prepare_dlwb_override.
            rot_env = dict(env)
            rot_env.pop("DL_SAVED_FEISHU_OTP_KEY", None)
            rot_env["DL_FEISHU_OTP_KEY"] = k2
            rot_state = compose_gen.state_from_env(rot_env)
            self.assertEqual(rot_state["provenance"].get(schema.FEISHU_OTP_KEY), "tui")
            rot_model_env = compose_gen.build_model(rot_state)["services"]["megaui-next"]["environment"]
            self.assertEqual(rot_model_env["ENTERPRISE_OTP_HMAC_KEY"], k2)
            self.assertIn(k2, compose_gen.render_state(rot_state, images_only=True))
            rc_rot, info_rot = compose_gen.prepare_dlwb_override(rot_state, dest, probe_ports=False)
            self.assertEqual(rc_rot, 0, info_rot)
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), k2)
            self.assertIn(k2, dest.read_text(encoding="utf-8"))
            rot_model = compose_gen.build_model(rot_state)
            sm.write_model(auth_dir, rot_model, env_pub, rot_state["values"])
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k2)

    def test_dl28_external_postgres_applies_megaui_options_and_otp_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {
                        "image": "rustfs/rc:v0.1.38",
                        "environment": {},
                    },
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "MEGA2_SITE_NAME": "Example",
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                },
            )
            # Part A: staging boundary check (_apply_external_compose_overrides -> external_env -> _resolve_web_secrets).
            boundary_model = copy.deepcopy(stock_model)
            plan = sm.external_plan(state["values"], "megaui")
            plan["web_exists"] = False
            plan["migrator_probed"] = False
            sm._apply_external_compose_overrides(state, boundary_model)
            web_env_model = boundary_model["services"]["megaui-next"]["environment"]
            self.assertEqual(web_env_model["MEGA_SITE_NAME"], "Example")
            self.assertEqual(web_env_model["MEGA_WORKSPACE_NAME"], "Example")
            self.assertEqual(web_env_model["AUTH_PROVIDER"], "feishu")
            self.assertEqual(web_env_model["AUTH_MODE"], "enterprise")
            schema._dl28_assert_otp_key(web_env_model["ENTERPRISE_OTP_HMAC_KEY"])
            ext_env = sm.external_env(plan, state["values"])
            resolved_env = sm._resolve_web_secrets(auth_dir, boundary_model, ext_env, state["values"])
            self.assertEqual(resolved_env["megaui-next"]["FEISHU_APP_ID"], "cli_demo")
            self.assertEqual(resolved_env["megaui-next"]["FEISHU_APP_SECRET"], "demo-secret")
            self.assertEqual(resolved_env["megaui-next"]["ENTERPRISE_OTP_HMAC_KEY"], web_env_model["ENTERPRISE_OTP_HMAC_KEY"])

            # Part B: full install_external_from_state commits OTP key (0600), megaui-next.env, and strips secrets from Compose.
            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(state)

            otp_file = compose_gen.dl28_otp_key_path(auth_dir)
            self.assertTrue(otp_file.is_file())
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)
            k1 = otp_file.read_text(encoding="utf-8").strip()
            schema._dl28_assert_otp_key(k1)
            published_web = sm.read_env(auth_dir / "megaui-next.env")
            self.assertEqual(published_web["FEISHU_APP_ID"], "cli_demo")
            self.assertEqual(published_web["FEISHU_APP_SECRET"], "demo-secret")
            self.assertEqual(published_web["ENTERPRISE_OTP_HMAC_KEY"], k1)
            published_compose = json.loads((auth_dir / "deploy-local.compose.yml").read_text(encoding="utf-8"))
            web_inline = published_compose["services"]["megaui-next"]["environment"]
            self.assertEqual(web_inline["MEGA_SITE_NAME"], "Example")
            self.assertEqual(web_inline["AUTH_PROVIDER"], "feishu")
            self.assertNotIn("ENTERPRISE_OTP_HMAC_KEY", web_inline)
            self.assertNotIn("FEISHU_APP_SECRET", web_inline)

            # Part C: failed rotation in install_external_from_state rolls back OTP key to k1 cleanly.
            k2 = _b64url(b"\x91" * 32)
            rot_state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "MEGA2_SITE_NAME": "Example",
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                    "ENTERPRISE_OTP_HMAC_KEY": k2,
                },
            )
            real_atomic_write = sm.atomic_write
            failed_once = [False]

            def fail_live_compose(path, text):
                if not failed_once[0] and Path(path) == auth_dir / "deploy-local.compose.yml":
                    failed_once[0] = True
                    raise OSError("simulated external compose write failure")
                return real_atomic_write(path, text)

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm, "atomic_write", side_effect=fail_live_compose),
            ):
                with self.assertRaises(OSError):
                    sm.install_external_from_state(rot_state)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)

            # Part D: interrupted external publication journal from a crashed install restores OTP key to k1 on reconcile.
            failed_crash = [False]

            def crash_after_otp_write(path, text):
                if not failed_crash[0] and Path(path) == auth_dir / "deploy-local.compose.yml":
                    failed_crash[0] = True
                    raise OSError("simulated power loss")
                return real_atomic_write(path, text)

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm, "atomic_write", side_effect=crash_after_otp_write),
                mock.patch.object(sm, "_restore_live_generation", side_effect=SystemExit(99)),
                mock.patch.object(sm, "_restore_external_otp_key", side_effect=SystemExit(99)),
            ):
                with self.assertRaises(SystemExit):
                    sm.install_external_from_state(rot_state)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertTrue((auth_dir / sm.PUBLISH_TX).exists())
            sm._reconcile_interrupted_publication(auth_dir, auth_dir / "deploy-local.compose.yml")
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())

    def test_dl28_state_from_env_with_dl_saved_preserves_secret_ops_and_topology_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            secret_file = root / "demo-secret"
            secret_file.write_text("demo-secret\n", encoding="utf-8")
            os.chmod(secret_file, 0o600)

            state = compose_gen.state_from_env(
                {
                    "DL_MODE": "megaui",
                    "DL_SAVED_SITE_NAME": "Example",
                    "DL_FEISHU_ENABLED": "true",
                    "DL_FEISHU_APP_ID": "cli_demo",
                },
                cli_ops=[("secret-file", f"megaui.feishu.app_secret={secret_file}")],
            )
            self.assertEqual(state["values"]["megaui.site_name"], "Example")
            self.assertEqual(state["provenance"]["megaui.site_name"], "saved")
            self.assertEqual(state["values"]["megaui.feishu.app_secret"], "demo-secret")
            self.assertEqual(state["provenance"]["megaui.feishu.app_secret"], "secret-file")

            # secret-fd also works alongside DL_SAVED_*.
            r_fd, w_fd = os.pipe()
            try:
                os.write(w_fd, b"fd-secret\n")
                os.close(w_fd)
                w_fd = -1
                os.set_inheritable(r_fd, True)
                fd_state = compose_gen.state_from_env(
                    {
                        "DL_MODE": "megaui",
                        "DL_SAVED_SITE_NAME": "Example",
                        "DL_FEISHU_ENABLED": "true",
                        "DL_FEISHU_APP_ID": "cli_demo",
                    },
                    cli_ops=[("secret-fd", f"megaui.feishu.app_secret={r_fd}")],
                )
            finally:
                if w_fd >= 0:
                    os.close(w_fd)
                os.close(r_fd)
            self.assertEqual(fd_state["values"]["megaui.feishu.app_secret"], "fd-secret")
            self.assertEqual(fd_state["provenance"]["megaui.feishu.app_secret"], "secret-fd")

            # Saved-project topology reset must still run when DL_SAVED_* is present.
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            saved_st = schema._blank_state()
            config_loader.apply_mapping(
                saved_st,
                {
                    "deployment.project_name": "proj_a",
                    "database.mode": "external",
                    "deployment.mode": "megaui",
                },
                "saved",
            )
            schema.save_state(saved_st, deploy_dir / config_loader.DEFAULT_STATE_FILENAME)
            switched = compose_gen.state_from_env(
                {
                    "DL_MODE": "megaui",
                    "DL_DEPLOY_DIR_CLI": str(deploy_dir),
                    "DL_SAVED_SITE_NAME": "Example",
                },
                cli_ops=[("set", "deployment.project_name=proj_b")],
            )
            self.assertEqual(switched["values"]["deployment.project_name"], "proj_b")
            self.assertEqual(switched["values"]["database.mode"], "local")

    def test_dl28_cedar_install_guard_failure_rolls_back_once_with_rc_1(self):
        key_a = _b64url(b"\x95" * 32)
        key_b = _b64url(b"\x96" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for access_mode in ("local", "external"):
                with self.subTest(access_mode=access_mode):
                    case_dir = root / f"guard_{access_mode}"
                    state_dir = case_dir / "state"
                    auth_dir = state_dir / "secrets" / "p1"
                    priv_dir = auth_dir / "private"
                    priv_dir.mkdir(parents=True, mode=0o700)
                    key_file = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                    key_file.write_text(key_a + "\n", encoding="utf-8")
                    os.chmod(key_file, 0o600)
                    compose_file = case_dir / "compose.yml"
                    compose_file.write_text(
                        "services:\n"
                        "  mega2:\n    image: genedna/mega2:latest\n"
                        "  megaui-next:\n    image: genedna/megaui:latest\n",
                        encoding="utf-8",
                    )
                    if access_mode == "external":
                        (auth_dir / "mega2.env").write_text("OLD=1\n", encoding="utf-8")
                        os.chmod(auth_dir / "mega2.env", 0o600)
                        (auth_dir / ".generation.json").write_text(
                            json.dumps({"version": 1, "complete": True, "files": ["mega2.env"]}) + "\n",
                            encoding="utf-8",
                        )
                        os.chmod(auth_dir / ".generation.json", 0o600)

                    env = {
                        k: v for k, v in os.environ.items()
                        if k not in (
                            "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                            "ENTERPRISE_OTP_HMAC_KEY", "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "DL_FEISHU_OTP_KEY",
                        )
                    }
                    env.update({
                        "TMPDIR": str(tmp),
                        "HOME": str(case_dir),
                        "MEGA2_DEPLOY_LANG": "en",
                        "MEGA2_DEPLOY_DIR": str(state_dir),
                        "FEISHU_ENABLED": "true",
                        "FEISHU_APP_ID": "fixture",
                        "FEISHU_APP_SECRET": "fixture-secret",
                        "ENTERPRISE_OTP_HMAC_KEY": key_b,
                    })
                    script = (
                        'source "$1"; TEST_ROOT="$2"; ACCESS_MODE="$3"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                        'TUI_LOG="$TMP_DIR/install.log"; TUI_LOG_KEPT=1; : >"$TUI_LOG"; '
                        'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS="$ACCESS_MODE" PROJECT=p1 '
                        'STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                        'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                        'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                        'OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                        'BIND_IP=127.0.0.1 DOMAIN=example.test GW_WEB=443 GW_GIT=9443 GW_S3=9444 '
                        'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                        'VOLUME_ACTION=keep RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                        'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                        'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                        'DEPLOY_PULL_POLICY=always; '
                        'DL28_FEISHU_OVERRIDE=true; '
                        'make_py_runtime; '
                        'docker() { return 0; }; '
                        'docker_compose() { '
                        '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                        '    if [[ -n "${DL06_LABELS_FILE:-}" ]]; then '
                        '      printf \'%s\\n\' \'{"services":{"mega2":{"environment":{"MEGA_CEDAR__ENFORCEMENT":"bogus"},"ports":[]},"megaui-next":{"ports":[]}}}\'; '
                        '    else '
                        '      printf \'%s\\n\' \'{"services":{"mega2":{"image":"genedna/mega2:latest","ports":[]},"megaui-next":{"image":"genedna/megaui:latest","ports":[]}}}\'; '
                        '    fi; '
                        '    return 0; '
                        '  fi; '
                        '  return 0; '
                        '}; '
                        'run_builder() { echo unchanged; return 0; }; '
                        'dl_credentials() { return 0; }; '
                        'run_py() { '
                        '  if [[ "${1:-}" == gateway ]]; then '
                        '    printf \'%s\\n\' \'{"services":{"gateway":{"image":"nginx:alpine"}}}\' >"$3"; return 0; '
                        '  fi; '
                        '  dl_ensure_modules; python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/app.py" "$@"; '
                        '}; '
                        'dl06_validate_scope_evidence() { return 0; }; '
                        'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                        + _FAKE_AUTHORITY
                        + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(case_dir), access_mode],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    combined = proc.stdout + proc.stderr
                    self.assertEqual(proc.returncode, 1, combined)
                    self.assertIn("bogus", combined)
                    self.assertNotIn("rollback incomplete", combined.lower())
                    self.assertNotIn("rollback was incomplete", combined.lower())
                    self.assertEqual(key_file.read_text(encoding="utf-8"), key_a + "\n")
                    self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)

    def test_dl28_saved_state_json_beats_dl_saved_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            deploy_dir = Path(tmp).resolve() / "deploy"
            deploy_dir.mkdir(mode=0o700)
            saved_st = schema._blank_state()
            config_loader.apply_mapping(
                saved_st,
                {
                    "deployment.mode": "megaui",
                    "deployment.project_name": "mega2",
                    "megaui.site_name": "FromState",
                },
                "saved",
            )
            schema.save_state(saved_st, deploy_dir / config_loader.DEFAULT_STATE_FILENAME)
            state = compose_gen.state_from_env(
                {
                    "DL_MODE": "megaui",
                    "DL_PROJECT": "mega2",
                    "DL_DEPLOY_DIR_CLI": str(deploy_dir),
                    "DL_SAVED_SITE_NAME": "FromCompose",
                    "DL_SAVED_AI_MODEL": "FallbackModel",
                }
            )
            self.assertEqual(state["values"]["megaui.site_name"], "FromState")
            self.assertEqual(state["provenance"]["megaui.site_name"], "saved")
            self.assertEqual(state["values"]["ai.model"], "FallbackModel")
            self.assertEqual(state["provenance"]["ai.model"], "saved")

    def test_dl28_explicit_feishu_disable_overrides_stale_auth_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "deploy"
            root.mkdir(mode=0o700)
            auth = root / "secrets" / "mega2"
            on = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "sek",
                },
                environ={},
            )
            rc_on, info_on = compose_gen.prepare_dlwb_override(on, root / "on.yml", probe_ports=False)
            self.assertEqual(rc_on, 0, info_on)
            on_model = compose_gen.build_model(on)
            compose_gen.apply_images(on_model, on)
            sm.write_model(auth, on_model, sm.ensure_project_secrets(auth, mode="megaui"), on["values"])
            otp_key_file = compose_gen.dl28_otp_key_path(auth)
            first_key = otp_key_file.read_text(encoding="utf-8").strip()

            off = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.feishu.enabled": False,
                },
                environ={},
            )
            off_env = compose_gen.dl28_megaui_env(off)
            self.assertEqual(off_env["AUTH_PROVIDER"], "")
            self.assertEqual(off_env["AUTH_MODE"], "legacy")
            off_model = compose_gen.build_model(off)
            compose_gen.apply_images(off_model, off)
            off_model["services"]["megaui-next"].setdefault("environment", {}).update(
                {"AUTH_PROVIDER": "feishu", "AUTH_MODE": "enterprise"}
            )
            p = sm.write_model(
                auth,
                off_model,
                sm.service_env("megaui", sm.saved_values(auth)),
                off["values"],
            )
            after_web_env = sm.read_env(auth / "megaui-next.env")
            for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(k, after_web_env)
            self.assertTrue(otp_key_file.is_file())
            self.assertEqual(otp_key_file.read_text(encoding="utf-8").strip(), first_key)
            published_doc = json.loads(p.read_text(encoding="utf-8"))
            published_web = published_doc["services"]["megaui-next"]["environment"]
            self.assertNotIn("AUTH_PROVIDER", published_web)
            self.assertNotIn("AUTH_MODE", published_web)
            resolved = root / "resolved.json"
            app.resolve_saved_compose_json(str(p), str(resolved))
            raw_buf = io.BytesIO()
            buf = io.TextIOWrapper(raw_buf, encoding="utf-8")
            with contextlib.redirect_stdout(buf):
                app.load_choices(str(resolved), "megaui")
            buf.flush()
            tokens = raw_buf.getvalue().decode("utf-8").rstrip("\0").split("\0")
            choices = dict(zip(tokens[::2], tokens[1::2]))
            self.assertEqual(choices["FEISHU_ENABLED"], "0")

            # Default false provenance must still allow legacy AUTH_PROVIDER=feishu adoption.
            default_st = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                },
                environ={},
            )
            self.assertEqual(compose_gen.dl28_megaui_env(default_st), {})
            legacy_model = copy.deepcopy(off_model)
            legacy_model["services"]["megaui-next"]["environment"].update(
                {
                    "AUTH_PROVIDER": "feishu",
                    "AUTH_MODE": "enterprise",
                    "FEISHU_APP_ID": "cli_x",
                    "FEISHU_APP_SECRET": "sek",
                    "ENTERPRISE_OTP_HMAC_KEY": first_key,
                }
            )
            adopted_env = sm._resolve_web_secrets(
                auth,
                legacy_model,
                sm.service_env("megaui", sm.saved_values(auth)),
                default_st["values"],
                provenance=default_st["provenance"],
            )
            self.assertEqual(adopted_env["megaui-next"]["FEISHU_APP_ID"], "cli_x")
            self.assertEqual(adopted_env["megaui-next"]["FEISHU_APP_SECRET"], "sek")
            self.assertEqual(adopted_env["megaui-next"]["ENTERPRISE_OTP_HMAC_KEY"], first_key)

            # External compose override strips stale AUTH_PROVIDER=feishu and AUTH_MODE=enterprise on both explicit and default disable.
            ext_off_model = copy.deepcopy(legacy_model)
            sm._apply_external_compose_overrides(off, ext_off_model)
            ext_off_web = ext_off_model["services"]["megaui-next"]["environment"]
            self.assertNotIn("AUTH_PROVIDER", ext_off_web)
            self.assertEqual(ext_off_web.get("AUTH_MODE"), "legacy")
            for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(k, ext_off_web)

            ext_default_model = copy.deepcopy(legacy_model)
            sm._apply_external_compose_overrides(default_st, ext_default_model)
            ext_default_web = ext_default_model["services"]["megaui-next"]["environment"]
            self.assertNotIn("AUTH_PROVIDER", ext_default_web)
            self.assertNotIn("AUTH_MODE", ext_default_web)
            for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(k, ext_default_web)

    def test_dl28_external_otp_late_fsync_failure_and_concurrent_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                },
            )
            plan = sm.external_plan(state["values"], "megaui")
            plan["web_exists"] = False
            plan["migrator_probed"] = False

            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(state)

            otp_file = compose_gen.dl28_otp_key_path(auth_dir)
            k1 = otp_file.read_text(encoding="utf-8").strip()
            k2 = _b64url(b"\x97" * 32)
            rot_state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                    "ENTERPRISE_OTP_HMAC_KEY": k2,
                },
            )

            # P1-1a: single late _dl28_fsync_dir OSError after k2 rename rolls back k2 -> k1 cleanly.
            real_fsync_dir = compose_gen._dl28_fsync_dir
            fsync_faulted = [False]

            def fail_fsync_once(directory):
                if (
                    not fsync_faulted[0]
                    and Path(directory) == otp_file.parent
                    and otp_file.exists()
                    and otp_file.read_text(encoding="utf-8").strip() == k2
                ):
                    fsync_faulted[0] = True
                    raise OSError("simulated late fsync_dir failure")
                return real_fsync_dir(directory)

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=AssertionError("docker compose up must not run")),
                mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=fail_fsync_once),
            ):
                with self.assertRaises(OSError):
                    sm.install_external_from_state(rot_state)
            self.assertTrue(fsync_faulted[0])
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)

            # P1-1b: if OTP rollback also fails, PUBLISH_TX is retained for recovery.
            persistent_fault = [False]

            def fail_fsync_always(directory):
                if Path(directory) == otp_file.parent and (
                    persistent_fault[0] or (otp_file.exists() and otp_file.read_text(encoding="utf-8").strip() == k2)
                ):
                    persistent_fault[0] = True
                    raise OSError("persistent fsync_dir failure")
                return real_fsync_dir(directory)

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=AssertionError("docker compose up must not run")),
                mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=fail_fsync_always),
            ):
                with self.assertRaises(OSError):
                    sm.install_external_from_state(rot_state)
            self.assertTrue((auth_dir / sm.PUBLISH_TX).exists())
            sm._reconcile_interrupted_publication(auth_dir, auth_dir / "deploy-local.compose.yml")
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())

            # P1-2: concurrent prepare_dlwb_override k1->k2 rotation during reuse reinstall refuses instead of publishing k1.
            rotated = [False]

            def quiet_with_concurrent_rotate(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                if not rotated[0] and "--quiet" in cmd:
                    rotated[0] = True
                    rc_other, info_other = compose_gen.prepare_dlwb_override(
                        rot_state, root / "other.yml", probe_ports=False
                    )
                    self.assertEqual(rc_other, 0, info_other)
                return ""

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=quiet_with_concurrent_rotate),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=AssertionError("docker compose up must not run")),
            ):
                with self.assertRaises(sm.Refusal) as ref_ctx:
                    sm.install_external_from_state(state)
            self.assertEqual(ref_ctx.exception.code, "OTP_GENERATION_MISMATCH")
            self.assertTrue(rotated[0])
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())

            # P1-1 (both writers targeting same key k2): restore k1 first, then run both writers targeting k2.
            k1_restore_state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                    "ENTERPRISE_OTP_HMAC_KEY": k1,
                },
            )
            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(k1_restore_state)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)

            # (a) Concurrent prepare_dlwb_override(rot_state) commits k2 during quiet while install_external_from_state(rot_state)
            # also targets k2 -> install refuses OTP_GENERATION_MISMATCH before writing PUBLISH_TX.
            same_rotated = [False]

            def quiet_with_same_target_rotate(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                if not same_rotated[0] and "--quiet" in cmd:
                    same_rotated[0] = True
                    rc_other, info_other = compose_gen.prepare_dlwb_override(
                        rot_state, root / "other_same.yml", probe_ports=False
                    )
                    self.assertEqual(rc_other, 0, info_other)
                return ""

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=quiet_with_same_target_rotate),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=AssertionError("docker compose up must not run")),
            ):
                with self.assertRaises(sm.Refusal) as same_ref:
                    sm.install_external_from_state(rot_state)
            self.assertEqual(same_ref.exception.code, "OTP_GENERATION_MISMATCH")
            self.assertTrue(same_rotated[0])
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertIn(k2, (root / "other_same.yml").read_text(encoding="utf-8"))
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())

            # (b) Interrupt install_external_from_state(rot_state) after PUBLISH_TX sync and BEFORE live OTP write;
            # subsequent writer prepare_dlwb_override(rot_state) resolves outstanding PUBLISH_TX first, then commits k2.
            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(k1_restore_state)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)

            crash_cli_vals = json.dumps({
                "deployment.non_interactive": True,
                "deployment.mode": "megaui",
                "deployment.deploy_dir": str(deploy_dir),
                "deployment.project_name": "extproj",
                "access.scope": "local",
                "database.mode": "external",
                "compose.file": str(compose_path),
                **ext_urls,
            })
            crash_env = {
                **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")},
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_demo",
                "FEISHU_APP_SECRET": "demo-secret",
                "ENTERPRISE_OTP_HMAC_KEY": k2,
            }
            crash_script = (
                "import copy, json, os, sys\n"
                "from pathlib import Path\n"
                "from unittest import mock\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from deploy_local.py import compose_gen, options_schema as schema, secrets_mgr as sm\n"
                "otp_file = Path(sys.argv[2])\n"
                "stock_model = json.loads(sys.argv[3])\n"
                "base_cli = json.loads(sys.argv[4])\n"
                "st = schema.load_state(cli_values=base_cli, environ=os.environ)\n"
                "plan = sm.external_plan(st['values'], 'megaui')\n"
                "plan['web_exists'] = False\n"
                "plan['migrator_probed'] = False\n"
                "def fake_quiet(cmd, *_a, **_kw):\n"
                "    if cmd[:2] == ['docker', 'compose'] and '--format' in cmd:\n"
                "        return json.dumps(stock_model)\n"
                "    return ''\n"
                "real_write_atomic = compose_gen._dl28_write_bytes_atomic\n"
                "def interrupt_before_otp_live_write(target, payload, mode, *, prefix='.tmp-'):\n"
                "    if Path(target).resolve() in (\n"
                "        otp_file.resolve(),\n"
                "        (otp_file.parent / compose_gen._DL28_OTP_OWNER_NAME).resolve(),\n"
                "    ):\n"
                "        os._exit(95)\n"
                "    return real_write_atomic(target, payload, mode, prefix=prefix)\n"
                "with (\n"
                "    mock.patch.object(sm, '_verify_external_with_migrator', return_value=copy.deepcopy(plan)),\n"
                "    mock.patch.object(sm, 'quiet', side_effect=fake_quiet),\n"
                "    mock.patch.object(sm, 'inspect_model_storage', return_value=False),\n"
                "    mock.patch.object(sm, '_excluded_external_container_ids', return_value=[]),\n"
                "    mock.patch.object(compose_gen, '_dl28_write_bytes_atomic', side_effect=interrupt_before_otp_live_write),\n"
                "):\n"
                "    sm.install_external_from_state(st)\n"
            )
            crash_proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    crash_script,
                    str(ROOT / "scripts"),
                    str(otp_file),
                    json.dumps(stock_model),
                    crash_cli_vals,
                ],
                env=crash_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(crash_proc.returncode, 95, crash_proc.stderr)

            self.assertTrue((auth_dir / sm.PUBLISH_TX).exists())
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            interrupted_tx = json.loads((auth_dir / sm.PUBLISH_TX).read_text(encoding="utf-8"))
            saved_comp_snap = (auth_dir / sm.PUBLISH_COMPOSE_SNAP).read_bytes()
            saved_snap_files = {
                p.name: p.read_bytes()
                for p in (auth_dir / sm.PUBLISH_SNAP_DIR).iterdir()
            }

            # Subsequent writer resolves outstanding PUBLISH_TX cleanly before committing k2.
            rc_sub, info_sub = compose_gen.prepare_dlwb_override(
                rot_state, root / "other_resolved.yml", probe_ports=False
            )
            self.assertEqual(rc_sub, 0, info_sub)
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertIn(k2, (root / "other_resolved.yml").read_text(encoding="utf-8"))

            # (c) Even if an interrupted PUBLISH_TX (prior k1, post k2, writer P_stale) exists alongside k2
            # committed by prepare_dlwb_override (bound to a different writer ID), _reconcile_interrupted_publication
            # refuses OTP_GENERATION_MISMATCH and does NOT revert the other writer's committed k2.
            owner_file = auth_dir / compose_gen._DL28_OTP_OWNER_NAME
            live_compose = auth_dir / "deploy-local.compose.yml"
            env_paths = sorted(p for p in auth_dir.iterdir() if p.name.endswith(".env"))

            def _snapshot_live_and_tx():
                targets = [
                    otp_file,
                    owner_file,
                    auth_dir / sm.GENERATION_FILE,
                    live_compose,
                    auth_dir / sm.PUBLISH_TX,
                    auth_dir / sm.PUBLISH_COMPOSE_SNAP,
                    *env_paths,
                    *(p for p in (auth_dir / sm.PUBLISH_SNAP_DIR).iterdir()),
                ]
                return {p: p.read_bytes() for p in targets if p.exists()}

            def _reinstate_stale_tx():
                sm._write_atomic_raw(auth_dir / sm.PUBLISH_COMPOSE_SNAP, saved_comp_snap)
                sm.private_root(auth_dir / sm.PUBLISH_SNAP_DIR, create=True)
                for fname, raw_snap in saved_snap_files.items():
                    sm._write_atomic_raw(auth_dir / sm.PUBLISH_SNAP_DIR / fname, raw_snap)
                sm._write_atomic_raw(auth_dir / sm.PUBLISH_TX, json.dumps(interrupted_tx, sort_keys=True))

            _reinstate_stale_tx()
            preserved_c = _snapshot_live_and_tx()
            with self.assertRaises(sm.Refusal) as stale_rb_err:
                sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(stale_rb_err.exception.code, "OTP_GENERATION_MISMATCH")
            for p_path, p_bytes in preserved_c.items():
                self.assertEqual(p_path.read_bytes(), p_bytes, f"mutated {p_path} in case (c)")
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertIn(k2, (root / "other_resolved.yml").read_text(encoding="utf-8"))
            (auth_dir / sm.PUBLISH_TX).unlink(missing_ok=True)
            (auth_dir / sm.PUBLISH_COMPOSE_SNAP).unlink(missing_ok=True)
            sm._remove_publish_snaps(auth_dir)

            # (c2) Rotate k2->k1 via prepare_dlwb_override so live key bytes match prior k1 and live generation
            # still matches prior_gen, while .otp-key.owner.json belongs to a later writer: replay must refuse.
            rc_k1_ovr, info_k1_ovr = compose_gen.prepare_dlwb_override(
                k1_restore_state, root / "other_k1.yml", probe_ports=False
            )
            self.assertEqual(rc_k1_ovr, 0, info_k1_ovr)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            _reinstate_stale_tx()
            preserved_c2 = _snapshot_live_and_tx()
            with self.assertRaises(sm.Refusal) as stale_prior_owner_err:
                sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(stale_prior_owner_err.exception.code, "OTP_GENERATION_MISMATCH")
            for p_path, p_bytes in preserved_c2.items():
                self.assertEqual(p_path.read_bytes(), p_bytes, f"mutated {p_path} in case (c2)")
            (auth_dir / sm.PUBLISH_TX).unlink(missing_ok=True)
            (auth_dir / sm.PUBLISH_COMPOSE_SNAP).unlink(missing_ok=True)
            sm._remove_publish_snaps(auth_dir)

            # (d) Complete a fresh external reinstall using identical key bytes k2 and a different app secret,
            # then replay the captured stale k1->k2 journal: live generation + OTP ownership preflight must
            # refuse OTP_GENERATION_MISMATCH without modifying any live file or recovery evidence.
            same_k2_state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "secret-after-k2",
                    "ENTERPRISE_OTP_HMAC_KEY": k2,
                },
            )
            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(same_k2_state)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["FEISHU_APP_SECRET"], "secret-after-k2")
            _reinstate_stale_tx()
            preserved_d = _snapshot_live_and_tx()
            with self.assertRaises(sm.Refusal) as stale_same_err:
                sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(stale_same_err.exception.code, "OTP_GENERATION_MISMATCH")
            rc_blk_d, info_blk_d = compose_gen.prepare_dlwb_override(
                same_k2_state, root / "blocked_same_k2.yml", probe_ports=False
            )
            self.assertEqual(rc_blk_d, 2)
            self.assertEqual(info_blk_d["error"].code, "OTP_GENERATION_MISMATCH")
            self.assertFalse((root / "blocked_same_k2.yml").exists())
            for p_path, p_bytes in preserved_d.items():
                self.assertEqual(p_path.read_bytes(), p_bytes, f"mutated {p_path} in case (d)")
            (auth_dir / sm.PUBLISH_TX).unlink(missing_ok=True)
            (auth_dir / sm.PUBLISH_COMPOSE_SNAP).unlink(missing_ok=True)
            sm._remove_publish_snaps(auth_dir)

            # (e) Complete a fresh external reinstall using a different key k3 and a different app secret,
            # then replay the captured stale k1->k2 journal: must refuse OTP_GENERATION_MISMATCH byte-preservingly.
            k3 = _b64url(b"\x98" * 32)
            diff_k3_state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "secret-after-k3",
                    "ENTERPRISE_OTP_HMAC_KEY": k3,
                },
            )
            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(diff_k3_state)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k3)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["FEISHU_APP_SECRET"], "secret-after-k3")
            _reinstate_stale_tx()
            preserved_e = _snapshot_live_and_tx()
            with self.assertRaises(sm.Refusal) as stale_diff_err:
                sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(stale_diff_err.exception.code, "OTP_GENERATION_MISMATCH")
            for p_path, p_bytes in preserved_e.items():
                self.assertEqual(p_path.read_bytes(), p_bytes, f"mutated {p_path} in case (e)")
            (auth_dir / sm.PUBLISH_TX).unlink(missing_ok=True)
            (auth_dir / sm.PUBLISH_COMPOSE_SNAP).unlink(missing_ok=True)
            sm._remove_publish_snaps(auth_dir)

    def test_dl28_disabled_override_chmod_failure_preserves_prior_dest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            dest = deploy_dir / "override.yml"
            dest.write_text("old-override\n", encoding="utf-8")
            os.chmod(dest, 0o600)
            meta_file = deploy_dir / "absent-meta.json"
            disabled_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "megaui.feishu.enabled": False,
                }
            )
            real_chmod = os.chmod

            def fail_dest_chmod(path, mode, *args, **kwargs):
                if Path(path) == dest:
                    raise OSError("simulated post-replace dest chmod failure")
                return real_chmod(path, mode, *args, **kwargs)

            with mock.patch("os.chmod", side_effect=fail_dest_chmod):
                rc, info = compose_gen.prepare_dlwb_override(
                    disabled_state, dest, probe_ports=False, otp_meta_out=meta_file
                )
            self.assertEqual(rc, 0, info)
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
            self.assertTrue(meta_file.is_file())

            dest.write_text("old-override\n", encoding="utf-8")
            os.chmod(dest, 0o600)
            meta_file.unlink()
            tmp_chmod_faulted = [False]

            def fail_tmp_chmod(path, mode, *args, **kwargs):
                if not tmp_chmod_faulted[0] and Path(path).parent == dest.parent and Path(path) != dest:
                    tmp_chmod_faulted[0] = True
                    raise OSError("simulated temp chmod failure")
                return real_chmod(path, mode, *args, **kwargs)

            with mock.patch("os.chmod", side_effect=fail_tmp_chmod):
                rc_err, info_err = compose_gen.prepare_dlwb_override(
                    disabled_state, dest, probe_ports=False, otp_meta_out=meta_file
                )
            self.assertEqual(rc_err, 2, info_err)
            self.assertFalse(meta_file.exists())
            self.assertEqual(dest.read_text(encoding="utf-8"), "old-override\n")

            # Post-replace failure with otp_meta_out=None must snapshot prior dest and restore both bytes and mode.
            dest.write_text("old-override\n", encoding="utf-8")
            os.chmod(dest, 0o640)
            real_replace = os.replace
            post_replace_faulted = [False]

            def fail_after_dest_replace(src, dst):
                real_replace(src, dst)
                if (
                    not post_replace_faulted[0]
                    and Path(dst).resolve() == dest.resolve()
                    and ".rollback-" not in str(src)
                ):
                    post_replace_faulted[0] = True
                    raise OSError("simulated post-replace fsync failure")

            with mock.patch("os.replace", side_effect=fail_after_dest_replace):
                rc_post, info_post = compose_gen.prepare_dlwb_override(
                    disabled_state, dest, probe_ports=False, otp_meta_out=None
                )
            self.assertTrue(post_replace_faulted[0])
            self.assertEqual(rc_post, 2, info_post)
            self.assertEqual(dest.read_bytes(), b"old-override\n")
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o640)

    def test_dl28_external_reinstall_interruption_windows_and_repeated_reconcile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            base_cli = {
                "deployment.non_interactive": True,
                "deployment.mode": "megaui",
                "deployment.deploy_dir": str(deploy_dir),
                "deployment.project_name": "extproj",
                "access.scope": "local",
                "database.mode": "external",
                "compose.file": str(compose_path),
                **ext_urls,
            }
            k1 = _b64url(b"\xa1" * 32)
            k2 = _b64url(b"\xa2" * 32)
            state1 = schema.load_state(
                cli_values=base_cli,
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                    "ENTERPRISE_OTP_HMAC_KEY": k1,
                },
            )
            state2 = schema.load_state(
                cli_values=base_cli,
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                    "ENTERPRISE_OTP_HMAC_KEY": k2,
                },
            )
            plan = sm.external_plan(state1["values"], "megaui")
            plan["web_exists"] = False
            plan["migrator_probed"] = False

            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(state1)

            otp_file = compose_gen.dl28_otp_key_path(auth_dir)
            live_compose = auth_dir / "deploy-local.compose.yml"
            prior_gen = sm._read_generation(auth_dir)
            self.assertIs(prior_gen.get("complete"), True)
            self.assertTrue(bool(prior_gen.get("publication_id")))

            # Window 1: hard stop (os._exit) after OTP key write (k1 -> k2) and BEFORE live publish marks generation incomplete.
            win1_ops = json.dumps([
                ["cli_flag", ["deployment.non_interactive", True]],
                ["cli_flag", ["deployment.mode", "megaui"]],
                ["cli_flag", ["deployment.deploy_dir", str(deploy_dir)]],
                ["cli_flag", ["deployment.project_name", "extproj"]],
                ["set", "access.scope=local"],
                ["set", "database.mode=external"],
                ["set", f"compose.file={compose_path}"],
                *[
                    ["set", f"{k}={v}"]
                    for k, v in ext_urls.items()
                ],
            ])
            # Pass external DSNs via cli_values in child script so secret keys bypass --set restriction.
            win1_cli_vals = json.dumps(base_cli)
            win1_env = {
                **{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")},
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_demo",
                "FEISHU_APP_SECRET": "demo-secret",
                "ENTERPRISE_OTP_HMAC_KEY": k2,
            }
            win1_script = (
                "import copy, json, os, sys\n"
                "from pathlib import Path\n"
                "from unittest import mock\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from deploy_local.py import options_schema as schema, secrets_mgr as sm\n"
                "auth_dir = Path(sys.argv[2])\n"
                "stock_model = json.loads(sys.argv[3])\n"
                "base_cli = json.loads(sys.argv[4])\n"
                "st = schema.load_state(cli_values=base_cli, environ=os.environ)\n"
                "plan = sm.external_plan(st['values'], 'megaui')\n"
                "plan['web_exists'] = False\n"
                "plan['migrator_probed'] = False\n"
                "def fake_quiet(cmd, *_a, **_kw):\n"
                "    if cmd[:2] == ['docker', 'compose'] and '--format' in cmd:\n"
                "        return json.dumps(stock_model)\n"
                "    return ''\n"
                "real_pub = sm.publish\n"
                "def crash_pub(p_root, p_env, **kw):\n"
                "    if Path(p_root) == auth_dir and kw.get('mark_complete') is False:\n"
                "        os._exit(91)\n"
                "    return real_pub(p_root, p_env, **kw)\n"
                "with (\n"
                "    mock.patch.object(sm, '_verify_external_with_migrator', return_value=copy.deepcopy(plan)),\n"
                "    mock.patch.object(sm, 'quiet', side_effect=fake_quiet),\n"
                "    mock.patch.object(sm, 'inspect_model_storage', return_value=False),\n"
                "    mock.patch.object(sm, '_excluded_external_container_ids', return_value=[]),\n"
                "    mock.patch.object(sm, 'publish', side_effect=crash_pub),\n"
                "):\n"
                "    sm.install_external_from_state(st)\n"
            )
            win1_proc = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    win1_script,
                    str(ROOT / "scripts"),
                    str(auth_dir),
                    json.dumps(stock_model),
                    win1_cli_vals,
                ],
                env=win1_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(win1_proc.returncode, 91, win1_proc.stderr)

            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertIs(sm._read_generation(auth_dir).get("complete"), True)
            self.assertTrue((auth_dir / sm.PUBLISH_TX).is_file())
            tx1 = json.loads((auth_dir / sm.PUBLISH_TX).read_text(encoding="utf-8"))
            self.assertNotEqual(tx1["publication_id"], prior_gen["publication_id"])
            with self.assertRaisesRegex(sm.Refusal, "^UNMANAGED_VOLUME$"):
                sm._validate_publish_tx_read_only(auth_dir, live_compose)

            sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())
            sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)

            # Window 2: Compose write fails once, _restore_live_generation completes (restoring complete=True prior gen),
            # then interruption hits before _restore_external_otp_key.
            real_atomic_write = sm.atomic_write
            failed_compose_once = [False]

            def fail_live_compose_once(path, text):
                if not failed_compose_once[0] and Path(path) == live_compose:
                    failed_compose_once[0] = True
                    raise OSError("simulated compose write failure")
                return real_atomic_write(path, text)

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=AssertionError("docker compose up must not run")),
                mock.patch.object(sm, "atomic_write", side_effect=fail_live_compose_once),
                mock.patch.object(sm, "_restore_external_otp_key", side_effect=SystemExit(92)),
            ):
                with self.assertRaises(SystemExit) as ctx2:
                    sm.install_external_from_state(state2)
                self.assertEqual(ctx2.exception.code, 92)

            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertIs(sm._read_generation(auth_dir).get("complete"), True)
            self.assertTrue((auth_dir / sm.PUBLISH_TX).is_file())
            tx2 = json.loads((auth_dir / sm.PUBLISH_TX).read_text(encoding="utf-8"))
            self.assertEqual(tx2["phase"], "rolling_back")
            with self.assertRaisesRegex(sm.Refusal, "^UNMANAGED_VOLUME$"):
                sm._validate_publish_tx_read_only(auth_dir, live_compose)

            # Interrupt reconciliation itself before OTP key restore, then repeat reconciliation cleanly.
            with mock.patch.object(sm, "_restore_external_otp_key", side_effect=SystemExit(93)):
                with self.assertRaises(SystemExit) as ctx3:
                    sm._reconcile_interrupted_publication(auth_dir, live_compose)
                self.assertEqual(ctx3.exception.code, 93)
            self.assertTrue((auth_dir / sm.PUBLISH_TX).is_file())
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k2)

            sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())
            self.assertFalse((auth_dir / sm.PUBLISH_COMPOSE_SNAP).exists())
            self.assertFalse((auth_dir / sm.PUBLISH_SNAP_DIR).exists())
            sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)

            # Window 3: crash during _restore_live_generation leaving PUBLISH_TX phase='rolling_back' AND
            # a complete=True generation sharing the same publication_id; reconcile must roll back, not commit.
            real_sync_dir = sm.sync_dir
            win3_sync_faulted = [False]

            def fail_sync_after_gen_write(path):
                real_sync_dir(path)
                if not win3_sync_faulted[0] and Path(path) == auth_dir:
                    cur_gen = sm._read_generation(auth_dir)
                    if (
                        isinstance(cur_gen, dict)
                        and cur_gen.get("complete") is True
                        and cur_gen.get("publication_id") != prior_gen["publication_id"]
                    ):
                        win3_sync_faulted[0] = True
                        raise OSError("simulated post-gen sync_dir failure")

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=AssertionError("docker compose up must not run")),
                mock.patch.object(sm, "sync_dir", side_effect=fail_sync_after_gen_write),
                mock.patch.object(sm, "_restore_live_generation", side_effect=SystemExit(94)),
            ):
                with self.assertRaises(SystemExit) as ctx4:
                    sm.install_external_from_state(state2)
                self.assertEqual(ctx4.exception.code, 94)

            self.assertTrue(win3_sync_faulted[0])
            tx3 = json.loads((auth_dir / sm.PUBLISH_TX).read_text(encoding="utf-8"))
            gen3 = sm._read_generation(auth_dir)
            self.assertEqual(tx3["phase"], "rolling_back")
            self.assertIs(gen3.get("complete"), True)
            self.assertEqual(gen3.get("publication_id"), tx3["publication_id"])
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k2)

            sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)
            self.assertEqual(sm._read_generation(auth_dir).get("publication_id"), prior_gen["publication_id"])
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())

    def test_dl28_external_rerun_retires_disabled_feishu_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            min_compose = root / "ext-min.json"
            full_compose = root / "ext-full.json"

            def make_model(web_env):
                return {
                    "name": "extproj",
                    "services": {
                        "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                        "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                        "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                        "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                        **upgrade_jobs("genedna/mega2:latest"),
                        "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                        "megaui-next": {"image": "genedna/megaui:latest", "environment": web_env},
                        "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                        "website-db-init": {
                            "image": "genedna/megaui-db-init:latest",
                            "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                            "environment": {},
                        },
                    },
                }

            min_model = make_model({"PORT": "7001"})
            full_model = make_model({
                "PORT": "7001",
                "EMAIL_PROVIDER": "smtp",
                "APP_BASE_URL": "http://127.0.0.1:7001",
                "DATABASE_URL": "postgres://ui:pw@db.example:5432/megaui",
                "AUTH_PROVIDER": "feishu",
            })
            min_compose.write_text(json.dumps(min_model, indent=2), encoding="utf-8")
            full_compose.write_text(json.dumps(full_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            base_cli = {
                "deployment.non_interactive": True,
                "deployment.mode": "megaui",
                "deployment.deploy_dir": str(deploy_dir),
                "deployment.project_name": "extproj",
                "access.scope": "local",
                "database.mode": "external",
                **ext_urls,
            }
            state_on = schema.load_state(
                cli_values={**base_cli, "compose.file": str(min_compose)},
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                },
            )
            plan = sm.external_plan(state_on["values"], "megaui")
            plan["web_exists"] = True
            plan["migrator_probed"] = False

            def run_install(st, model_obj):
                def fake_quiet(cmd, *_args, **_kwargs):
                    if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                        return json.dumps(model_obj)
                    return ""

                with (
                    mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                    mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                    mock.patch.object(sm, "inspect_model_storage", return_value=False),
                    mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                    mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                    mock.patch.object(sm, "_persist_external_topology_state"),
                ):
                    sm.install_external_from_state(st)

            run_install(state_on, min_model)
            otp_file = compose_gen.dl28_otp_key_path(auth_dir)
            k1 = otp_file.read_text(encoding="utf-8").strip()
            web_env1 = sm.read_env(auth_dir / "megaui-next.env")
            self.assertEqual(web_env1["FEISHU_APP_ID"], "cli_demo")
            self.assertEqual(web_env1["FEISHU_APP_SECRET"], "demo-secret")
            self.assertEqual(web_env1["ENTERPRISE_OTP_HMAC_KEY"], k1)

            rerun = schema.load_state(cli_values={**base_cli, "compose.file": str(full_compose)}, environ={})
            run_install(rerun, full_model)
            web = sm.read_env(auth_dir / "megaui-next.env")
            self.assertTrue({"FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"}.isdisjoint(web))
            published_rerun = json.loads((auth_dir / "deploy-local.compose.yml").read_text(encoding="utf-8"))
            published_rerun_web = published_rerun["services"]["megaui-next"]["environment"]
            self.assertNotIn("AUTH_PROVIDER", published_rerun_web)
            self.assertNotIn("AUTH_MODE", published_rerun_web)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)

            run_install(state_on, min_model)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)

            # Rerun with minimal PORT-only source and environ={} (no Feishu inputs).
            state_min_rerun = schema.load_state(
                cli_values={**base_cli, "compose.file": str(min_compose)},
                environ={},
            )
            run_install(state_min_rerun, min_model)
            web_env2 = sm.read_env(auth_dir / "megaui-next.env")
            for removed_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(removed_key, web_env2)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)

            # Re-enable Feishu to restore all three keys, then test full source + explicit megaui.feishu.enabled=False.
            run_install(state_on, min_model)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)

            state_full_off = schema.load_state(
                cli_values={**base_cli, "compose.file": str(full_compose), "megaui.feishu.enabled": False},
                environ={},
            )
            run_install(state_full_off, full_model)
            web_env3 = sm.read_env(auth_dir / "megaui-next.env")
            for removed_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(removed_key, web_env3)
            published_full = json.loads((auth_dir / "deploy-local.compose.yml").read_text(encoding="utf-8"))
            self.assertNotIn("AUTH_PROVIDER", published_full["services"]["megaui-next"]["environment"])
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)

    def test_dl28_disabled_external_install_serializes_with_compose_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            min_compose = root / "ext-min.json"
            full_compose = root / "ext-full.json"

            def make_model(web_env):
                return {
                    "name": "extproj",
                    "services": {
                        "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                        "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                        "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                        "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                        **upgrade_jobs("genedna/mega2:latest"),
                        "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                        "megaui-next": {"image": "genedna/megaui:latest", "environment": web_env},
                        "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                        "website-db-init": {
                            "image": "genedna/megaui-db-init:latest",
                            "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                            "environment": {},
                        },
                    },
                }

            min_model = make_model({"PORT": "7001"})
            full_model = make_model({
                "PORT": "7001",
                "EMAIL_PROVIDER": "smtp",
                "APP_BASE_URL": "http://127.0.0.1:7001",
                "DATABASE_URL": "postgres://ui:pw@db.example:5432/megaui",
                "AUTH_PROVIDER": "feishu",
            })
            min_compose.write_text(json.dumps(min_model, indent=2), encoding="utf-8")
            full_compose.write_text(json.dumps(full_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            base_cli = {
                "deployment.non_interactive": True,
                "deployment.mode": "megaui",
                "deployment.deploy_dir": str(deploy_dir),
                "deployment.project_name": "extproj",
                "access.scope": "local",
                "database.mode": "external",
                **ext_urls,
            }
            state_on = schema.load_state(
                cli_values={**base_cli, "compose.file": str(min_compose)},
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                },
            )
            state_off = schema.load_state(
                cli_values={**base_cli, "compose.file": str(full_compose), "megaui.feishu.enabled": False},
                environ={},
            )
            writer_b_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "megaui.feishu.enabled": False,
                }
            )
            plan = sm.external_plan(state_on["values"], "megaui")
            plan["web_exists"] = True
            plan["migrator_probed"] = False

            def fake_quiet_for(model_obj):
                def _quiet(cmd, *_args, **_kwargs):
                    if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                        return json.dumps(model_obj)
                    return ""
                return _quiet

            def run_install(st, model_obj):
                with (
                    mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                    mock.patch.object(sm, "quiet", side_effect=fake_quiet_for(model_obj)),
                    mock.patch.object(sm, "inspect_model_storage", return_value=False),
                    mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                    mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                    mock.patch.object(sm, "_persist_external_topology_state"),
                ):
                    sm.install_external_from_state(st)

            run_install(state_on, min_model)
            otp_file = compose_gen.dl28_otp_key_path(auth_dir)
            k1 = otp_file.read_text(encoding="utf-8").strip()
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["FEISHU_APP_ID"], "cli_demo")

            # 1) Cross-thread contention: writer A pauses right after sm.publish returns (PUBLISH_TX active,
            # generation incomplete, web env omits Feishu). Writer B (prepare_dlwb_override) must wait until
            # A finishes, then complete cleanly without rolling A back.
            a_paused = threading.Event()
            b_started = threading.Event()
            b_done = threading.Event()
            events = []
            b_result = {}
            b_out = root / "writer_b_override.yml"
            real_publish = sm.publish

            def pause_after_live_publish(p_root, p_env, **kw):
                res = real_publish(p_root, p_env, **kw)
                if Path(p_root) == auth_dir and kw.get("mark_complete") is False:
                    self.assertTrue((auth_dir / sm.PUBLISH_TX).is_file())
                    self.assertIs(sm._read_generation(auth_dir).get("complete"), False)
                    cur_web = sm.read_env(auth_dir / "megaui-next.env")
                    self.assertTrue(
                        {"FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"}.isdisjoint(cur_web)
                    )
                    events.append("a_paused")
                    a_paused.set()
                    self.assertTrue(b_started.wait(timeout=5.0))
                    threading.Event().wait(0.15)
                    self.assertFalse(b_done.is_set(), "writer B must wait while A holds publication locks")
                    events.append("a_resumed")
                return res

            def run_writer_b():
                b_started.set()
                events.append("b_call")
                rc_b, info_b = compose_gen.prepare_dlwb_override(writer_b_state, b_out, probe_ports=False)
                b_result["rc"] = rc_b
                b_result["info"] = info_b
                events.append("b_done")
                b_done.set()

            t_b = threading.Thread(target=run_writer_b)

            def launch_b():
                self.assertTrue(a_paused.wait(timeout=5.0))
                t_b.start()

            t_waiter = threading.Thread(target=launch_b)
            t_waiter.start()
            try:
                with (
                    mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                    mock.patch.object(sm, "quiet", side_effect=fake_quiet_for(full_model)),
                    mock.patch.object(sm, "inspect_model_storage", return_value=False),
                    mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                    mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                    mock.patch.object(sm, "_persist_external_topology_state"),
                    mock.patch.object(sm, "publish", side_effect=pause_after_live_publish),
                ):
                    sm.install_external_from_state(state_off)
                events.append("a_exited")
            finally:
                t_waiter.join(timeout=5.0)
                t_b.join(timeout=15.0)

            self.assertEqual(b_result.get("rc"), 0, b_result.get("info"))
            self.assertLess(events.index("a_exited"), events.index("b_done"))
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())
            gen_after = sm._read_generation(auth_dir)
            self.assertIs(gen_after.get("complete"), True)
            self.assertEqual(gen_after.get("database_mode"), "external")
            web_after = sm.read_env(auth_dir / "megaui-next.env")
            for removed_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(removed_key, web_after)
            comp_after = json.loads((auth_dir / "deploy-local.compose.yml").read_text(encoding="utf-8"))
            self.assertNotIn("AUTH_PROVIDER", comp_after["services"]["megaui-next"]["environment"])
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)
            self.assertTrue(b_out.is_file())

            # 2) Same-thread re-entry during active disabled publication refuses instead of deadlocking or rolling back.
            run_install(state_on, min_model)
            same_b_out = root / "same_thread_b.yml"
            same_b_res = {}

            def refuse_same_thread_b(p_root, p_env, **kw):
                res = real_publish(p_root, p_env, **kw)
                if Path(p_root) == auth_dir and kw.get("mark_complete") is False:
                    rc_s, info_s = compose_gen.prepare_dlwb_override(writer_b_state, same_b_out, probe_ports=False)
                    same_b_res["rc"] = rc_s
                    same_b_res["info"] = info_s
                return res

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet_for(full_model)),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
                mock.patch.object(sm, "publish", side_effect=refuse_same_thread_b),
            ):
                sm.install_external_from_state(state_off)

            self.assertEqual(same_b_res.get("rc"), 2)
            self.assertEqual(same_b_res["info"]["error"].code, "OTP_GENERATION_MISMATCH")
            self.assertFalse(same_b_out.exists())
            web_final = sm.read_env(auth_dir / "megaui-next.env")
            for removed_key in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY"):
                self.assertNotIn(removed_key, web_final)

    def test_dl28_legacy_persisted_feishu_client_id_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            state_path = deploy_dir / "deploy-state.json"
            legacy_doc = {
                "schema_version": 1,
                "values": {
                    "feishu.enabled": True,
                    "feishu.client_id": "cli_legacy",
                },
            }
            state_path.write_text(json.dumps(legacy_doc), encoding="utf-8")
            os.chmod(state_path, 0o600)

            # 1. schema.read_saved_values
            saved_vals = schema.read_saved_values(state_path)
            self.assertEqual(saved_vals, {"megaui.feishu.enabled": True, "megaui.feishu.app_id": "cli_legacy"})

            # 2. config_loader.load_state + higher-precedence override + persistent_state drop + redaction
            loaded = config_loader.load_state(saved_path=state_path, environ={"FEISHU_APP_SECRET": "sec_val"})
            self.assertEqual(loaded["values"]["megaui.feishu.app_id"], "cli_legacy")
            self.assertEqual(loaded["values"]["feishu.client_id"], "cli_legacy")
            self.assertEqual(loaded["provenance"]["megaui.feishu.app_id"], "saved")
            persisted = schema.persistent_state(loaded)
            self.assertEqual(persisted, {"megaui.feishu.enabled": True})
            self.assertNotIn("feishu.client_id", persisted)
            self.assertNotIn("megaui.feishu.app_id", persisted)
            redacted_doc = schema.state_document(loaded)
            self.assertEqual(redacted_doc["values"]["megaui.feishu.app_id"], schema.REDACTED)
            self.assertEqual(redacted_doc["values"]["feishu.client_id"], schema.REDACTED)

            overridden = config_loader.load_state(
                saved_path=state_path,
                environ={"FEISHU_APP_ID": "env_wins", "FEISHU_APP_SECRET": "sec_val"},
            )
            self.assertEqual(overridden["values"]["megaui.feishu.app_id"], "env_wins")
            self.assertEqual(overridden["provenance"]["megaui.feishu.app_id"], "env")

            # 3. compose_gen._load_port_state_document
            port_state = schema._blank_state()
            compose_gen._load_port_state_document(port_state, str(state_path))
            self.assertEqual(port_state["values"]["megaui.feishu.enabled"], True)
            self.assertEqual(port_state["values"]["megaui.feishu.app_id"], "cli_legacy")
            self.assertEqual(port_state["provenance"]["megaui.feishu.app_id"], "saved")

            # 4. Bundled CLI --print-config + plaintext --set feishu.client_id refusal
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY",
                )
            }
            clean_env.update({
                "TMPDIR": str(root),
                "HOME": str(root),
                "MEGA2_DEPLOY_LANG": "en",
                "FEISHU_APP_SECRET": "sec_val",
            })
            cli_proc = subprocess.run(
                [str(DEPLOY), "--print-config", "--set", f"deployment.deploy_dir={deploy_dir}"],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(cli_proc.returncode, 0, cli_proc.stdout + cli_proc.stderr)
            self.assertNotIn("cli_legacy", cli_proc.stdout + cli_proc.stderr)
            cli_doc = json.loads(cli_proc.stdout)
            self.assertEqual(cli_doc["values"]["megaui.feishu.enabled"], True)
            self.assertEqual(cli_doc["values"]["megaui.feishu.app_id"], schema.REDACTED)
            self.assertEqual(cli_doc["values"]["feishu.client_id"], schema.REDACTED)

            set_proc = subprocess.run(
                [str(DEPLOY), "--set", "feishu.client_id=cli_x", "--print-config"],
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(set_proc.returncode, 2)
            self.assertEqual(json.loads(set_proc.stderr)["error"]["code"], "SECRET_PLAINTEXT_FORBIDDEN")

            # 5. Fail closed on invalid type / control chars across all 3 readers, and reject canonical app_id in saved state.
            for bad_val, expected_code in ((123, "INVALID_VALUE"), ("cli_\nlegacy", "CONTROL_CHARACTER")):
                state_path.write_text(
                    json.dumps({"schema_version": 1, "values": {"feishu.client_id": bad_val}}),
                    encoding="utf-8",
                )
                with self.assertRaises(schema.ConfigError) as e_read:
                    schema.read_saved_values(state_path)
                self.assertEqual(e_read.exception.code, expected_code)
                with self.assertRaises(schema.ConfigError) as e_load:
                    config_loader.load_state(saved_path=state_path, environ={})
                self.assertEqual(e_load.exception.code, expected_code)
                with self.assertRaises(schema.ConfigError) as e_port:
                    compose_gen._load_port_state_document(schema._blank_state(), str(state_path))
                self.assertEqual(e_port.exception.code, expected_code)

            state_path.write_text(
                json.dumps({"schema_version": 1, "values": {"megaui.feishu.app_id": "cli_x"}}),
                encoding="utf-8",
            )
            with self.assertRaises(schema.ConfigError) as e_nonpersist:
                schema.read_saved_values(state_path)
            self.assertEqual(e_nonpersist.exception.code, "UNKNOWN_SAVED_OPTION")

    def test_dl28_compose_up_stderr_redacts_escaped_and_overlapping_secrets(self):
        escaped_out = sm._format_compose_up_stderr(
            'FEISHU_APP_SECRET: "APPSEC_Y$$z"\nescaped APPSEC_Y$$z end\nraw APPSEC_Y$z end\n',
            secrets=["APPSEC_Y$z"],
        )
        self.assertNotIn("APPSEC_Y", escaped_out)
        self.assertNotIn("$$z", escaped_out)
        self.assertNotIn("$z", escaped_out)
        self.assertIn("FEISHU_APP_SECRET: <redacted>", escaped_out)
        self.assertIn("escaped <redacted> end", escaped_out)
        self.assertIn("raw <redacted> end", escaped_out)

        overlap_out = sm._format_compose_up_stderr("ABCDEFGH", secrets=["ABCDEF", "DEFGH"])
        self.assertEqual(overlap_out, "<redacted>")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            app_f = root / "app.dsn"
            adm_f = root / "adm.dsn"
            ui_f = root / "ui.dsn"
            mig_f = root / "mig.dsn"
            dbadm_f = root / "dbadm.dsn"
            id_f = root / "feishu.id"
            sec_f = root / "feishu.sec"
            ai_f = root / "ai.key"
            for p, content in (
                (app_f, "postgres://m2:secretpw@db.example:5432/mega2?sslmode=require\n"),
                (adm_f, "postgres://adm:secretpw@db.example:5432/postgres?sslmode=require\n"),
                (ui_f, "postgres://ui:secretpw@db.example:5432/megaui?sslmode=require\n"),
                (mig_f, "postgres://mig:secretpw@db.example:5432/megaui?sslmode=require\n"),
                (dbadm_f, "postgres://dbadm:secretpw@db.example:5432/postgres?sslmode=require\n"),
                (id_f, "ABCDEF\n"),
                (sec_f, "APPSEC_Y$z\n"),
                (ai_f, "DEFGH\n"),
            ):
                p.write_text(content, encoding="utf-8")
                os.chmod(p, 0o600)

            plan = sm.external_plan(
                {
                    "database.external_admin_url": adm_f.read_text().strip(),
                    "database.external_mega2_url": app_f.read_text().strip(),
                    "database.external_megaui_url": ui_f.read_text().strip(),
                    "database.external_migrator_url": mig_f.read_text().strip(),
                    "database.external_db_init_admin_url": dbadm_f.read_text().strip(),
                },
                "megaui",
            )
            plan["web_exists"] = True
            plan["migrator_probed"] = False

            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            def fail_compose_up(cmd, **_kwargs):
                raise subprocess.CalledProcessError(
                    1,
                    cmd,
                    stderr=b'FEISHU_APP_SECRET: "APPSEC_Y$$z"\noverlap=ABCDEFGH\n',
                )

            cli_args = [
                "--non-interactive",
                "--deploy-dir", str(deploy_dir),
                "-p", "extproj",
                "--mode", "megaui",
                "--set", "database.mode=external",
                "--set", "access.scope=local",
                "--set", f"compose.file={compose_path}",
                "--set", "megaui.feishu.enabled=true",
                "--secret-file", f"database.external_admin_url={adm_f}",
                "--secret-file", f"database.external_mega2_url={app_f}",
                "--secret-file", f"database.external_megaui_url={ui_f}",
                "--secret-file", f"database.external_migrator_url={mig_f}",
                "--secret-file", f"database.external_db_init_admin_url={dbadm_f}",
            ]
            sm_env = {
                "FEISHU_APP_ID": "ABCDEF",
                "FEISHU_APP_SECRET": "APPSEC_Y$z",
                "MEGA2_AI_API_KEY": "DEFGH",
            }
            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, sm_env, clear=False),
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=fail_compose_up),
                contextlib.redirect_stderr(err_buf),
            ):
                rc = sm.main(cli_args)
            self.assertEqual(rc, 2)
            err_payload = json.loads(err_buf.getvalue())
            self.assertEqual(err_payload["error"]["code"], "COMPOSE_UP_FAILED")
            msg = err_payload["error"]["message"]
            self.assertNotIn("APPSEC_Y", msg)
            self.assertNotIn("ABCDEF", msg)
            self.assertNotIn("DEFGH", msg)
            self.assertIn("FEISHU_APP_SECRET: <redacted>", msg)
            self.assertIn("overlap=<redacted>", msg)

            app_args = [
                "--non-interactive",
                "--mode", "megaui",
                "--set", f"deployment.deploy_dir={deploy_dir}",
                "--set", "deployment.project_name=extproj",
                "--set", "database.mode=external",
                "--set", "access.scope=local",
                "--set", f"compose.file={compose_path}",
                "--set", "megaui.feishu.enabled=true",
                "--secret-file", f"database.external_admin_url={adm_f}",
                "--secret-file", f"database.external_mega2_url={app_f}",
                "--secret-file", f"database.external_megaui_url={ui_f}",
                "--secret-file", f"database.external_migrator_url={mig_f}",
                "--secret-file", f"database.external_db_init_admin_url={dbadm_f}",
                "--secret-file", f"megaui.feishu.app_id={id_f}",
                "--secret-file", f"megaui.feishu.app_secret={sec_f}",
                "--secret-file", f"ai.api_key={ai_f}",
            ]
            app_out, app_err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=fail_compose_up),
            ):
                rc_app = app.cli_main(app_args, environ={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root), "TMPDIR": str(root)}, stdout=app_out, stderr=app_err)
            self.assertEqual(rc_app, 2)
            app_payload = json.loads(app_err.getvalue())
            self.assertEqual(app_payload["error"]["code"], "COMPOSE_UP_FAILED")
            app_msg = app_payload["error"]["message"]
            self.assertNotIn("APPSEC_Y", app_msg)
            self.assertNotIn("ABCDEF", app_msg)
            self.assertNotIn("DEFGH", app_msg)
            self.assertIn("FEISHU_APP_SECRET: <redacted>", app_msg)
            self.assertIn("overlap=<redacted>", app_msg)

    def test_dl28_auth_mode_legacy_contract_and_rejects_standard(self):
        self.assertEqual(schema.OPTIONS[schema.AUTH_MODE]["default"], "legacy")
        self.assertEqual(schema.OPTIONS[schema.AUTH_MODE]["choices"], ["legacy", "enterprise"])

        for bad_kwargs in (
            {"cli_values": {"deployment.mode": "megaui", "megaui.auth.mode": "standard"}, "environ": {}},
            {"cli_values": {"deployment.mode": "megaui"}, "environ": {"MEGA2_AUTH_MODE": "standard"}},
            {"cli_values": {"deployment.mode": "megaui", "megaui.auth.mode": "enterprise"}, "environ": {}},
            {"cli_values": {"deployment.mode": "megaui"}, "environ": {"MEGA2_AUTH_MODE": "enterprise"}},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(schema.ConfigError) as exc_ctx:
                    schema.load_state(**bad_kwargs)
                self.assertEqual(exc_ctx.exception.code, "INVALID_VALUE")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            auth = root / "secrets" / "mega2"
            disabled_state = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                    "megaui.feishu.enabled": False,
                },
                environ={},
            )
            off_env = compose_gen.dl28_megaui_env(disabled_state)
            self.assertEqual(off_env.get("AUTH_MODE"), "legacy")
            self.assertEqual(off_env.get("AUTH_PROVIDER"), "")
            self.assertNotEqual(off_env.get("AUTH_MODE"), "standard")

            # Even if a saved or synthetic state has megaui.auth.mode=enterprise while Feishu is disabled,
            # dl28_megaui_env must never emit AUTH_MODE=enterprise without Feishu enabled.
            saved_enterprise_state = copy.deepcopy(disabled_state)
            saved_enterprise_state["values"][schema.AUTH_MODE] = "enterprise"
            saved_enterprise_state["provenance"][schema.AUTH_MODE] = "saved"
            self.assertEqual(compose_gen.dl28_megaui_env(saved_enterprise_state).get("AUTH_MODE"), "legacy")

            default_off_saved_ent = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(root),
                    "deployment.project_name": "mega2",
                },
                environ={},
            )
            default_off_saved_ent["values"][schema.AUTH_MODE] = "enterprise"
            default_off_saved_ent["provenance"][schema.AUTH_MODE] = "saved"
            self.assertNotIn("AUTH_MODE", compose_gen.dl28_megaui_env(default_off_saved_ent))

            # Published compose must strip stale AUTH_MODE=standard and never emit AUTH_MODE=standard.
            stale_model = compose_gen.build_model(disabled_state)
            compose_gen.apply_images(stale_model, disabled_state)
            stale_model["services"]["megaui-next"]["environment"].update(
                {"AUTH_PROVIDER": "feishu", "AUTH_MODE": "standard"}
            )
            published = sm.write_model(
                auth,
                stale_model,
                sm.service_env("megaui", sm.ensure_project_secrets(auth, mode="megaui")),
                disabled_state["values"],
                provenance=disabled_state["provenance"],
            )
            pub_doc = json.loads(published.read_text(encoding="utf-8"))
            pub_web = pub_doc["services"]["megaui-next"]["environment"]
            self.assertNotIn("AUTH_PROVIDER", pub_web)
            self.assertNotIn("AUTH_MODE", pub_web)

    def test_dl28_json_escaped_quotes_and_backslashes_redacted_everywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            shell_env = {
                key: value
                for key, value in os.environ.items()
                if key not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY", "NO_COLOR",
                )
            }
            shell_env.update({"TMPDIR": str(root), "HOME": str(root)})
            for secret_val in ('demo"quoted', r'demo\slash', 'demo$"q\\x'):
                line = json.dumps({"message": "provider rejected " + secret_val})
                with self.subTest(secret_val=secret_val):
                    formatted = sm._format_compose_up_stderr(line, secrets=[secret_val])
                    self.assertIn("<redacted>", formatted)
                    self.assertNotIn(json.dumps(secret_val)[1:-1], formatted)
                    self.assertNotIn("demo", formatted)
                    self.assertEqual(json.loads(formatted), {"message": "provider rejected <redacted>"})

                    stream_env = dict(shell_env)
                    stream_env["FEISHU_APP_SECRET"] = secret_val
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; printf "%s\\n" "$2" | dl28_redact_stream',
                            "bash",
                            str(DEPLOY),
                            line,
                        ],
                        env=stream_env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("<redacted>", proc.stdout)
                    self.assertNotIn(json.dumps(secret_val)[1:-1], proc.stdout)
                    self.assertNotIn("demo", proc.stdout)
                    self.assertEqual(json.loads(proc.stdout.strip()), {"message": "provider rejected <redacted>"})

    def test_dl28_disabled_writer_serializes_with_concurrent_first_enable_when_private_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for prior_exists in (True, False):
                with self.subTest(prior_exists=prior_exists):
                    deploy_dir = root / f"race_{prior_exists}"
                    deploy_dir.mkdir(mode=0o700)
                    dest = deploy_dir / "override.yml"
                    if prior_exists:
                        dest.write_text("old-override\n", encoding="utf-8")
                        os.chmod(dest, 0o600)
                    meta_file = deploy_dir / "disabled-meta.json"
                    disabled_state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(deploy_dir),
                            "megaui.feishu.enabled": False,
                        }
                    )
                    enabled_state = _megaui_state(
                        **{
                            "deployment.deploy_dir": str(deploy_dir),
                            "megaui.feishu.enabled": True,
                            "megaui.feishu.app_id": "cli_enable",
                            "megaui.feishu.app_secret": "sek_enable",
                        }
                    )
                    priv_dir = deploy_dir / "secrets" / "mega2" / "private"
                    self.assertFalse(priv_dir.parent.parent.exists())

                    a_in_meta = threading.Event()
                    b_started = threading.Event()
                    events = []
                    b_result = {}
                    real_write_meta = compose_gen._dl28_write_otp_meta

                    def pause_and_fail_meta(otp_meta_out, key_path, *, key_changed=False, payload=None):
                        if Path(otp_meta_out).resolve() == meta_file.resolve():
                            events.append("a_enter_meta")
                            a_in_meta.set()
                            b_started.wait(timeout=5.0)
                            # Give B a moment to reach the OTP lock; serialization must block B until A rolls back.
                            threading.Event().wait(0.15)
                            events.append("a_raise_meta")
                            raise OSError("simulated disabled metadata failure")
                        return real_write_meta(otp_meta_out, key_path, key_changed=key_changed, payload=payload)

                    def run_enabled_writer():
                        b_started.set()
                        events.append("b_call_commit")
                        rc_b, err_b = compose_gen.commit_images(enabled_state, dest)
                        events.append("b_done_commit")
                        b_result["rc"] = rc_b
                        b_result["err"] = err_b

                    with mock.patch.object(compose_gen, "_dl28_write_otp_meta", side_effect=pause_and_fail_meta):
                        t_b = threading.Thread(target=run_enabled_writer)
                        with self.assertRaises(OSError):
                            def run_a():
                                return compose_gen.prepare_dlwb_override(
                                    disabled_state, dest, probe_ports=False, otp_meta_out=meta_file
                                )

                            # Launch B as soon as A enters metadata write (after A wrote dest).
                            def waiter():
                                self.assertTrue(a_in_meta.wait(timeout=5.0))
                                t_b.start()

                            t_waiter = threading.Thread(target=waiter)
                            t_waiter.start()
                            try:
                                run_a()
                            finally:
                                events.append("a_exited")
                                t_waiter.join(timeout=5.0)
                                t_b.join(timeout=15.0)

                    self.assertEqual(b_result.get("rc"), 0, b_result.get("err"))
                    self.assertLess(events.index("a_exited"), events.index("b_done_commit"))
                    self.assertFalse(meta_file.exists())
                    self.assertTrue(dest.is_file())
                    dest_text = dest.read_text(encoding="utf-8")
                    self.assertIn("cli_enable", dest_text)
                    self.assertIn("sek_enable", dest_text)
                    self.assertIn('AUTH_PROVIDER: "feishu"', dest_text)
                    key_path = compose_gen.dl28_otp_key_path(deploy_dir / "secrets" / "mega2")
                    self.assertTrue(key_path.is_file())
                    self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
                    schema._dl28_assert_otp_key(key_path.read_text(encoding="utf-8").strip())
                    self.assertFalse((priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
                    self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())

    def test_dl28_ambient_feishu_enabled_wizard_rerun_with_saved_creds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_docker, 0o700)

            s1_compose = root / "s1-compose.yml"
            s1_compose.write_text(
                "name: s1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n",
                encoding="utf-8",
            )
            s1_base = {
                "name": "s1",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
                    "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
                },
            }
            (root / "s1_base.json").write_text(json.dumps(s1_base), encoding="utf-8")

            p1_compose = root / "p1-compose.yml"
            p1_compose.write_text(
                "name: p1\n"
                "services:\n"
                "  postgres:\n    network_mode: host\n    image: postgres:18.7-alpine3.24\n"
                "  redis:\n    network_mode: host\n    image: redis:8.10.1-alpine3.23\n"
                "  rustfs:\n    network_mode: host\n    image: rustfs/rustfs:1.0.7\n"
                "  rustfs-init:\n    network_mode: host\n    image: rustfs/rc:v0.1.38\n"
                "  mega2:\n    network_mode: host\n    image: genedna/mega2:latest\n"
                "  megaui-next:\n    network_mode: host\n    image: genedna/megaui:latest\n"
                "  megaui-collab:\n    network_mode: host\n    image: genedna/megaui-collab:latest\n"
                "  website-db-init:\n    network_mode: host\n    image: genedna/megaui-db-init:latest\n",
                encoding="utf-8",
            )
            p1_auth = deploy_dir / "secrets" / "p1"
            p1_auth.mkdir(parents=True, mode=0o700)
            p1_base = {
                "name": "p1",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
                    "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"network_mode": "host", "image": "genedna/megaui:latest", "environment": {}},
                    "megaui-collab": {"network_mode": "host", "image": "genedna/megaui-collab:latest", "environment": {}},
                    "website-db-init": {"network_mode": "host", "image": "genedna/megaui-db-init:latest", "environment": {}},
                },
            }
            (root / "p1_base.json").write_text(json.dumps(p1_base), encoding="utf-8")
            p1_saved_doc = json.loads(json.dumps(p1_base))
            p1_saved_doc["services"]["megaui-next"]["environment"] = {
                "AUTH_MODE": "enterprise",
                "AUTH_PROVIDER": "feishu",
            }
            (root / "p1_saved.json").write_text(json.dumps(p1_saved_doc), encoding="utf-8")
            (p1_auth / "deploy-local.compose.yml").write_text(json.dumps(p1_saved_doc), encoding="utf-8")
            os.chmod(p1_auth / "deploy-local.compose.yml", 0o600)
            (p1_auth / "megaui-next.env").write_text("FEISHU_APP_ID=cli_saved\nFEISHU_APP_SECRET=sek_saved\n", encoding="utf-8")
            os.chmod(p1_auth / "megaui-next.env", 0o600)

            base_env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET", "MEGA2_ENTERPRISE_OTP_HMAC_KEY",
                    "NO_COLOR",
                )
            }
            base_env.update({
                "PATH": str(bin_dir) + os.pathsep + base_env.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(tmp),
                "HOME": str(root),
                "MEGA2_DEPLOY_LANG": "en",
                "MEGA2_DEPLOY_DIR": str(deploy_dir),
            })

            for alias_var in ("FEISHU_ENABLED", "MEGA2_FEISHU_ENABLED"):
                for first in ("p1", "s1"):
                    with self.subTest(alias_var=alias_var, first=first):
                        env = dict(base_env)
                        env[alias_var] = "true"
                        tmp_sub = root / f"tmp_{alias_var}_{first}"
                        tmp_sub.mkdir(exist_ok=True)
                        script = (
                            'source "$1"; TEST_ROOT="$2"; TMP_DIR="$3"; FIRST="$4"; '
                            'HOST_OS=linux PLATFORM=linux STATE_DIR="$TEST_ROOT/deploy" DEPLOY_DIR="$TEST_ROOT/deploy" COMPOSE_DIR="$TEST_ROOT"; '
                            'docker() { '
                            '  if [[ "${1:-}" == volume && "${2:-}" == inspect ]]; then return 1; fi; '
                            '  return 0; '
                            '}; '
                            'docker_compose() { '
                            '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                            '    if [[ "$COMPOSE_FILE" == */p1-compose.yml ]]; then '
                            '      if [[ -n "${EXTRA_COMPOSE_FILE:-}" ]]; then cat "$TEST_ROOT/p1_saved.json"; '
                            '      else cat "$TEST_ROOT/p1_base.json"; fi; '
                            '    else cat "$TEST_ROOT/s1_base.json"; fi; '
                            '    return 0; '
                            '  fi; '
                            '  return 0; '
                            '}; '
                            'prepare_deployment "$TEST_ROOT/${FIRST}-compose.yml"; '
                            'prepare_deployment "$TEST_ROOT/p1-compose.yml"; '
                            'dl26_resolve_wizard_images; '
                            'dlwb_prepare_override --from-apply-stack --no-probe'
                        )
                        proc = subprocess.run(
                            ["bash", "-c", script, "bash", str(DEPLOY), str(root), str(tmp_sub), first],
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        dlwb_text = (tmp_sub / "dlwb-override.yml").read_text(encoding="utf-8")
                        self.assertIn('AUTH_PROVIDER: "feishu"', dlwb_text)
                        self.assertIn('AUTH_MODE: "enterprise"', dlwb_text)
                        self.assertIn('FEISHU_APP_ID: "cli_saved"', dlwb_text)
                        self.assertIn('FEISHU_APP_SECRET: "sek_saved"', dlwb_text)

    def test_dl28_external_postgres_escapes_dollar_signs_in_megaui_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {
                        "image": "genedna/megaui:latest",
                        "environment": {"PORT": "7001", "EXISTING_DOLLAR": "keep$$two"},
                    },
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "MEGA2_SITE_NAME": "Team $$ Labs",
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "sec$1",
                },
            )
            plan = sm.external_plan(state["values"], "megaui")
            plan["web_exists"] = False
            plan["migrator_probed"] = False

            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(state)

            live_compose_path = auth_dir / "deploy-local.compose.yml"
            published_compose = json.loads(live_compose_path.read_text(encoding="utf-8"))
            web_inline = published_compose["services"]["megaui-next"]["environment"]
            self.assertEqual(web_inline["MEGA_SITE_NAME"], "Team $$$$ Labs")
            self.assertEqual(web_inline["MEGA_WORKSPACE_NAME"], "Team $$$$ Labs")
            self.assertEqual(web_inline["EXISTING_DOLLAR"], "keep$$two")
            self.assertNotIn("FEISHU_APP_SECRET", web_inline)
            self.assertEqual(web_inline["MEGA_SITE_NAME"].replace("$$", "$"), "Team $$ Labs")
            self.assertEqual(web_inline["MEGA_WORKSPACE_NAME"].replace("$$", "$"), "Team $$ Labs")
            published_web = sm.read_env(auth_dir / "megaui-next.env")
            self.assertEqual(published_web["FEISHU_APP_SECRET"], "sec$1")
            if shutil.which("docker"):
                probe = subprocess.run(
                    ["docker", "compose", "-p", "extproj", "-f", str(live_compose_path), "config", "--format", "json"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if probe.returncode == 0:
                    re_doc = json.loads(probe.stdout)
                    re_env = re_doc["services"]["megaui-next"]["environment"]
                    self.assertEqual(re_env["MEGA_SITE_NAME"], "Team $$$$ Labs")
                    self.assertEqual(re_env["MEGA_WORKSPACE_NAME"], "Team $$$$ Labs")
                    self.assertEqual(re_env["EXISTING_DOLLAR"], "keep$$two")

    def test_dl28_interrupted_swap_between_replacements_preserves_0640_override_mode(self):
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            priv_dir = deploy_dir / "secrets" / "mega2" / "private"
            priv_dir.mkdir(mode=0o700, parents=True)
            key_path = compose_gen.dl28_otp_key_path(deploy_dir / "secrets" / "mega2")
            dest = deploy_dir / "override.yml"
            dest.write_bytes(b"old-override\n")
            os.chmod(dest, 0o640)
            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )

            def crash_after_key_before_dest(src, dst):
                if Path(dst).resolve() == dest.resolve():
                    raise SystemExit(99)
                return real_replace(src, dst)

            with (
                mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(99)),
                mock.patch("os.replace", side_effect=crash_after_key_before_dest),
            ):
                with self.assertRaises(SystemExit):
                    compose_gen.prepare_dlwb_override(state, dest, probe_ports=False)

            pending_path = priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
            self.assertTrue(pending_path.exists())
            self.assertTrue(key_path.exists())
            journal_doc = json.loads(pending_path.read_text(encoding="utf-8"))
            self.assertEqual(journal_doc["prior_dest_mode"], 0o640)

            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(priv_dir)]), 0)
            self.assertFalse(key_path.exists())
            self.assertFalse(pending_path.exists())
            self.assertFalse((priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())
            self.assertEqual(dest.read_bytes(), b"old-override\n")
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o640)

            # Also verify recovery when interrupted after transitioning to phase="rolling_back".
            rb_root = root / "rb_phase"
            rb_priv = rb_root / "secrets" / "mega2" / "private"
            rb_priv.mkdir(mode=0o700, parents=True)
            rb_key = compose_gen.dl28_otp_key_path(rb_root / "secrets" / "mega2")
            rb_dest = rb_root / "override.yml"
            rb_dest.write_bytes(b"old-override\n")
            os.chmod(rb_dest, 0o640)
            rb_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(rb_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            with (
                mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(98)),
                mock.patch("os.replace", side_effect=lambda s, d: (_ for _ in ()).throw(SystemExit(98)) if Path(d).resolve() == rb_dest.resolve() else real_replace(s, d)),
            ):
                with self.assertRaises(SystemExit):
                    compose_gen.prepare_dlwb_override(rb_state, rb_dest, probe_ports=False)
            rb_pending = rb_priv / compose_gen._DL28_PENDING_COMMIT_NAME
            rb_doc = json.loads(rb_pending.read_text(encoding="utf-8"))
            self.assertEqual(rb_doc["prior_dest_mode"], 0o640)
            rb_doc["phase"] = "rolling_back"
            rb_pending.write_text(json.dumps(rb_doc), encoding="utf-8")
            os.chmod(rb_pending, 0o600)
            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(rb_priv)]), 0)
            self.assertFalse(rb_key.exists())
            self.assertFalse(rb_pending.exists())
            self.assertEqual(rb_dest.read_bytes(), b"old-override\n")
            self.assertEqual(stat.S_IMODE(rb_dest.stat().st_mode), 0o640)

            # Missing/invalid prior_dest_mode must fail closed.
            bad_journal = dict(journal_doc)
            bad_journal["phase"] = "rolling_back"
            bad_journal.pop("prior_dest_mode", None)
            pending_path.write_text(json.dumps(bad_journal), encoding="utf-8")
            os.chmod(pending_path, 0o600)
            with self.assertRaises(schema.ConfigError) as err_ctx:
                compose_gen._cli(["dl28-recover-pending", str(priv_dir)])
            self.assertEqual(err_ctx.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            pending_path.unlink(missing_ok=True)

            # Post-replacement crash recovery (dest was already replaced at mode 0600) must restore 0640.
            post_root = root / "post_replace_crash"
            post_priv = post_root / "secrets" / "mega2" / "private"
            post_priv.mkdir(mode=0o700, parents=True)
            post_key = compose_gen.dl28_otp_key_path(post_root / "secrets" / "mega2")
            post_dest = post_root / "override.yml"
            post_dest.write_bytes(b"old-override\n")
            os.chmod(post_dest, 0o640)
            post_meta = post_root / "meta.json"
            post_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(post_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            with (
                mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(96)),
                mock.patch.object(compose_gen, "_dl28_write_otp_meta", side_effect=SystemExit(96)),
            ):
                with self.assertRaises(SystemExit):
                    compose_gen.prepare_dlwb_override(post_state, post_dest, probe_ports=False, otp_meta_out=post_meta)
            self.assertEqual(stat.S_IMODE(post_dest.stat().st_mode), 0o600)
            self.assertNotEqual(post_dest.read_bytes(), b"old-override\n")
            self.assertEqual(compose_gen._cli(["dl28-recover-pending", str(post_priv)]), 0)
            self.assertFalse(post_key.exists())
            self.assertFalse((post_priv / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertEqual(post_dest.read_bytes(), b"old-override\n")
            self.assertEqual(stat.S_IMODE(post_dest.stat().st_mode), 0o640)

            # In-process swap failure after dest replacement (rolling back without crash) must also restore 0640.
            inproc_root = root / "inproc_replace_fail"
            inproc_priv = inproc_root / "secrets" / "mega2" / "private"
            inproc_priv.mkdir(mode=0o700, parents=True)
            inproc_key = compose_gen.dl28_otp_key_path(inproc_root / "secrets" / "mega2")
            inproc_dest = inproc_root / "override.yml"
            inproc_dest.write_bytes(b"old-override\n")
            os.chmod(inproc_dest, 0o640)
            inproc_meta = inproc_root / "meta.json"
            inproc_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(inproc_root),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            with mock.patch.object(compose_gen, "_dl28_write_otp_meta", side_effect=OSError("meta fail after swap")):
                with self.assertRaises(OSError):
                    compose_gen.prepare_dlwb_override(inproc_state, inproc_dest, probe_ports=False, otp_meta_out=inproc_meta)
            self.assertFalse(inproc_key.exists())
            self.assertFalse((inproc_priv / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertFalse((inproc_priv / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME).exists())
            self.assertEqual(inproc_dest.read_bytes(), b"old-override\n")
            self.assertEqual(stat.S_IMODE(inproc_dest.stat().st_mode), 0o640)

    def test_dl28_legacy_v1_external_pg_journal_recovery_and_ambiguous_reinstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            # (a) Clean first-install base v1 journal (no publication_id, compose_present=False, empty file_digests)
            # with completed generation, live compose, and owned env files must be recognized as committed and preserved.
            first_root = root / "legacy_first_install"
            first_auth = first_root / "secrets" / "extlegacy"
            sm.private_root(first_auth, create=True)
            first_compose = first_auth / "deploy-local.compose.yml"
            compose_payload = json.dumps({"name": "extlegacy", "services": {"mega2": {"image": "mega2:1"}}}) + "\n"
            sm.atomic_write(first_compose, compose_payload)
            owned_env_names = ("mega2.env", "postgres.env", "rustfs-init.env", "rustfs.env")
            env_contents = {}
            for fn in owned_env_names:
                text = f"SERVICE_FILE={fn}\n"
                env_contents[fn] = text
                sm.atomic_write(first_auth / fn, text)
            gen_payload = json.dumps({
                "version": 1,
                "complete": True,
                "database_mode": "external",
                "files": list(owned_env_names),
            }) + "\n"
            sm.atomic_write(first_auth / sm.GENERATION_FILE, gen_payload)
            first_journal = {
                "version": 1,
                "kind": "first-install",
                "compose_path": str(first_compose),
                "compose_present": False,
                "compose_sha256": None,
                "compose_bytes": 0,
                "owned_envs": list(owned_env_names),
                "file_digests": {},
            }
            sm._write_atomic_raw(first_auth / sm.PUBLISH_TX, json.dumps(first_journal, sort_keys=True))

            sm._validate_publish_tx_read_only(first_auth, first_compose)
            sm._reconcile_interrupted_publication(first_auth, first_compose)

            self.assertFalse((first_auth / sm.PUBLISH_TX).exists())
            self.assertEqual(first_compose.read_text(encoding="utf-8"), compose_payload)
            self.assertEqual((first_auth / sm.GENERATION_FILE).read_text(encoding="utf-8"), gen_payload)
            for fn, expected_text in env_contents.items():
                self.assertEqual((first_auth / fn).read_text(encoding="utf-8"), expected_text)

            # (b) Ambiguous legacy v1 reinstall (no publication_id, complete=True live generation + live compose)
            # must fail closed with an explicit refusal while preserving all evidence and live files.
            re_root = root / "legacy_reinstall_ambiguous"
            re_auth = re_root / "secrets" / "extlegacy"
            sm.private_root(re_auth, create=True)
            re_compose = re_auth / "deploy-local.compose.yml"
            live_compose_text = json.dumps({"name": "extlegacy", "services": {"mega2": {"image": "mega2:2"}}}) + "\n"
            prior_compose_text = json.dumps({"name": "extlegacy", "services": {"mega2": {"image": "mega2:1"}}}) + "\n"
            sm.atomic_write(re_compose, live_compose_text)
            live_envs = {}
            for fn in owned_env_names:
                text = f"NEW_VALUE={fn}\n"
                live_envs[fn] = text
                sm.atomic_write(re_auth / fn, text)
            live_gen_text = json.dumps({
                "version": 1,
                "complete": True,
                "database_mode": "external",
                "files": list(owned_env_names),
            }) + "\n"
            sm.atomic_write(re_auth / sm.GENERATION_FILE, live_gen_text)

            prior_gen_bytes = json.dumps({
                "version": 1,
                "complete": True,
                "database_mode": "external",
                "files": list(owned_env_names),
            }).encode("utf-8") + b"\n"
            snap_dir = re_auth / sm.PUBLISH_SNAP_DIR
            sm.private_root(snap_dir, create=True)
            file_digests = {}
            for fn in owned_env_names:
                raw = f"OLD_VALUE={fn}\n".encode("utf-8")
                sm._write_atomic_raw(snap_dir / fn, raw)
                file_digests[fn] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
            sm._write_atomic_raw(snap_dir / sm.GENERATION_FILE, prior_gen_bytes)
            file_digests[sm.GENERATION_FILE] = {
                "sha256": hashlib.sha256(prior_gen_bytes).hexdigest(),
                "bytes": len(prior_gen_bytes),
            }
            prior_compose_bytes = prior_compose_text.encode("utf-8")
            sm._write_atomic_raw(re_auth / sm.PUBLISH_COMPOSE_SNAP, prior_compose_bytes)
            re_journal = {
                "version": 1,
                "kind": "reinstall",
                "compose_path": str(re_compose),
                "compose_present": True,
                "compose_sha256": hashlib.sha256(prior_compose_bytes).hexdigest(),
                "compose_bytes": len(prior_compose_bytes),
                "owned_envs": list(owned_env_names),
                "file_digests": file_digests,
            }
            re_journal_raw = json.dumps(re_journal, sort_keys=True)
            sm._write_atomic_raw(re_auth / sm.PUBLISH_TX, re_journal_raw)

            with self.assertRaises(sm.Refusal) as ro_err:
                sm._validate_publish_tx_read_only(re_auth, re_compose)
            self.assertEqual(ro_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as rec_err:
                sm._reconcile_interrupted_publication(re_auth, re_compose)
            self.assertEqual(rec_err.exception.code, "INVALID_PUBLISH_RECORD")

            self.assertEqual((re_auth / sm.PUBLISH_TX).read_text(encoding="utf-8"), re_journal_raw)
            self.assertEqual((re_auth / sm.PUBLISH_COMPOSE_SNAP).read_bytes(), prior_compose_bytes)
            self.assertTrue((snap_dir / sm.GENERATION_FILE).is_file())
            self.assertEqual(re_compose.read_text(encoding="utf-8"), live_compose_text)
            self.assertEqual((re_auth / sm.GENERATION_FILE).read_text(encoding="utf-8"), live_gen_text)
            for fn, expected_text in live_envs.items():
                self.assertEqual((re_auth / fn).read_text(encoding="utf-8"), expected_text)

            # (c) Narrowing guards on is_clean_legacy_first_install / _legacy_first_install_committed:
            # any deviation from a clean legacy first-install record must fail closed with INVALID_PUBLISH_RECORD.
            narrow_cases = (
                "otp_rollback_without_pub_id",
                "phase_without_pub_id",
                "owned_envs_missing_gen_file",
                "gen_doc_has_publication_id",
                "nonempty_file_digests",
                "compose_present_true",
            )
            for tag in narrow_cases:
                with self.subTest(narrow_case=tag):
                    nc_auth = root / f"narrow_{tag}" / "secrets" / "extlegacy"
                    sm.private_root(nc_auth, create=True)
                    nc_compose = nc_auth / "deploy-local.compose.yml"
                    sm.atomic_write(nc_compose, compose_payload)
                    for fn in owned_env_names:
                        sm.atomic_write(nc_auth / fn, env_contents[fn])
                    nc_gen = {
                        "version": 1,
                        "complete": True,
                        "database_mode": "external",
                        "files": list(owned_env_names),
                    }
                    if tag == "gen_doc_has_publication_id":
                        nc_gen["publication_id"] = "gen-pub-123"
                    sm.atomic_write(nc_auth / sm.GENERATION_FILE, json.dumps(nc_gen) + "\n")

                    nc_journal = dict(first_journal)
                    nc_journal["compose_path"] = str(nc_compose)
                    if tag == "otp_rollback_without_pub_id":
                        nc_journal["otp_rollback"] = {
                            "present": False,
                            "prior_b64": None,
                            "prior_sha256": None,
                            "post_sha256": "a" * 64,
                        }
                    elif tag == "phase_without_pub_id":
                        nc_journal["phase"] = "committing"
                    elif tag == "owned_envs_missing_gen_file":
                        nc_journal["owned_envs"] = list(owned_env_names[:-1])
                    elif tag == "nonempty_file_digests":
                        nc_snap_dir = nc_auth / sm.PUBLISH_SNAP_DIR
                        sm.private_root(nc_snap_dir, create=True)
                        raw_snap = env_contents["mega2.env"].encode("utf-8")
                        sm._write_atomic_raw(nc_snap_dir / "mega2.env", raw_snap)
                        nc_journal["file_digests"] = {
                            "mega2.env": {"sha256": hashlib.sha256(raw_snap).hexdigest(), "bytes": len(raw_snap)}
                        }
                    elif tag == "compose_present_true":
                        comp_raw = compose_payload.encode("utf-8")
                        sm._write_atomic_raw(nc_auth / sm.PUBLISH_COMPOSE_SNAP, comp_raw)
                        nc_journal["compose_present"] = True
                        nc_journal["compose_sha256"] = hashlib.sha256(comp_raw).hexdigest()
                        nc_journal["compose_bytes"] = len(comp_raw)
                    nc_journal_raw = json.dumps(nc_journal, sort_keys=True)
                    sm._write_atomic_raw(nc_auth / sm.PUBLISH_TX, nc_journal_raw)

                    expected_preserved = {
                        nc_auth / sm.PUBLISH_TX: (nc_auth / sm.PUBLISH_TX).read_bytes(),
                        nc_compose: nc_compose.read_bytes(),
                        nc_auth / sm.GENERATION_FILE: (nc_auth / sm.GENERATION_FILE).read_bytes(),
                        **{nc_auth / fn: (nc_auth / fn).read_bytes() for fn in owned_env_names},
                    }

                    with self.assertRaises(sm.Refusal) as nc_ro:
                        sm._validate_publish_tx_read_only(nc_auth, nc_compose)
                    self.assertEqual(nc_ro.exception.code, "INVALID_PUBLISH_RECORD")
                    with self.assertRaises(sm.Refusal) as nc_rec:
                        sm._reconcile_interrupted_publication(nc_auth, nc_compose)
                    self.assertEqual(nc_rec.exception.code, "INVALID_PUBLISH_RECORD")
                    for path, before_bytes in expected_preserved.items():
                        self.assertEqual(path.read_bytes(), before_bytes)

    def test_dl28_interrupted_legacy_rollback_upgrades_publication_id_and_retries_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            auth_dir = root / "legacy_rollback_retry" / "secrets" / "extlegacy"
            sm.private_root(auth_dir, create=True)
            live_compose = auth_dir / "deploy-local.compose.yml"
            compose_payload = json.dumps({"name": "extlegacy", "services": {"mega2": {"image": "mega2:1"}}}) + "\n"
            sm.atomic_write(live_compose, compose_payload)
            owned_env_names = ("mega2.env", "postgres.env", "rustfs-init.env", "rustfs.env")
            for fn in owned_env_names:
                sm.atomic_write(auth_dir / fn, f"SERVICE_FILE={fn}\n")
            sm.atomic_write(
                auth_dir / sm.GENERATION_FILE,
                json.dumps({
                    "version": 1,
                    "complete": False,
                    "database_mode": "external",
                    "files": list(owned_env_names),
                }) + "\n",
            )
            legacy_journal = {
                "version": 1,
                "kind": "first-install",
                "compose_path": str(live_compose),
                "compose_present": False,
                "compose_sha256": None,
                "compose_bytes": 0,
                "owned_envs": list(owned_env_names),
                "file_digests": {},
            }
            sm._write_atomic_raw(auth_dir / sm.PUBLISH_TX, json.dumps(legacy_journal, sort_keys=True))

            with mock.patch.object(sm, "_restore_live_generation", side_effect=OSError("interrupted")):
                with self.assertRaises(OSError):
                    sm._reconcile_interrupted_publication(auth_dir, live_compose)

            upgraded_tx = json.loads((auth_dir / sm.PUBLISH_TX).read_text(encoding="utf-8"))
            self.assertEqual(upgraded_tx.get("phase"), "rolling_back")
            self.assertIsInstance(upgraded_tx.get("publication_id"), str)
            self.assertTrue(upgraded_tx.get("publication_id", "").startswith("legacy-rollback-"))

            parsed_status, parsed_rec, parsed_snap, parsed_owned = sm._parse_and_validate_publish_tx(auth_dir, live_compose)
            self.assertEqual(parsed_status, "unresolved")
            self.assertEqual(parsed_rec.get("publication_id"), upgraded_tx["publication_id"])
            self.assertEqual(parsed_snap, {})
            self.assertEqual(parsed_owned, set(owned_env_names))

            sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())
            self.assertFalse((auth_dir / sm.GENERATION_FILE).exists())
            self.assertFalse(live_compose.exists())
            for fn in owned_env_names:
                self.assertFalse((auth_dir / fn).exists())

    def test_dl28_prepare_dlwb_override_dest_none_is_write_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            # 1) Fresh deploy_dir with dest=None (Feishu off and Feishu on) creates no secrets/.otp-key.lock.
            fresh_off = root / "fresh_off"
            fresh_off.mkdir(mode=0o700)
            state_off = _megaui_state(
                **{
                    "deployment.deploy_dir": str(fresh_off),
                    "megaui.feishu.enabled": False,
                }
            )
            rc_off, info_off = compose_gen.prepare_dlwb_override(state_off, None, probe_ports=False)
            self.assertEqual(rc_off, 0, info_off)
            self.assertFalse((fresh_off / "secrets").exists())

            fresh_on = root / "fresh_on"
            fresh_on.mkdir(mode=0o700)
            state_on = _megaui_state(
                **{
                    "deployment.deploy_dir": str(fresh_on),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "sek_x",
                }
            )
            rc_on, info_on = compose_gen.prepare_dlwb_override(state_on, None, probe_ports=False)
            self.assertEqual(rc_on, 0, info_on)
            self.assertFalse((fresh_on / "secrets").exists())

            # 2) Existing 0750 project directory remains 0750 with no private/.otp-key.lock created.
            existing_dir = root / "existing_0750"
            proj_dir = existing_dir / "secrets" / "mega2"
            proj_dir.mkdir(parents=True, mode=0o750)
            os.chmod(proj_dir, 0o750)
            state_existing = _megaui_state(
                **{
                    "deployment.deploy_dir": str(existing_dir),
                    "megaui.feishu.enabled": False,
                }
            )
            rc_ex, info_ex = compose_gen.prepare_dlwb_override(state_existing, None, probe_ports=False)
            self.assertEqual(rc_ex, 0, info_ex)
            self.assertEqual(stat.S_IMODE(proj_dir.stat().st_mode), 0o750)
            self.assertFalse((proj_dir / "private").exists())

    def test_dl28_orb_dns_probe_redacts_secrets_in_log_and_stderr_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tui_log = root / "install.log"
            tui_log.write_text("", encoding="utf-8")
            env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY", "NO_COLOR",
                )
            }
            env.update({
                "TMPDIR": str(root),
                "HOME": str(root),
                "MEGA2_DEPLOY_LANG": "en",
                "PLATFORM": "macos",
                "RECREATE": "0",
                "PROJECT": "mega2",
                "FEISHU_APP_SECRET": "fixture-value",
                "TUI_LOG": str(tui_log),
            })
            script = (
                'source "$1"; TMP_DIR="$2/tmp"; mkdir -p "$TMP_DIR"; '
                'TUI_LOG="$3"; : >"$TUI_LOG"; '
                'PLATFORM=macos RECREATE=0 PROJECT=mega2; '
                'docker() { printf "nslookup failed: FEISHU_APP_SECRET=fixture-value\\n" >&2; return 1; }; '
                'dl06_orb_dns_probe'
            )
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(root), str(tui_log)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 2)
            log_text = tui_log.read_text(encoding="utf-8")
            self.assertIn("<redacted>", log_text)
            self.assertNotIn("fixture-value", log_text)
            self.assertNotIn("fixture-value", proc.stderr)
            err_doc = json.loads(proc.stderr.strip().splitlines()[-1])
            self.assertEqual(err_doc["error"]["code"], "ORB_DNS_PROBE_FAILED")
            self.assertIn("Detail:", err_doc["error"]["message"])
            self.assertIn("<redacted>", err_doc["error"]["message"])
            self.assertNotIn("fixture-value", err_doc["error"]["message"])

    def test_dl28_valid_otp_key_framing_preserved_across_staged_and_apply_stack(self):
        key_val = _b64url(b"\x55" * 32)
        other_key = _b64url(b"\x56" * 32)
        base_services = {
            "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
            "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
            "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
            "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
            "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
            "megaui-next": {"network_mode": "host", "image": "genedna/megaui:latest", "environment": {}},
            "megaui-collab": {"network_mode": "host", "image": "genedna/megaui-collab:latest", "environment": {}},
            "website-db-init": {"network_mode": "host", "image": "genedna/megaui-db-init:latest", "environment": {}},
        }
        framings = (
            ("lf", (key_val + "\n").encode("utf-8")),
            ("nolf", key_val.encode("utf-8")),
            ("crlf", (key_val + "\r\n").encode("utf-8")),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # 1) Direct commit_images -> stage_candidate -> verify_staged -> commit_staged --pending -> finalize_staged
            # for LF, no-LF, and CRLF, both plain and DL28_OTP_EXPECT_PRE_* armed.
            for label, raw_bytes in framings:
                raw_sha = hashlib.sha256(raw_bytes).hexdigest()
                for armed in (False, True):
                    with self.subTest(direct_framing=label, armed=armed):
                        case_dir = root / f"direct_{label}_{armed}"
                        deploy_dir = case_dir / "deploy"
                        auth_dir = deploy_dir / "secrets" / "p1"
                        priv_dir = auth_dir / "private"
                        priv_dir.mkdir(parents=True, mode=0o700)
                        key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                        key_path.write_bytes(raw_bytes)
                        os.chmod(key_path, 0o600)
                        dest_ovr = case_dir / "dlwb-override.yml"
                        meta_out = case_dir / "otp-meta.json"
                        state = _megaui_state(
                            **{
                                "deployment.deploy_dir": str(deploy_dir),
                                "deployment.project_name": "p1",
                                "megaui.feishu.enabled": True,
                                "megaui.feishu.app_id": "cli_framing",
                                "megaui.feishu.app_secret": "sec_framing",
                            }
                        )
                        rc_p, info_p = compose_gen.prepare_dlwb_override(
                            state,
                            dest_ovr,
                            probe_ports=False,
                            otp_meta_out=meta_out,
                            expect_pre_sha=raw_sha if armed else None,
                        )
                        self.assertEqual(rc_p, 0, info_p)
                        self.assertEqual(key_path.read_bytes(), raw_bytes)
                        meta_doc = json.loads(meta_out.read_text(encoding="utf-8"))
                        self.assertFalse(meta_doc["key_changed"])
                        self.assertEqual(meta_doc["post_sha256"], raw_sha)

                        final_doc = copy.deepcopy({"name": "p1", "services": base_services})
                        final_doc["services"]["megaui-next"]["environment"] = _parse_yaml_service_env(
                            dest_ovr.read_text(encoding="utf-8"), "megaui-next"
                        )
                        final_json = case_dir / "final.json"
                        final_json.write_text(json.dumps(final_doc), encoding="utf-8")
                        staged_compose = case_dir / "cand.yml"
                        stage_dir = case_dir / "stage"
                        args = [
                            str(auth_dir), "megaui", "postgres:5432", "wipe", "", "",
                            str(final_json), str(staged_compose), str(stage_dir),
                        ]
                        env_patch = (
                            {"DL28_OTP_EXPECT_PRE_ARMED": "1", "DL28_OTP_EXPECT_PRE_SHA": raw_sha}
                            if armed
                            else {"DL28_OTP_EXPECT_PRE_ARMED": "0", "DL28_OTP_EXPECT_PRE_SHA": ""}
                        )
                        with (
                            mock.patch.dict(os.environ, env_patch),
                            mock.patch.object(sm, "inspect_volumes", return_value=False),
                        ):
                            sm.stage_candidate(args)
                            sm.verify_staged(args)
                            commit_args = [
                                *args[:7], str(auth_dir / "deploy-local.compose.yml"), str(stage_dir), "--pending",
                            ]
                            sm.commit_staged(commit_args)
                            # Concurrent rewrite with different framing must fail verify/finalize.
                            if label != "lf":
                                key_path.write_bytes((key_val + "\n").encode("utf-8"))
                                os.chmod(key_path, 0o600)
                                with self.assertRaises(sm.Refusal) as mut_err:
                                    sm.finalize_staged([str(auth_dir), "megaui", str(auth_dir / "deploy-local.compose.yml"), "postgres:5432"])
                                self.assertEqual(mut_err.exception.code, "OTP_GENERATION_MISMATCH")
                                key_path.write_bytes(raw_bytes)
                                os.chmod(key_path, 0o600)
                            sm.finalize_staged([str(auth_dir), "megaui", str(auth_dir / "deploy-local.compose.yml"), "postgres:5432"])
                        self.assertIs(sm._read_generation(auth_dir).get("complete"), True)
                        self.assertEqual(sm.read_env(auth_dir / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), key_val)
                        self.assertEqual(key_path.read_bytes(), raw_bytes)

            # 2) End-to-end apply_stack keep & wipe reruns with no-LF and CRLF 0600 key files.
            merge_helper = root / "merge_env.py"
            merge_helper.write_text(
                "import json, pathlib, sys\n"
                "base = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
                "ovr_path = pathlib.Path(sys.argv[2])\n"
                "if ovr_path.is_file():\n"
                "    in_svc = False; cur = None; in_env = False\n"
                "    for raw in ovr_path.read_text(encoding='utf-8').splitlines():\n"
                "        if not raw.strip() or raw.lstrip().startswith('#'): continue\n"
                "        ind = len(raw) - len(raw.lstrip(' '))\n"
                "        s = raw.strip()\n"
                "        if ind == 0: in_svc = (s == 'services:'); cur = None; in_env = False\n"
                "        elif in_svc and ind == 2 and s.endswith(':'): cur = s[:-1]; in_env = False\n"
                "        elif cur and ind == 4: in_env = (s == 'environment:')\n"
                "        elif cur and in_env and ind == 6 and ':' in s:\n"
                "            k, v = s.split(':', 1); v = v.strip()\n"
                "            if v.startswith('\"') and v.endswith('\"'): v = json.loads(v)\n"
                "            base['services'].setdefault(cur, {}).setdefault('environment', {})[k] = v\n"
                "print(json.dumps(base))\n",
                encoding="utf-8",
            )
            bin_dir = root / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(fake_docker, 0o700)
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in (
                    "SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "NO_COLOR",
                    "FEISHU_ENABLED", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
                    "MEGA2_FEISHU_ENABLED", "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET",
                    "MEGA2_ENTERPRISE_OTP_HMAC_KEY",
                )
            }
            clean_env.update({
                "PATH": str(bin_dir) + os.pathsep + clean_env.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(root),
                "MEGA2_DEPLOY_LANG": "en",
            })
            for label, raw_bytes in framings:
                for action in ("keep", "wipe"):
                    with self.subTest(e2e_framing=label, volume_action=action):
                        case_dir = root / f"e2e_{label}_{action}"
                        state_dir = case_dir / "state"
                        auth_dir = state_dir / "secrets" / "p1"
                        priv_dir = auth_dir / "private"
                        priv_dir.mkdir(parents=True, mode=0o700)
                        (case_dir / "compose.yml").write_text(
                            "name: p1\nservices:\n" + "".join(
                                f"  {svc}:\n    network_mode: host\n    image: {spec['image']}\n"
                                for svc, spec in base_services.items()
                            ),
                            encoding="utf-8",
                        )
                        e2e_base_services = {
                            svc: {"image": spec["image"], "environment": {}}
                            for svc, spec in base_services.items()
                        }
                        (case_dir / "base.json").write_text(
                            json.dumps({"name": "p1", "services": e2e_base_services}), encoding="utf-8"
                        )
                        init_state = _megaui_state(
                            **{
                                "deployment.deploy_dir": str(state_dir),
                                "deployment.project_name": "p1",
                                "megaui.feishu.enabled": True,
                                "megaui.feishu.app_id": "cli_e2e",
                                "megaui.feishu.app_secret": "e2e-secret",
                                "megaui.feishu.otp_hmac_key": key_val,
                            }
                        )
                        rc_i, err_i = compose_gen.commit_images(init_state, case_dir / "init_ovr.yml")
                        self.assertEqual(rc_i, 0, err_i)
                        init_model = copy.deepcopy({"name": "p1", "services": e2e_base_services})
                        init_model["services"]["megaui-next"]["environment"] = {
                            "AUTH_MODE": "enterprise",
                            "AUTH_PROVIDER": "feishu",
                            "FEISHU_APP_ID": "cli_e2e",
                            "FEISHU_APP_SECRET": "e2e-secret",
                            "ENTERPRISE_OTP_HMAC_KEY": key_val,
                        }
                        init_env = sm.ensure_project_secrets(auth_dir, mode="megaui")
                        published_init = sm.write_model(auth_dir, init_model, init_env, {"deployment.mode": "megaui"})
                        (case_dir / "saved_config.json").write_text(
                            published_init.read_text(encoding="utf-8"), encoding="utf-8"
                        )
                        key_file = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
                        key_file.write_bytes(raw_bytes)
                        os.chmod(key_file, 0o600)

                        case_env = dict(clean_env)
                        case_env.update({"HOME": str(case_dir), "MEGA2_DEPLOY_DIR": str(state_dir)})
                        script = (
                            'source "$1"; TEST_ROOT="$2"; MERGE_PY="$3"; TMP_DIR="$TEST_ROOT/tmp"; mkdir -p "$TMP_DIR"; '
                            'TUI_LOG="$TMP_DIR/install.log"; : >"$TUI_LOG"; '
                            'HOST_OS=linux PLATFORM=linux MODE=megaui ACCESS=local PROJECT=p1 DL_PROJECT=p1 '
                            'STATE_DIR="$TEST_ROOT/state" DEPLOY_DIR="$TEST_ROOT/state" '
                            'GATEWAY_DIR="$TEST_ROOT/state/secrets/p1" AUTHORITY_ROOT="$TEST_ROOT/state/secrets/p1" '
                            'COMPOSE_FILE="$TEST_ROOT/compose.yml" COMPOSE_DIR="$TEST_ROOT" '
                            'OVERRIDE_FILE="$TEST_ROOT/state/secrets/p1/deploy-local.compose.yml" '
                            'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                            'RECREATE=1 SSH_ENABLED=false ARTIFACTS_ENABLED=true OCI_ENABLED=true '
                            'IMAGE_MEGA2="genedna/mega2:latest" IMAGE_WEB="genedna/megaui:latest" '
                            'IMAGE_DBINIT="genedna/megaui-db-init:latest" IMAGE_COLLAB="genedna/megaui-collab:latest" '
                            'DEPLOY_PULL_POLICY=always; '
                            'make_py_runtime; '
                            'docker() { return 0; }; '
                            'wait_http() { return 0; }; '
                            'check_health() { return 0; }; '
                            'curl() { printf \'{"paths":{}}\\n\'; return 0; }; '
                            'docker_compose() { '
                            '  if [[ "${1:-}" == config && "${2:-}" == --format && "${3:-}" == json ]]; then '
                            '    if [[ -n "${DLWB_OVERRIDE_FILE:-}" && -f "${DLWB_OVERRIDE_FILE:-}" ]]; then '
                            '      python3 -I -B "$MERGE_PY" "$TEST_ROOT/base.json" "$DLWB_OVERRIDE_FILE"; '
                            '    elif [[ -n "${EXTRA_COMPOSE_FILE:-}" ]]; then '
                            '      cat "$TEST_ROOT/saved_config.json"; '
                            '    else '
                            '      cat "$TEST_ROOT/base.json"; '
                            '    fi; '
                            '    return 0; '
                            '  fi; '
                            '  return 0; '
                            '}; '
                            'run_builder() { echo unchanged; return 0; }; '
                            'dl06_validate_scope_evidence() { return 0; }; '
                            'dl06_stamp_scope_labels() { : >"$TMP_DIR/dl06-labels.yml"; DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; }; '
                            'dl06_verify_final_labels() { return 0; }; '
                            'dl08_cedar_install_guard() { return 0; }; '
                            'remove_our_gateway() { return 0; }; '
                            'prepare_deployment "$TEST_ROOT/compose.yml"; '
                            'PORT_MEGA2=9000 PORT_WEB=7001 PORT_COLLAB=7002 PORT_POSTGRES=15433 PORT_REDIS=16380 PORT_RUSTFS=29000 '
                            f'VOLUME_ACTION={action} SSH_ENABLED=false ARTIFACTS_ENABLED=false OCI_ENABLED=false; '
                            + _FAKE_AUTHORITY
                            + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                        )
                        proc = subprocess.run(
                            ["bash", "-c", script, "bash", str(DEPLOY), str(case_dir), str(merge_helper)],
                            env=case_env,
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        self.assertEqual(key_file.read_bytes(), raw_bytes)
                        self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
                        self.assertEqual(sm.read_env(auth_dir / "megaui-next.env").get("ENTERPRISE_OTP_HMAC_KEY"), key_val)
                        self.assertIs(sm._read_generation(auth_dir).get("complete"), True)
                        self.assertNotEqual(other_key, key_val)

    def test_dl28_staged_otp_lock_recovery_and_disabled_expect_pre_sha(self):
        key_a = _b64url(b"\x61" * 32)
        key_b = _b64url(b"\x62" * 32)
        base_services = {
            "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
            "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
            "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
            "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
            "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
            "megaui-next": {"network_mode": "host", "image": "genedna/megaui:latest", "environment": {}},
            "megaui-collab": {"network_mode": "host", "image": "genedna/megaui-collab:latest", "environment": {}},
            "website-db-init": {"network_mode": "host", "image": "genedna/megaui-db-init:latest", "environment": {}},
        }

        def make_installed_project(proj_root):
            state_dir = proj_root / "state"
            auth_dir = state_dir / "secrets" / "p1"
            priv_dir = auth_dir / "private"
            priv_dir.mkdir(parents=True, mode=0o700)
            init_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(state_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_lock",
                    "megaui.feishu.app_secret": "lock-secret",
                    "megaui.feishu.otp_hmac_key": key_a,
                }
            )
            rc_i, err_i = compose_gen.commit_images(init_state, proj_root / "init_ovr.yml")
            self.assertEqual(rc_i, 0, err_i)
            init_model = copy.deepcopy({"name": "p1", "services": base_services})
            init_model["services"]["megaui-next"]["environment"] = {
                "AUTH_MODE": "enterprise",
                "AUTH_PROVIDER": "feishu",
                "FEISHU_APP_ID": "cli_lock",
                "FEISHU_APP_SECRET": "lock-secret",
                "ENTERPRISE_OTP_HMAC_KEY": key_a,
            }
            init_env = sm.ensure_project_secrets(auth_dir, mode="megaui")
            sm.write_model(auth_dir, init_model, init_env, {"deployment.mode": "megaui"})
            final_json = proj_root / "final.json"
            final_json.write_text(json.dumps(init_model), encoding="utf-8")
            staged_compose = proj_root / "cand.yml"
            stage_dir = proj_root / "stage"
            args = [
                str(auth_dir), "megaui", "postgres:5432", "keep", "", "",
                str(final_json), str(staged_compose), str(stage_dir),
            ]
            return state_dir, auth_dir, priv_dir, priv_dir / "ENTERPRISE_OTP_HMAC_KEY", args

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            # 1) verify_staged and commit_staged hold _staged_otp_lock across verification/publication,
            # serializing concurrent commit_images(key_b) until verify_staged / commit_staged exits.
            for stage_op in ("verify_staged", "commit_staged"):
                with self.subTest(serialized_op=stage_op):
                    op_dir = root / f"ser_{stage_op}"
                    state_dir, auth_dir, _priv, key_path, args = make_installed_project(op_dir)
                    with mock.patch.object(sm, "inspect_volumes", return_value=False):
                        sm.stage_candidate(args)
                        if stage_op == "commit_staged":
                            sm.verify_staged(args)

                    events = []
                    entered = threading.Event()
                    b_started = threading.Event()
                    b_result = {}

                    def run_b():
                        b_state = _megaui_state(
                            **{
                                "deployment.deploy_dir": str(state_dir),
                                "deployment.project_name": "p1",
                                "megaui.feishu.enabled": True,
                                "megaui.feishu.app_id": "cli_lock",
                                "megaui.feishu.app_secret": "lock-secret",
                                "megaui.feishu.otp_hmac_key": key_b,
                            }
                        )
                        b_started.set()
                        events.append("b_start")
                        rc_b, err_b = compose_gen.commit_images(b_state, op_dir / "b_ovr.yml")
                        events.append("b_done")
                        b_result["rc"] = rc_b
                        b_result["err"] = err_b

                    t_b = threading.Thread(target=run_b)
                    real_target = sm._verify_staged_candidate if stage_op == "verify_staged" else sm.publish

                    def pause_target(*p_args, **p_kwargs):
                        res = real_target(*p_args, **p_kwargs)
                        if (stage_op == "verify_staged") or (Path(p_args[0]) == auth_dir):
                            events.append("op_inside")
                            entered.set()
                            b_started.wait(timeout=5.0)
                            threading.Event().wait(0.15)
                        return res

                    patch_target = (
                        mock.patch.object(sm, "_verify_staged_candidate", side_effect=pause_target)
                        if stage_op == "verify_staged"
                        else mock.patch.object(sm, "publish", side_effect=pause_target)
                    )
                    with (
                        mock.patch.object(sm, "inspect_volumes", return_value=False),
                        patch_target,
                    ):
                        def waiter():
                            self.assertTrue(entered.wait(timeout=5.0))
                            t_b.start()

                        t_w = threading.Thread(target=waiter)
                        t_w.start()
                        try:
                            if stage_op == "verify_staged":
                                sm.verify_staged(args)
                            else:
                                sm.commit_staged(args)
                            events.append("op_exit")
                        finally:
                            t_w.join(timeout=5.0)
                            t_b.join(timeout=15.0)

                    self.assertEqual(b_result.get("rc"), 0, b_result.get("err"))
                    self.assertLess(events.index("op_exit"), events.index("b_done"))
                    self.assertEqual(key_path.read_text(encoding="utf-8").strip(), key_b)

            # 2) _staged_otp_lock recovers a crashed .otp-commit.pending.json journal before verify_staged runs.
            rec_dir = root / "recover_in_staged_lock"
            rec_state_dir, _rec_auth, rec_priv, rec_key, rec_args = make_installed_project(rec_dir)
            with mock.patch.object(sm, "inspect_volumes", return_value=False):
                sm.stage_candidate(rec_args)
            crash_dest = rec_dir / "crash_ovr.yml"
            crash_dest.write_text("prior\n", encoding="utf-8")
            os.chmod(crash_dest, 0o600)
            crash_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(rec_state_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_lock",
                    "megaui.feishu.app_secret": "lock-secret",
                    "megaui.feishu.otp_hmac_key": key_b,
                }
            )
            real_replace = os.replace
            with mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(95)):
                def crash_before_dest(src, dst):
                    if Path(dst).resolve() == crash_dest.resolve():
                        raise SystemExit(95)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_before_dest):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(crash_state, crash_dest)
            self.assertEqual(rec_key.read_text(encoding="utf-8").strip(), key_b)
            self.assertTrue((rec_priv / compose_gen._DL28_PENDING_COMMIT_NAME).exists())

            with mock.patch.object(sm, "inspect_volumes", return_value=False):
                sm.verify_staged(rec_args)
            self.assertFalse((rec_priv / compose_gen._DL28_PENDING_COMMIT_NAME).exists())
            self.assertEqual(rec_key.read_text(encoding="utf-8").strip(), key_a)

            # 3) Disabled-Feishu prepare_dlwb_override enforces expect_pre_sha with and without output target.
            dis_root = root / "disabled_expect_pre"
            dis_deploy = dis_root / "deploy"
            dis_deploy.mkdir(parents=True, mode=0o700)
            dis_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(dis_deploy),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": False,
                }
            )
            dis_dest = dis_root / "disabled_ovr.yml"
            stale_sha = hashlib.sha256((key_b + "\n").encode("utf-8")).hexdigest()

            # Absent private dir: mismatch without output target (write-free) and with output target both refuse.
            rc_abs_no, info_abs_no = compose_gen.prepare_dlwb_override(
                dis_state, None, probe_ports=False, expect_pre_sha=stale_sha
            )
            self.assertEqual(rc_abs_no, 2)
            self.assertEqual(info_abs_no["error"].code, "OTP_GENERATION_MISMATCH")
            self.assertFalse((dis_deploy / "secrets").exists())

            rc_abs_out, info_abs_out = compose_gen.prepare_dlwb_override(
                dis_state, dis_dest, probe_ports=False, expect_pre_sha=stale_sha
            )
            self.assertEqual(rc_abs_out, 2)
            self.assertEqual(info_abs_out["error"].code, "OTP_GENERATION_MISMATCH")
            self.assertFalse(dis_dest.exists())

            rc_abs_ok, info_abs_ok = compose_gen.prepare_dlwb_override(
                dis_state, None, probe_ports=False, expect_pre_sha=""
            )
            self.assertEqual(rc_abs_ok, 0, info_abs_ok)

            # Present key on disk: stale or empty expect_pre_sha refuses both with and without output target.
            dis_priv = dis_deploy / "secrets" / "p1" / "private"
            dis_priv.mkdir(parents=True, mode=0o700, exist_ok=True)
            dis_key = dis_priv / "ENTERPRISE_OTP_HMAC_KEY"
            dis_key.write_bytes((key_a + "\n").encode("utf-8"))
            os.chmod(dis_key, 0o600)
            key_a_sha = hashlib.sha256((key_a + "\n").encode("utf-8")).hexdigest()

            for bad_sha in ("", stale_sha):
                rc_pres_out, info_pres_out = compose_gen.prepare_dlwb_override(
                    dis_state, dis_dest, probe_ports=False, expect_pre_sha=bad_sha
                )
                self.assertEqual(rc_pres_out, 2)
                self.assertEqual(info_pres_out["error"].code, "OTP_GENERATION_MISMATCH")
                self.assertFalse(dis_dest.exists())

                rc_pres_no, info_pres_no = compose_gen.prepare_dlwb_override(
                    dis_state, None, probe_ports=False, expect_pre_sha=bad_sha
                )
                self.assertEqual(rc_pres_no, 2)
                self.assertEqual(info_pres_no["error"].code, "OTP_GENERATION_MISMATCH")

            rc_ok_no, info_ok_no = compose_gen.prepare_dlwb_override(
                dis_state, None, probe_ports=False, expect_pre_sha=key_a_sha
            )
            self.assertEqual(rc_ok_no, 0, info_ok_no)
            rc_ok_out, info_ok_out = compose_gen.prepare_dlwb_override(
                dis_state, dis_dest, probe_ports=False, expect_pre_sha=key_a_sha
            )
            self.assertEqual(rc_ok_out, 0, info_ok_out)
            self.assertTrue(dis_dest.is_file())

    def test_dl28_armed_stale_expect_pre_sha_refused_at_stage_and_verify(self):
        key_a = _b64url(b"\x71" * 32)
        key_b = _b64url(b"\x72" * 32)
        key_a_bytes = (key_a + "\n").encode("utf-8")
        key_b_bytes = (key_b + "\n").encode("utf-8")
        key_a_sha = hashlib.sha256(key_a_bytes).hexdigest()
        stale_sha = hashlib.sha256(key_b_bytes).hexdigest()
        base_services = {
            "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
            "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
            "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
            "rustfs-init": {"network_mode": "host", "image": "rustfs/rc:v0.1.38", "environment": {}},
            "mega2": {"network_mode": "host", "image": "genedna/mega2:latest", "environment": {}},
            "megaui-next": {"network_mode": "host", "image": "genedna/megaui:latest", "environment": {}},
            "megaui-collab": {"network_mode": "host", "image": "genedna/megaui-collab:latest", "environment": {}},
            "website-db-init": {"network_mode": "host", "image": "genedna/megaui-db-init:latest", "environment": {}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            state_dir = root / "state"
            auth_dir = state_dir / "secrets" / "p1"
            priv_dir = auth_dir / "private"
            priv_dir.mkdir(parents=True, mode=0o700)
            init_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(state_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_pre",
                    "megaui.feishu.app_secret": "pre-secret",
                    "megaui.feishu.otp_hmac_key": key_a,
                }
            )
            rc_i, err_i = compose_gen.commit_images(init_state, root / "init_ovr.yml")
            self.assertEqual(rc_i, 0, err_i)
            init_model = copy.deepcopy({"name": "p1", "services": base_services})
            init_model["services"]["megaui-next"]["environment"] = {
                "AUTH_MODE": "enterprise",
                "AUTH_PROVIDER": "feishu",
                "FEISHU_APP_ID": "cli_pre",
                "FEISHU_APP_SECRET": "pre-secret",
                "ENTERPRISE_OTP_HMAC_KEY": key_a,
            }
            init_env = sm.ensure_project_secrets(auth_dir, mode="megaui")
            sm.write_model(auth_dir, init_model, init_env, {"deployment.mode": "megaui"})
            final_json = root / "final.json"
            final_json.write_text(json.dumps(init_model), encoding="utf-8")
            staged_compose = root / "cand.yml"
            stage_dir = root / "stage"
            args = [
                str(auth_dir), "megaui", "postgres:5432", "keep", "", "",
                str(final_json), str(staged_compose), str(stage_dir),
            ]

            live_files = sorted(auth_dir.glob("*.env")) + [
                auth_dir / "deploy-local.compose.yml",
                auth_dir / sm.GENERATION_FILE,
            ]
            self.assertTrue(any(p.name == "megaui-next.env" for p in live_files))
            live_snapshot = {p: p.read_bytes() for p in live_files}
            key_path = priv_dir / "ENTERPRISE_OTP_HMAC_KEY"
            self.assertEqual(key_path.read_bytes(), key_a_bytes)

            with (
                mock.patch.dict(os.environ, {"DL28_OTP_EXPECT_PRE_ARMED": "1", "DL28_OTP_EXPECT_PRE_SHA": stale_sha}),
                mock.patch.object(sm, "inspect_volumes", return_value=False),
            ):
                with self.assertRaises(sm.Refusal) as stg_err:
                    sm.stage_candidate(args)
                self.assertEqual(stg_err.exception.code, "OTP_GENERATION_MISMATCH")
            for p, before_bytes in live_snapshot.items():
                self.assertEqual(p.read_bytes(), before_bytes)
            self.assertEqual(key_path.read_bytes(), key_a_bytes)

            with (
                mock.patch.dict(os.environ, {"DL28_OTP_EXPECT_PRE_ARMED": "1", "DL28_OTP_EXPECT_PRE_SHA": key_a_sha}),
                mock.patch.object(sm, "inspect_volumes", return_value=False),
            ):
                sm.stage_candidate(args)

            with (
                mock.patch.dict(os.environ, {"DL28_OTP_EXPECT_PRE_ARMED": "1", "DL28_OTP_EXPECT_PRE_SHA": stale_sha}),
                mock.patch.object(sm, "inspect_volumes", return_value=False),
            ):
                with self.assertRaises(sm.Refusal) as ver_err:
                    sm.verify_staged(args)
                self.assertEqual(ver_err.exception.code, "OTP_GENERATION_MISMATCH")
            for p, before_bytes in live_snapshot.items():
                self.assertEqual(p.read_bytes(), before_bytes)
            self.assertEqual(key_path.read_bytes(), key_a_bytes)

            # Also cover live key rotation between stage_candidate and verify_staged while armed SHA holds the old digest.
            key_path.write_bytes(key_b_bytes)
            os.chmod(key_path, 0o600)
            with (
                mock.patch.dict(os.environ, {"DL28_OTP_EXPECT_PRE_ARMED": "1", "DL28_OTP_EXPECT_PRE_SHA": key_a_sha}),
                mock.patch.object(sm, "inspect_volumes", return_value=False),
            ):
                with self.assertRaises(sm.Refusal) as rot_err:
                    sm.verify_staged(args)
                self.assertEqual(rot_err.exception.code, "OTP_GENERATION_MISMATCH")
            for p, before_bytes in live_snapshot.items():
                self.assertEqual(p.read_bytes(), before_bytes)
            self.assertEqual(key_path.read_bytes(), key_b_bytes)

    def test_dl28_external_rerun_reuses_or_refuses_managed_otp_when_private_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            state = schema.load_state(
                cli_values={
                    "deployment.non_interactive": True,
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extproj",
                    "access.scope": "local",
                    "database.mode": "external",
                    "compose.file": str(compose_path),
                    **ext_urls,
                },
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                },
            )
            plan = sm.external_plan(state["values"], "megaui")
            plan["web_exists"] = False
            plan["migrator_probed"] = False

            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(state)

            otp_file = compose_gen.dl28_otp_key_path(auth_dir)
            k1 = otp_file.read_text(encoding="utf-8").strip()
            schema._dl28_assert_otp_key(k1)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)

            # Case 1: partial restore omitting private/ENTERPRISE_OTP_HMAC_KEY preserves valid managed K1.
            otp_file.unlink()
            (auth_dir / "private" / compose_gen._DL28_OTP_OWNER_NAME).unlink(missing_ok=True)
            self.assertFalse(otp_file.exists())

            with (
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
            ):
                dry_model = copy.deepcopy(stock_model)
                sm._apply_external_compose_overrides(state, dry_model, plan=plan)
                self.assertEqual(
                    dry_model["services"]["megaui-next"]["environment"]["ENTERPRISE_OTP_HMAC_KEY"],
                    k1,
                )

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            ):
                sm.install_external_from_state(state)

            self.assertTrue(otp_file.is_file())
            self.assertEqual(stat.S_IMODE(otp_file.stat().st_mode), 0o600)
            self.assertEqual(otp_file.read_text(encoding="utf-8").strip(), k1)
            self.assertEqual(sm.read_env(auth_dir / "megaui-next.env")["ENTERPRISE_OTP_HMAC_KEY"], k1)

            # Case 2: missing private key + malformed managed ENTERPRISE_OTP_HMAC_KEY refuses before publication.
            otp_file.unlink()
            (auth_dir / "private" / compose_gen._DL28_OTP_OWNER_NAME).unlink(missing_ok=True)
            web_env_path = auth_dir / "megaui-next.env"
            orig_web_env = web_env_path.read_text(encoding="utf-8")
            bad_web_env = orig_web_env.replace(
                f"ENTERPRISE_OTP_HMAC_KEY={k1}",
                "ENTERPRISE_OTP_HMAC_KEY=not-a-valid-key==",
            )
            sm.atomic_write(web_env_path, bad_web_env)
            compose_before = (auth_dir / "deploy-local.compose.yml").read_bytes()
            gen_before = (auth_dir / sm.GENERATION_FILE).read_bytes()

            with self.assertRaises(sm.Refusal) as dry_bad:
                sm._apply_external_compose_overrides(state, copy.deepcopy(stock_model), plan=plan)
            self.assertEqual(dry_bad.exception.code, "INVALID_OTP_HMAC_KEY")

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", side_effect=AssertionError("docker compose up must not run")),
            ):
                with self.assertRaises(sm.Refusal) as inst_bad:
                    sm.install_external_from_state(state)
            self.assertEqual(inst_bad.exception.code, "INVALID_OTP_HMAC_KEY")
            self.assertFalse(otp_file.exists())
            self.assertEqual(web_env_path.read_text(encoding="utf-8"), bad_web_env)
            self.assertEqual((auth_dir / "deploy-local.compose.yml").read_bytes(), compose_before)
            self.assertEqual((auth_dir / sm.GENERATION_FILE).read_bytes(), gen_before)

    def test_dl28_ambiguous_legacy_publish_refusal_preserves_pending_otp_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "legacy_combined"
            re_auth = deploy_dir / "secrets" / "extlegacy"
            sm.private_root(re_auth, create=True)
            priv_dir = re_auth / "private"
            priv_dir.mkdir(mode=0o700, parents=True)

            initial_key = _b64url(b"K" * 32)
            replacement_key = _b64url(b"R" * 32)
            key_path = compose_gen.dl28_otp_key_path(re_auth)
            key_path.write_text(initial_key + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)
            override_dest = deploy_dir / "override.yml"
            override_dest.write_text("old-override\n", encoding="utf-8")
            os.chmod(override_dest, 0o600)

            cr_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "extlegacy",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": replacement_key,
                }
            )
            real_replace = os.replace
            with (
                mock.patch.object(compose_gen, "_dl28_restore_bytes_atomic", side_effect=SystemExit(99)),
                mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(99)),
            ):
                def crash_before_dest(src, dst):
                    if Path(dst).resolve() == override_dest.resolve():
                        raise SystemExit(99)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_before_dest):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(cr_state, override_dest)

            otp_journal = priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
            otp_bak = priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME
            self.assertTrue(otp_journal.is_file())
            self.assertTrue(otp_bak.is_file())
            self.assertEqual(key_path.read_text(encoding="utf-8").strip(), replacement_key)

            # Now attach the ambiguous legacy v1 reinstall journal + snapshots in the same authority root.
            owned_env_names = ("mega2.env", "postgres.env", "rustfs-init.env", "rustfs.env")
            re_compose = re_auth / "deploy-local.compose.yml"
            live_compose_text = json.dumps({"name": "extlegacy", "services": {"mega2": {"image": "mega2:2"}}}) + "\n"
            prior_compose_text = json.dumps({"name": "extlegacy", "services": {"mega2": {"image": "mega2:1"}}}) + "\n"
            sm.atomic_write(re_compose, live_compose_text)
            for fn in owned_env_names:
                sm.atomic_write(re_auth / fn, f"NEW_VALUE={fn}\n")
            sm.atomic_write(
                re_auth / sm.GENERATION_FILE,
                json.dumps({
                    "version": 1,
                    "complete": True,
                    "database_mode": "external",
                    "files": list(owned_env_names),
                }) + "\n",
            )
            prior_gen_bytes = json.dumps({
                "version": 1,
                "complete": True,
                "database_mode": "external",
                "files": list(owned_env_names),
            }).encode("utf-8") + b"\n"
            snap_dir = re_auth / sm.PUBLISH_SNAP_DIR
            sm.private_root(snap_dir, create=True)
            file_digests = {}
            for fn in owned_env_names:
                raw = f"OLD_VALUE={fn}\n".encode("utf-8")
                sm._write_atomic_raw(snap_dir / fn, raw)
                file_digests[fn] = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
            sm._write_atomic_raw(snap_dir / sm.GENERATION_FILE, prior_gen_bytes)
            file_digests[sm.GENERATION_FILE] = {
                "sha256": hashlib.sha256(prior_gen_bytes).hexdigest(),
                "bytes": len(prior_gen_bytes),
            }
            prior_compose_bytes = prior_compose_text.encode("utf-8")
            sm._write_atomic_raw(re_auth / sm.PUBLISH_COMPOSE_SNAP, prior_compose_bytes)
            re_journal = {
                "version": 1,
                "kind": "reinstall",
                "compose_path": str(re_compose),
                "compose_present": True,
                "compose_sha256": hashlib.sha256(prior_compose_bytes).hexdigest(),
                "compose_bytes": len(prior_compose_bytes),
                "owned_envs": list(owned_env_names),
                "file_digests": file_digests,
            }
            sm._write_atomic_raw(re_auth / sm.PUBLISH_TX, json.dumps(re_journal, sort_keys=True))

            preserved = {
                key_path: key_path.read_bytes(),
                otp_journal: otp_journal.read_bytes(),
                otp_bak: otp_bak.read_bytes(),
                override_dest: override_dest.read_bytes(),
                re_auth / sm.PUBLISH_TX: (re_auth / sm.PUBLISH_TX).read_bytes(),
                re_auth / sm.PUBLISH_COMPOSE_SNAP: (re_auth / sm.PUBLISH_COMPOSE_SNAP).read_bytes(),
                snap_dir / sm.GENERATION_FILE: (snap_dir / sm.GENERATION_FILE).read_bytes(),
                re_compose: re_compose.read_bytes(),
                re_auth / sm.GENERATION_FILE: (re_auth / sm.GENERATION_FILE).read_bytes(),
                **{snap_dir / fn: (snap_dir / fn).read_bytes() for fn in owned_env_names},
                **{re_auth / fn: (re_auth / fn).read_bytes() for fn in owned_env_names},
            }

            with self.assertRaises(sm.Refusal) as rec_err:
                sm._reconcile_interrupted_publication(re_auth, re_compose)
            self.assertEqual(rec_err.exception.code, "INVALID_PUBLISH_RECORD")

            rc_dlwb, info_dlwb = compose_gen.prepare_dlwb_override(
                cr_state, deploy_dir / "dlwb.yml", probe_ports=False
            )
            self.assertEqual(rc_dlwb, 2)
            self.assertEqual(info_dlwb["error"].code, "INVALID_PUBLISH_RECORD")

            # Codex R73 P1-1: wizard snapshot & direct pending-recovery CLIs must also validate
            # outstanding external PUBLISH_TX before mutating OTP journal/backup/key bytes.
            snap_out = root / "snap"
            with self.assertRaises(schema.ConfigError) as snap_err:
                compose_gen._dl28_cli(["dl28-otp-snapshot", str(priv_dir), str(snap_out)])
            self.assertEqual(snap_err.exception.code, "INVALID_PUBLISH_RECORD")
            self.assertFalse(snap_out.exists())

            with self.assertRaises(schema.ConfigError) as rec_cli_err:
                compose_gen._dl28_cli(["dl28-recover-pending", str(priv_dir)])
            self.assertEqual(rec_cli_err.exception.code, "INVALID_PUBLISH_RECORD")

            for path, before_bytes in preserved.items():
                self.assertEqual(path.read_bytes(), before_bytes, f"mutated {path}")

    def test_dl28_publication_lock_nonblocking_and_wizard_inherited_fd_no_deadlock(self):
        key_a = _b64url(b"\x91" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth = deploy_dir / "secrets" / "p1"
            priv = auth / "private"
            priv.mkdir(parents=True, mode=0o700)
            key_path = priv / "ENTERPRISE_OTP_HMAC_KEY"
            key_path.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(key_path, 0o600)
            lock_path = auth / "install.lock"
            pub_tx = auth / sm.PUBLISH_TX
            pub_tx.write_text("{}", encoding="utf-8")
            os.chmod(pub_tx, 0o600)

            state_file = root / "state.json"
            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )
            state_file.write_text(
                json.dumps(
                    {
                        "values": state["values"],
                        "provenance": state["provenance"],
                        "value_states": state["value_states"],
                    }
                ),
                encoding="utf-8",
            )

            child_code = (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from pathlib import Path; "
                "from deploy_local.py import compose_gen; "
                "st = compose_gen.load_state_document(Path(sys.argv[2])); "
                "rc, info = compose_gen.prepare_dlwb_override(st, Path(sys.argv[3]), probe_ports=False); "
                "print(rc, info['error'].code if rc else 'OK'); "
                "sys.exit(0 if rc == 0 else 2)"
            )

            # External process holding install.lock (no inherited fd env) + junk PUBLISH_TX ->
            # must refuse promptly (no deadlock!) with OTP_GENERATION_MISMATCH.
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                import fcntl as _fcntl
                _fcntl.flock(lock_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                proc_hold_junk = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", child_code, str(ROOT / "scripts"), str(state_file), str(root / "ov1.yml")],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc_hold_junk.returncode, 2, proc_hold_junk.stderr)
                self.assertIn("OTP_GENERATION_MISMATCH", proc_hold_junk.stdout)
            finally:
                os.close(lock_fd)

            # Free install.lock + junk PUBLISH_TX -> refuses with INVALID_PUBLISH_RECORD.
            proc_free_junk = subprocess.run(
                [sys.executable, "-I", "-B", "-c", child_code, str(ROOT / "scripts"), str(state_file), str(root / "ov2.yml")],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc_free_junk.returncode, 2, proc_free_junk.stderr)
            self.assertIn("INVALID_PUBLISH_RECORD", proc_free_junk.stdout)

            # Wizard parent holding install.lock on fd 8 with DL28_INSTALL_LOCK_FD=8 + stray PUBLISH_TX ->
            # must NOT deadlock and must immediately refuse INVALID_PUBLISH_RECORD across snapshot/recover/prepare-state.
            wiz_script = (
                'set -u; LOCK_PATH="$1"; PRIV_DIR="$2"; STATE_FILE="$3"; DEST="$4"; SCRIPTS="$5"; SNAP="$6"; '
                'exec 8>>"$LOCK_PATH"; '
                'python3 -I -B -c "import fcntl; fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)" 8>&8 || exit 9; '
                'export DL28_INSTALL_LOCK_FD=8; '
                'python3 -I -B "$SCRIPTS/deploy_local/py/compose_gen.py" dl28-otp-snapshot "$PRIV_DIR" "$SNAP"; echo "SNAP_RC=$?"; '
                'python3 -I -B "$SCRIPTS/deploy_local/py/compose_gen.py" dl28-recover-pending "$PRIV_DIR"; echo "REC_RC=$?"; '
                'python3 -I -B "$SCRIPTS/deploy_local/py/compose_gen.py" prepare-state "$STATE_FILE" "$DEST" --no-probe; echo "PREP_RC=$?"'
            )
            proc_wiz = subprocess.run(
                ["bash", "-c", wiz_script, "bash", str(lock_path), str(priv), str(state_file), str(root / "ov3.yml"), str(ROOT / "scripts"), str(root / "snap_bak")],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertIn("SNAP_RC=2", proc_wiz.stdout)
            self.assertIn("REC_RC=2", proc_wiz.stdout)
            self.assertIn("PREP_RC=2", proc_wiz.stdout)
            self.assertEqual(proc_wiz.stderr.count("INVALID_PUBLISH_RECORD"), 3, proc_wiz.stderr)
            self.assertFalse((root / "snap_bak").exists())

    def test_dl28_external_dry_run_skips_otp_lock_file_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth = deploy_dir / "secrets" / "p1"
            priv = auth / "private"
            priv.mkdir(parents=True, mode=0o700)
            state = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "p1",
                    "database.mode": "external",
                    "database.external_prebuilt": True,
                    "database.external_admin_url": "postgres://admin:pass@127.0.0.1:5432/postgres",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                },
                environ={},
            )
            model = {"services": {"mega2": {}, "megaui-next": {"environment": {}}}}
            sm._apply_external_compose_overrides(state, model, dry_run=True)
            self.assertFalse((priv / ".otp-key.lock").exists())
            self.assertFalse((priv / "ENTERPRISE_OTP_HMAC_KEY").exists())
            self.assertEqual(sorted(p.name for p in priv.iterdir()), [])

    def test_dl28_external_dry_run_refuses_pending_and_preserves_swaps_byte_for_byte(self):
        key_a = _b64url(b"\x61" * 32)
        key_b = _b64url(b"\x62" * 32)

        def snapshot_tree(root_dir):
            snap = {}
            for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
                dirnames.sort()
                filenames.sort()
                for name in dirnames + filenames:
                    full = Path(dirpath) / name
                    rel = str(full.relative_to(root_dir))
                    st = full.lstat()
                    mode = stat.S_IMODE(st.st_mode)
                    if stat.S_ISLNK(st.st_mode):
                        snap[rel] = ("link", mode, os.readlink(full))
                    elif stat.S_ISDIR(st.st_mode):
                        snap[rel] = ("dir", mode, None)
                    else:
                        snap[rel] = ("file", mode, full.read_bytes())
            return snap

        def make_ext_state_and_model(deploy_dir):
            st = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "deployment.deploy_dir": str(deploy_dir),
                    "deployment.project_name": "p1",
                    "database.mode": "external",
                    "database.external_prebuilt": True,
                    "database.external_admin_url": "postgres://admin:pass@127.0.0.1:5432/postgres",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                },
                environ={},
            )
            mdl = {"services": {"mega2": {}, "megaui-next": {"environment": {}}}}
            return st, mdl

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()

            # 1) Clean completed swap (live key_b, no pending journal): dry_run resolves key_b without creating lock.
            clean_deploy = root / "clean" / "deploy"
            clean_auth = clean_deploy / "secrets" / "p1"
            clean_priv = clean_auth / "private"
            clean_priv.mkdir(parents=True, mode=0o700)
            clean_key = clean_priv / "ENTERPRISE_OTP_HMAC_KEY"
            clean_key.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(clean_key, 0o600)
            clean_ovr = root / "clean" / "override.yml"
            clean_ovr.write_text("prior-clean\n", encoding="utf-8")
            os.chmod(clean_ovr, 0o600)
            rot_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(clean_deploy),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": key_b,
                }
            )
            rc_rot, err_rot = compose_gen.commit_images(rot_state, clean_ovr)
            self.assertEqual(rc_rot, 0, err_rot)
            (clean_priv / ".otp-key.lock").unlink(missing_ok=True)
            clean_tree_before = snapshot_tree(clean_auth)
            clean_ovr_before = clean_ovr.read_bytes()
            ext_state1, ext_model1 = make_ext_state_and_model(clean_deploy)
            sm._apply_external_compose_overrides(ext_state1, ext_model1, dry_run=True)
            self.assertEqual(ext_model1["services"]["megaui-next"]["environment"]["ENTERPRISE_OTP_HMAC_KEY"], key_b)
            self.assertFalse((clean_priv / ".otp-key.lock").exists())
            self.assertEqual(snapshot_tree(clean_auth), clean_tree_before)
            self.assertEqual(clean_ovr.read_bytes(), clean_ovr_before)

            # 2) Completed swap with committing journal + backup still present: dry_run refuses before lock/cleanup.
            comp_deploy = root / "comp_pending" / "deploy"
            comp_auth = comp_deploy / "secrets" / "p1"
            comp_priv = comp_auth / "private"
            comp_priv.mkdir(parents=True, mode=0o700)
            comp_key = comp_priv / "ENTERPRISE_OTP_HMAC_KEY"
            comp_key.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(comp_key, 0o600)
            comp_ovr = root / "comp_pending" / "override.yml"
            comp_ovr.write_text("prior-comp\n", encoding="utf-8")
            os.chmod(comp_ovr, 0o600)
            comp_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(comp_deploy),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": key_b,
                }
            )
            captured = {}
            real_fsync_dir = compose_gen._dl28_fsync_dir
            pending_file = comp_priv / compose_gen._DL28_PENDING_COMMIT_NAME
            bak_file = comp_priv / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME

            def capture_after_both_replaces(directory):
                res = real_fsync_dir(directory)
                if (
                    not captured
                    and Path(directory).resolve() == comp_priv.resolve()
                    and pending_file.exists()
                    and comp_key.exists()
                    and comp_key.read_text(encoding="utf-8").strip() == key_b
                    and comp_ovr.exists()
                    and key_b in comp_ovr.read_text(encoding="utf-8")
                ):
                    captured["pending"] = pending_file.read_bytes()
                    captured["bak"] = bak_file.read_bytes()
                return res

            with mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=capture_after_both_replaces):
                rc_comp, err_comp = compose_gen.commit_images(comp_state, comp_ovr)
            self.assertEqual(rc_comp, 0, err_comp)
            self.assertIn("pending", captured)
            pending_file.write_bytes(captured["pending"])
            os.chmod(pending_file, 0o600)
            bak_file.write_bytes(captured["bak"])
            os.chmod(bak_file, 0o600)
            (comp_priv / ".otp-key.lock").unlink(missing_ok=True)
            comp_tree_before = snapshot_tree(comp_auth)
            comp_ovr_before = comp_ovr.read_bytes()
            ext_state2, ext_model2 = make_ext_state_and_model(comp_deploy)
            with self.assertRaises(sm.Refusal) as comp_err:
                sm._apply_external_compose_overrides(ext_state2, ext_model2, dry_run=True)
            self.assertEqual(comp_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertFalse((comp_priv / ".otp-key.lock").exists())
            self.assertEqual(comp_key.read_text(encoding="utf-8").strip(), key_b)
            self.assertEqual(snapshot_tree(comp_auth), comp_tree_before)
            self.assertEqual(comp_ovr.read_bytes(), comp_ovr_before)

            # 3) Interrupted/partial swap (key_b live, prior override, rolling_back journal): dry_run refuses before lock/rollback.
            part_deploy = root / "partial" / "deploy"
            part_auth = part_deploy / "secrets" / "p1"
            part_priv = part_auth / "private"
            part_priv.mkdir(parents=True, mode=0o700)
            part_key = part_priv / "ENTERPRISE_OTP_HMAC_KEY"
            part_key.write_text(key_a + "\n", encoding="utf-8")
            os.chmod(part_key, 0o600)
            part_ovr = root / "partial" / "override.yml"
            part_ovr.write_text("prior-partial\n", encoding="utf-8")
            os.chmod(part_ovr, 0o600)
            part_state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(part_deploy),
                    "deployment.project_name": "p1",
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": key_b,
                }
            )
            real_replace = os.replace
            with mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(95)):
                def crash_before_dest(src, dst):
                    if Path(dst).resolve() == part_ovr.resolve():
                        raise SystemExit(95)
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=crash_before_dest):
                    with self.assertRaises(SystemExit):
                        compose_gen.commit_images(part_state, part_ovr)
            self.assertEqual(part_key.read_text(encoding="utf-8").strip(), key_b)
            part_pending = part_priv / compose_gen._DL28_PENDING_COMMIT_NAME
            self.assertEqual(json.loads(part_pending.read_text(encoding="utf-8"))["phase"], "rolling_back")
            (part_priv / ".otp-key.lock").unlink(missing_ok=True)
            part_tree_before = snapshot_tree(part_auth)
            part_ovr_before = part_ovr.read_bytes()
            ext_state3, ext_model3 = make_ext_state_and_model(part_deploy)
            with self.assertRaises(sm.Refusal) as part_err:
                sm._apply_external_compose_overrides(ext_state3, ext_model3, dry_run=True)
            self.assertEqual(part_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertFalse((part_priv / ".otp-key.lock").exists())
            self.assertEqual(part_key.read_text(encoding="utf-8").strip(), key_b)
            self.assertEqual(snapshot_tree(part_auth), part_tree_before)
            self.assertEqual(part_ovr.read_bytes(), part_ovr_before)

            # 4) Malformed pending journal with existing live key_b: dry_run refuses without creating .otp-key.lock.
            bad_deploy = root / "malformed" / "deploy"
            bad_auth = bad_deploy / "secrets" / "p1"
            bad_priv = bad_auth / "private"
            bad_priv.mkdir(parents=True, mode=0o700)
            bad_key = bad_priv / "ENTERPRISE_OTP_HMAC_KEY"
            bad_key.write_text(key_b + "\n", encoding="utf-8")
            os.chmod(bad_key, 0o600)
            bad_pending = bad_priv / compose_gen._DL28_PENDING_COMMIT_NAME
            bad_pending.write_bytes(b"{malformed-json\n")
            os.chmod(bad_pending, 0o600)
            bad_tree_before = snapshot_tree(bad_auth)
            ext_state4, ext_model4 = make_ext_state_and_model(bad_deploy)
            with self.assertRaises(sm.Refusal) as bad_err:
                sm._apply_external_compose_overrides(ext_state4, ext_model4, dry_run=True)
            self.assertEqual(bad_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertFalse((bad_priv / ".otp-key.lock").exists())
            self.assertEqual(bad_key.read_text(encoding="utf-8").strip(), key_b)
            self.assertEqual(snapshot_tree(bad_auth), bad_tree_before)

            # 5) Pending journal with absent key_path and managed megaui-next.env present: still refuses dry_run.
            abs_deploy = root / "absent_with_managed" / "deploy"
            abs_auth = abs_deploy / "secrets" / "p1"
            abs_priv = abs_auth / "private"
            abs_priv.mkdir(parents=True, mode=0o700)
            (abs_auth / "deploy-local.compose.yml").write_text("{}\n", encoding="utf-8")
            os.chmod(abs_auth / "deploy-local.compose.yml", 0o600)
            (abs_auth / "megaui-next.env").write_text(f"ENTERPRISE_OTP_HMAC_KEY={key_b}\n", encoding="utf-8")
            os.chmod(abs_auth / "megaui-next.env", 0o600)
            (abs_auth / sm.GENERATION_FILE).write_text(
                json.dumps({"complete": True, "mode": "megaui", "files": ["megaui-next.env"]}),
                encoding="utf-8",
            )
            os.chmod(abs_auth / sm.GENERATION_FILE, 0o600)
            (abs_priv / compose_gen._DL28_PENDING_COMMIT_NAME).write_bytes(b"{pending\n")
            os.chmod(abs_priv / compose_gen._DL28_PENDING_COMMIT_NAME, 0o600)
            abs_tree_before = snapshot_tree(abs_auth)
            ext_state5, ext_model5 = make_ext_state_and_model(abs_deploy)
            with self.assertRaises(sm.Refusal) as abs_err:
                sm._apply_external_compose_overrides(ext_state5, ext_model5, dry_run=True)
            self.assertEqual(abs_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertFalse((abs_priv / ".otp-key.lock").exists())
            self.assertEqual(snapshot_tree(abs_auth), abs_tree_before)

    def test_dl28_pending_recovery_refuses_same_byte_later_otp_owner(self):
        real_replace = os.replace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            priv_dir = deploy_dir / "secrets" / "mega2" / "private"
            priv_dir.mkdir(mode=0o700, parents=True)
            key_path = compose_gen.dl28_otp_key_path(deploy_dir / "secrets" / "mega2")
            dest = deploy_dir / "override.yml"
            dest.write_bytes(b"old-override\n")
            os.chmod(dest, 0o640)
            state = _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                }
            )

            def crash_after_key_before_dest(src, dst):
                if Path(dst).resolve() == dest.resolve():
                    raise SystemExit(99)
                return real_replace(src, dst)

            with (
                mock.patch.object(compose_gen, "_dl28_restore_target", side_effect=SystemExit(99)),
                mock.patch("os.replace", side_effect=crash_after_key_before_dest),
            ):
                with self.assertRaises(SystemExit):
                    compose_gen.prepare_dlwb_override(state, dest, probe_ports=False)

            pending_path = priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
            owner_path = priv_dir / compose_gen._DL28_OTP_OWNER_NAME
            self.assertTrue(pending_path.exists())
            self.assertTrue(key_path.exists())
            self.assertFalse(json.loads(pending_path.read_text(encoding="utf-8")).get("prior_key_exists"))
            journal_doc = json.loads(pending_path.read_text(encoding="utf-8"))
            journal_doc["phase"] = "rolling_back"
            pending_path.write_text(json.dumps(journal_doc), encoding="utf-8")
            os.chmod(pending_path, 0o600)
            key_bytes = key_path.read_bytes()
            compose_gen._dl28_write_otp_owner(
                priv_dir,
                writer_id="compose-later",
                key_sha256=hashlib.sha256(key_bytes).hexdigest(),
            )
            preserved = {
                key_path: key_path.read_bytes(),
                owner_path: owner_path.read_bytes(),
                dest: dest.read_bytes(),
                pending_path: pending_path.read_bytes(),
            }
            bak_path = priv_dir / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME
            if bak_path.exists():
                preserved[bak_path] = bak_path.read_bytes()
            owner_doc = json.loads(owner_path.read_text(encoding="utf-8"))
            self.assertEqual(owner_doc["writer_id"], "compose-later")
            self.assertEqual(owner_doc["key_sha256"], hashlib.sha256(key_bytes).hexdigest())

            with self.assertRaises(schema.ConfigError) as err_ctx:
                compose_gen._cli(["dl28-recover-pending", str(priv_dir)])
            self.assertEqual(err_ctx.exception.code, "OTP_GENERATION_MISMATCH")
            for path, raw in preserved.items():
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(path.read_bytes(), raw, f"mutated {path}")
            self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(owner_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o640)
            self.assertEqual(stat.S_IMODE(pending_path.stat().st_mode), 0o600)
            self.assertEqual(json.loads(owner_path.read_text(encoding="utf-8"))["writer_id"], "compose-later")
            self.assertEqual(json.loads(pending_path.read_text(encoding="utf-8"))["phase"], "rolling_back")

    def test_dl28_malformed_generation_refuses_destructive_first_install_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            auth_dir = root / "secrets" / "extproj"
            sm.private_root(auth_dir, create=True)
            self.assertEqual(stat.S_IMODE(auth_dir.stat().st_mode), 0o700)
            live_compose = auth_dir / "deploy-local.compose.yml"
            web_env = auth_dir / "megaui-next.env"
            gen_path = auth_dir / sm.GENERATION_FILE
            journal_path = auth_dir / sm.PUBLISH_TX
            live_compose.write_text("{}", encoding="utf-8")
            web_env.write_text("FEISHU_APP_ID=demo\n", encoding="utf-8")
            gen_path.write_text("{", encoding="utf-8")
            journal = dict(
                version=1,
                kind="first-install",
                publication_id="a" * 32,
                phase="committing",
                compose_path=str(live_compose),
                compose_present=False,
                compose_sha256=None,
                compose_bytes=0,
                file_digests={},
                owned_envs=["megaui-next.env"],
            )
            journal_path.write_text(json.dumps(journal), encoding="utf-8")
            for path in (live_compose, web_env, gen_path, journal_path):
                os.chmod(path, 0o600)
            preserved = {
                live_compose: live_compose.read_bytes(),
                web_env: web_env.read_bytes(),
                gen_path: gen_path.read_bytes(),
                journal_path: journal_path.read_bytes(),
            }

            with self.assertRaises(sm.Refusal) as err_ctx:
                sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(err_ctx.exception.code, "INVALID_PUBLISH_RECORD")
            for path, raw in preserved.items():
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(path.read_bytes(), raw, f"mutated {path}")
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_dl28_committed_publication_missing_web_env_refuses_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:pw@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:pw@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:pw@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:pw@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:pw@db.example:5432/postgres?sslmode=require",
            }
            base_cli = {
                "deployment.non_interactive": True,
                "deployment.mode": "megaui",
                "deployment.deploy_dir": str(deploy_dir),
                "deployment.project_name": "extproj",
                "access.scope": "local",
                "database.mode": "external",
                "compose.file": str(compose_path),
                **ext_urls,
            }
            k1 = _b64url(b"\xa1" * 32)
            k2 = _b64url(b"\xa2" * 32)
            state1 = schema.load_state(
                cli_values=base_cli,
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                    "ENTERPRISE_OTP_HMAC_KEY": k1,
                },
            )
            state2 = schema.load_state(
                cli_values=base_cli,
                environ={
                    "FEISHU_ENABLED": "true",
                    "FEISHU_APP_ID": "cli_demo",
                    "FEISHU_APP_SECRET": "demo-secret",
                    "ENTERPRISE_OTP_HMAC_KEY": k2,
                },
            )
            plan = sm.external_plan(state1["values"], "megaui")
            plan["web_exists"] = False
            plan["migrator_probed"] = False

            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            install_patches = (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            )
            with install_patches[0], install_patches[1], install_patches[2], install_patches[3], install_patches[4], install_patches[5]:
                sm.install_external_from_state(state1)

            live_compose = auth_dir / "deploy-local.compose.yml"
            web_env = auth_dir / "megaui-next.env"
            self.assertTrue(web_env.is_file())
            self.assertFalse((auth_dir / sm.PUBLISH_TX).exists())

            def stop_before_cleanup(_root):
                raise SystemExit(95)

            with (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
                mock.patch.object(sm, "_cleanup_committed_publication", side_effect=stop_before_cleanup),
            ):
                with self.assertRaises(SystemExit) as stop_ctx:
                    sm.install_external_from_state(state2)
                self.assertEqual(stop_ctx.exception.code, 95)

            journal_path = auth_dir / sm.PUBLISH_TX
            gen_path = auth_dir / sm.GENERATION_FILE
            snap_path = auth_dir / sm.PUBLISH_COMPOSE_SNAP
            snap_dir = auth_dir / sm.PUBLISH_SNAP_DIR
            self.assertTrue(journal_path.is_file())
            self.assertTrue(live_compose.is_file())
            self.assertTrue(gen_path.is_file())
            self.assertTrue(web_env.is_file())
            journal_doc = json.loads(journal_path.read_text(encoding="utf-8"))
            gen_doc = sm._read_generation(auth_dir)
            self.assertEqual(journal_doc.get("phase"), "committing")
            self.assertIs(gen_doc.get("complete"), True)
            self.assertEqual(gen_doc.get("publication_id"), journal_doc.get("publication_id"))
            self.assertIn("megaui-next.env", gen_doc.get("files") or [])
            self.assertTrue(snap_path.exists() or snap_dir.exists())

            web_env.unlink()
            self.assertFalse(web_env.exists())
            preserved = {
                journal_path: journal_path.read_bytes(),
                gen_path: gen_path.read_bytes(),
                live_compose: live_compose.read_bytes(),
            }
            if snap_path.exists():
                preserved[snap_path] = snap_path.read_bytes()
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}

            with self.assertRaises(sm.Refusal) as preview_err:
                sm._validate_publish_tx_read_only(auth_dir, live_compose)
            self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as reconcile_err:
                sm._reconcile_interrupted_publication(auth_dir, live_compose)
            self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")

            self.assertFalse(web_env.exists())
            for path, raw in preserved.items():
                self.assertTrue(path.exists(), f"missing {path}")
                self.assertEqual(path.read_bytes(), raw, f"mutated {path}")
            self.assertEqual(sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else [], snap_names)
            for name, raw in snap_bytes.items():
                self.assertEqual((snap_dir / name).read_bytes(), raw, f"mutated snapshot {name}")
            self.assertTrue(journal_path.is_file())
            self.assertTrue(snap_path.exists() or snap_dir.exists())


    def _dl28_interrupted_rotation_fixture(self, root, key_a, key_b):
        """Commit A, then stop B after the owner write and before the key replace."""
        deploy_dir = root / "deploy"
        priv_dir = deploy_dir / "secrets" / "mega2" / "private"
        priv_dir.mkdir(mode=0o700, parents=True)
        key_path = compose_gen.dl28_otp_key_path(deploy_dir / "secrets" / "mega2")
        dest = deploy_dir / "override.yml"
        dest.write_bytes(b"old-override\n")
        os.chmod(dest, 0o640)

        def state_for(key):
            return _megaui_state(
                **{
                    "deployment.deploy_dir": str(deploy_dir),
                    "megaui.feishu.enabled": True,
                    "megaui.feishu.app_id": "cli_x",
                    "megaui.feishu.app_secret": "s3cret-value",
                    "megaui.feishu.otp_hmac_key": key,
                }
            )

        compose_gen.prepare_dlwb_override(state_for(key_a), dest, probe_ports=False)
        prior_key_bytes = key_path.read_bytes()
        owner_path = priv_dir / compose_gen._DL28_OTP_OWNER_NAME
        prior_owner_bytes = owner_path.read_bytes()
        pending_path = priv_dir / compose_gen._DL28_PENDING_COMMIT_NAME
        real_replace = os.replace

        def stop_before_key_replace(src, dst):
            if Path(dst).resolve() == key_path.resolve():
                raise SystemExit(99)
            return real_replace(src, dst)

        with (
            mock.patch.object(compose_gen, "_dl28_restore_otp_owner", side_effect=SystemExit(99)),
            mock.patch("os.replace", side_effect=stop_before_key_replace),
        ):
            with self.assertRaises(SystemExit):
                compose_gen.prepare_dlwb_override(state_for(key_b), dest, probe_ports=False)
        self.assertTrue(pending_path.is_file())
        self.assertEqual(key_path.read_bytes(), prior_key_bytes)
        journal = json.loads(pending_path.read_text(encoding="utf-8"))
        owner = json.loads(owner_path.read_text(encoding="utf-8"))
        self.assertEqual(owner["writer_id"], journal["writer_id"])
        self.assertEqual(owner["key_sha256"], journal["expected_new_key_sha256"])
        self.assertNotEqual(owner["key_sha256"], hashlib.sha256(prior_key_bytes).hexdigest())
        return priv_dir, key_path, dest, pending_path, owner_path, prior_key_bytes, prior_owner_bytes

    def test_dl28_interrupted_rotation_recovers_prior_owner_idempotently(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            key_a = _b64url(b"\xa1" * 32)
            key_b = _b64url(b"\xa2" * 32)
            (priv_dir, key_path, _dest, pending_path, owner_path,
             prior_key_bytes, prior_owner_bytes) = self._dl28_interrupted_rotation_fixture(root, key_a, key_b)
            for _attempt in range(2):
                compose_gen._cli(["dl28-recover-pending", str(priv_dir)])
                self.assertEqual(key_path.read_bytes(), prior_key_bytes)
                self.assertEqual(owner_path.read_bytes(), prior_owner_bytes)
                self.assertFalse(pending_path.exists())

    def test_dl28_interrupted_owner_restore_is_recovered_on_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            key_a = _b64url(b"\xa1" * 32)
            key_b = _b64url(b"\xa2" * 32)
            (priv_dir, key_path, _dest, pending_path, owner_path,
             prior_key_bytes, prior_owner_bytes) = self._dl28_interrupted_rotation_fixture(root, key_a, key_b)
            # Stop the first recovery after the prior key is back but before its owner is.
            with mock.patch.object(compose_gen, "_dl28_restore_otp_owner", side_effect=SystemExit(99)):
                with self.assertRaises(SystemExit):
                    compose_gen._cli(["dl28-recover-pending", str(priv_dir)])
            self.assertTrue(pending_path.is_file())
            self.assertEqual(key_path.read_bytes(), prior_key_bytes)
            journal = json.loads(pending_path.read_text(encoding="utf-8"))
            owner = json.loads(owner_path.read_text(encoding="utf-8"))
            self.assertEqual(owner["key_sha256"], journal["expected_new_key_sha256"])
            for _attempt in range(2):
                compose_gen._cli(["dl28-recover-pending", str(priv_dir)])
                self.assertEqual(key_path.read_bytes(), prior_key_bytes)
                self.assertEqual(owner_path.read_bytes(), prior_owner_bytes)
                self.assertFalse(pending_path.exists())

    def test_dl28_interrupted_rotation_still_refuses_a_foreign_writer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            key_a = _b64url(b"\xa1" * 32)
            key_b = _b64url(b"\xa2" * 32)
            (priv_dir, key_path, _dest, pending_path, owner_path,
             prior_key_bytes, _prior_owner_bytes) = self._dl28_interrupted_rotation_fixture(root, key_a, key_b)
            journal = json.loads(pending_path.read_text(encoding="utf-8"))
            compose_gen._dl28_write_otp_owner(
                priv_dir, writer_id="foreign-writer", key_sha256=journal["expected_new_key_sha256"]
            )
            preserved = {
                key_path: key_path.read_bytes(),
                pending_path: pending_path.read_bytes(),
                owner_path: owner_path.read_bytes(),
            }
            with self.assertRaises(schema.ConfigError) as err_ctx:
                compose_gen._cli(["dl28-recover-pending", str(priv_dir)])
            self.assertEqual(err_ctx.exception.code, "OTP_GENERATION_MISMATCH")
            for path, raw in preserved.items():
                self.assertEqual(path.read_bytes(), raw)

    def test_dl28_numeric_generation_complete_flag_is_invalid(self):
        markers = [
            '{"version":1,"complete":1,"files":["megaui-next.env"]}',
            '{"version":1,"complete":0,"files":["megaui-next.env"]}',
            '{"version":1,"complete":1.0,"files":["megaui-next.env"]}',
            '{"version":1,"complete":0.0,"files":["megaui-next.env"]}',
            "{",
        ]
        for marker in markers:
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                auth_dir = root / "secrets" / "extproj"
                sm.private_root(auth_dir, create=True)
                live_compose = auth_dir / "deploy-local.compose.yml"
                web_env = auth_dir / "megaui-next.env"
                gen_path = auth_dir / sm.GENERATION_FILE
                journal_path = auth_dir / sm.PUBLISH_TX
                live_compose.write_text("{}", encoding="utf-8")
                web_env.write_text("FEISHU_APP_ID=demo\n", encoding="utf-8")
                gen_path.write_text(marker, encoding="utf-8")
                journal = dict(
                    version=1,
                    kind="first-install",
                    publication_id="a" * 32,
                    phase="committing",
                    compose_path=str(live_compose),
                    compose_present=False,
                    compose_sha256=None,
                    compose_bytes=0,
                    file_digests={},
                    owned_envs=["megaui-next.env"],
                )
                journal_path.write_text(json.dumps(journal), encoding="utf-8")
                for path in (live_compose, web_env, gen_path, journal_path):
                    os.chmod(path, 0o600)
                preserved = {path: path.read_bytes() for path in (live_compose, web_env, gen_path, journal_path)}
                with self.assertRaises(sm.Refusal) as err_ctx:
                    sm._reconcile_interrupted_publication(auth_dir, live_compose)
                self.assertEqual(err_ctx.exception.code, "INVALID_PUBLISH_RECORD")
                for path, raw in preserved.items():
                    self.assertTrue(path.exists(), f"missing {path}")
                    self.assertEqual(path.read_bytes(), raw, f"mutated {path}")

    def test_dl28_committed_publication_rejects_truncated_and_stale_web_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "extproj"
            compose_path = root / "ext-megaui.json"
            stock_model = {
                "name": "extproj",
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    **upgrade_jobs("genedna/mega2:latest"),
                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                    "website-db-init": {
                        "image": "genedna/megaui-db-init:latest",
                        "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                        "environment": {},
                    },
                },
            }
            compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
            ext_urls = {
                "database.external_admin_url": "postgres://adm:***@db.example:5432/postgres?sslmode=require",
                "database.external_mega2_url": "postgres://m2:***@db.example:5432/mega2?sslmode=require",
                "database.external_megaui_url": "postgres://ui:***@db.example:5432/megaui?sslmode=require",
                "database.external_migrator_url": "postgres://mig:***@db.example:5432/megaui?sslmode=require",
                "database.external_db_init_admin_url": "postgres://dbadm:***@db.example:5432/postgres?sslmode=require",
            }
            base_cli = {
                "deployment.non_interactive": True,
                "deployment.mode": "megaui",
                "deployment.deploy_dir": str(deploy_dir),
                "deployment.project_name": "extproj",
                "access.scope": "local",
                "database.mode": "external",
                "compose.file": str(compose_path),
                **ext_urls,
            }
            k1 = _b64url(b"\xa1" * 32)
            k2 = _b64url(b"\xa2" * 32)
            state1 = schema.load_state(
                cli_values=base_cli,
                environ={"FEISHU_ENABLED": "true", "FEISHU_APP_ID": "cli_demo",
                         "FEISHU_APP_SECRET": "demo-secret", "ENTERPRISE_OTP_HMAC_KEY": k1},
            )
            state2 = schema.load_state(
                cli_values=base_cli,
                environ={"FEISHU_ENABLED": "true", "FEISHU_APP_ID": "cli_demo",
                         "FEISHU_APP_SECRET": "demo-secret", "ENTERPRISE_OTP_HMAC_KEY": k2},
            )
            plan = sm.external_plan(state1["values"], "megaui")
            plan["web_exists"] = False
            plan["migrator_probed"] = False

            def fake_quiet(cmd, *_args, **_kwargs):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(stock_model)
                return ""

            install_patches = (
                mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
                mock.patch.object(sm, "quiet", side_effect=fake_quiet),
                mock.patch.object(sm, "inspect_model_storage", return_value=False),
                mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
                mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
                mock.patch.object(sm, "_persist_external_topology_state"),
            )
            with install_patches[0], install_patches[1], install_patches[2], install_patches[3], install_patches[4], install_patches[5]:
                sm.install_external_from_state(state1)
            with (
                install_patches[0], install_patches[1], install_patches[2],
                install_patches[3], install_patches[4], install_patches[5],
                mock.patch.object(sm, "_cleanup_committed_publication", side_effect=SystemExit(95)),
            ):
                with self.assertRaises(SystemExit):
                    sm.install_external_from_state(state2)

            live_compose = auth_dir / "deploy-local.compose.yml"
            web_env = auth_dir / "megaui-next.env"
            journal_path = auth_dir / sm.PUBLISH_TX
            gen_path = auth_dir / sm.GENERATION_FILE
            snap_path = auth_dir / sm.PUBLISH_COMPOSE_SNAP
            snap_dir = auth_dir / sm.PUBLISH_SNAP_DIR
            journal_doc = json.loads(journal_path.read_text(encoding="utf-8"))
            self.assertIn("expected_env_sha256", journal_doc)
            good_env = web_env.read_bytes()
            self.assertEqual(
                hashlib.sha256(good_env).hexdigest(), journal_doc["expected_env_sha256"]["megaui-next.env"]
            )
            # The intact generation is recognized, so the positive path still works.
            sm._validate_publish_tx_read_only(auth_dir, live_compose)
            preserved = {
                journal_path: journal_path.read_bytes(),
                gen_path: gen_path.read_bytes(),
                live_compose: live_compose.read_bytes(),
            }
            if snap_path.exists():
                preserved[snap_path] = snap_path.read_bytes()
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}

            for mutated in (b"", b"FEISHU_APP_ID=stale\n"):
                with self.subTest(mutated=mutated):
                    web_env.write_bytes(mutated)
                    os.chmod(web_env, 0o600)
                    with self.assertRaises(sm.Refusal) as preview_err:
                        sm._validate_publish_tx_read_only(auth_dir, live_compose)
                    self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
                    with self.assertRaises(sm.Refusal) as reconcile_err:
                        sm._reconcile_interrupted_publication(auth_dir, live_compose)
                    self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
                    self.assertEqual(web_env.read_bytes(), mutated)
                    for path, raw in preserved.items():
                        self.assertTrue(path.exists(), f"missing {path}")
                        self.assertEqual(path.read_bytes(), raw, f"mutated {path}")
                    self.assertEqual(
                        sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else [], snap_names
                    )
                    for name, raw in snap_bytes.items():
                        self.assertEqual((snap_dir / name).read_bytes(), raw)
            web_env.write_bytes(good_env)
            os.chmod(web_env, 0o600)
            sm._validate_publish_tx_read_only(auth_dir, live_compose)

    def _dl28_external_reinstall_stopped_before_cleanup(self, root, *, second_key, rewrite_key=None, drop_owner=False):
        """Install once, then stop the reinstall after commit and before cleanup."""
        deploy_dir = root / "deploy"
        auth_dir = deploy_dir / "secrets" / "extproj"
        compose_path = root / "ext-megaui.json"
        stock_model = {
            "name": "extproj",
            "services": {
                "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                **upgrade_jobs("genedna/mega2:latest"),
                "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                "megaui-next": {"image": "genedna/megaui:latest", "environment": {"PORT": "7001"}},
                "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {"MEGA_COLLAB_PORT": "7002"}},
                "website-db-init": {
                    "image": "genedna/megaui-db-init:latest",
                    "command": ["/bin/sh", "-ec", "\n".join(compose_gen._WEBSITE_DB_INIT_STOCK_LINES)],
                    "environment": {},
                },
            },
        }
        compose_path.write_text(json.dumps(stock_model, indent=2), encoding="utf-8")
        ext_urls = {
            "database.external_admin_url": "postgres://adm:***@db.example:5432/postgres?sslmode=require",
            "database.external_mega2_url": "postgres://m2:***@db.example:5432/mega2?sslmode=require",
            "database.external_megaui_url": "postgres://ui:***@db.example:5432/megaui?sslmode=require",
            "database.external_migrator_url": "postgres://mig:***@db.example:5432/megaui?sslmode=require",
            "database.external_db_init_admin_url": "postgres://dbadm:***@db.example:5432/postgres?sslmode=require",
        }
        base_cli = {
            "deployment.non_interactive": True,
            "deployment.mode": "megaui",
            "deployment.deploy_dir": str(deploy_dir),
            "deployment.project_name": "extproj",
            "access.scope": "local",
            "database.mode": "external",
            "compose.file": str(compose_path),
            **ext_urls,
        }
        k1 = _b64url(b"\xa1" * 32)
        state1 = schema.load_state(
            cli_values=base_cli,
            environ={
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_demo",
                "FEISHU_APP_SECRET": "demo-secret",
                "ENTERPRISE_OTP_HMAC_KEY": k1,
            },
        )
        state2 = schema.load_state(
            cli_values=base_cli,
            environ={
                "FEISHU_ENABLED": "true",
                "FEISHU_APP_ID": "cli_demo",
                "FEISHU_APP_SECRET": "demo-secret",
                "ENTERPRISE_OTP_HMAC_KEY": second_key,
            },
        )
        plan = sm.external_plan(state1["values"], "megaui")
        plan["web_exists"] = False
        plan["migrator_probed"] = False

        def fake_quiet(cmd, *_args, **_kwargs):
            if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                return json.dumps(stock_model)
            return ""

        install_patches = (
            mock.patch.object(sm, "_verify_external_with_migrator", return_value=copy.deepcopy(plan)),
            mock.patch.object(sm, "quiet", side_effect=fake_quiet),
            mock.patch.object(sm, "inspect_model_storage", return_value=False),
            mock.patch.object(sm, "_excluded_external_container_ids", return_value=[]),
            mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=0)),
            mock.patch.object(sm, "_persist_external_topology_state"),
        )
        with install_patches[0], install_patches[1], install_patches[2], install_patches[3], install_patches[4], install_patches[5]:
            sm.install_external_from_state(state1)
        if rewrite_key is not None or drop_owner:
            key_path = auth_dir / "private" / "ENTERPRISE_OTP_HMAC_KEY"
            if drop_owner:
                (auth_dir / "private" / compose_gen._DL28_OTP_OWNER_NAME).unlink(missing_ok=True)
            if rewrite_key is not None:
                key_path.write_bytes(rewrite_key)
                os.chmod(key_path, 0o600)
        with (
            install_patches[0], install_patches[1], install_patches[2],
            install_patches[3], install_patches[4], install_patches[5],
            mock.patch.object(sm, "_cleanup_committed_publication", side_effect=SystemExit(95)),
        ):
            with self.assertRaises(SystemExit) as stop_ctx:
                sm.install_external_from_state(state2)
            self.assertEqual(stop_ctx.exception.code, 95)
        live_compose = auth_dir / "deploy-local.compose.yml"
        web_env = auth_dir / "megaui-next.env"
        journal_path = auth_dir / sm.PUBLISH_TX
        gen_path = auth_dir / sm.GENERATION_FILE
        snap_path = auth_dir / sm.PUBLISH_COMPOSE_SNAP
        snap_dir = auth_dir / sm.PUBLISH_SNAP_DIR
        key_path = auth_dir / "private" / "ENTERPRISE_OTP_HMAC_KEY"
        self.assertTrue(journal_path.is_file())
        self.assertTrue(web_env.is_file())
        self.assertTrue(key_path.is_file())
        sm._validate_publish_tx_read_only(auth_dir, live_compose)
        return {
            "auth_dir": auth_dir,
            "live_compose": live_compose,
            "web_env": web_env,
            "journal_path": journal_path,
            "gen_path": gen_path,
            "snap_path": snap_path,
            "snap_dir": snap_dir,
            "key_path": key_path,
            "k1": k1,
        }

    def _dl28_assert_publish_evidence(self, paths, preserved, snap_names, snap_bytes):
        for path, raw in preserved.items():
            self.assertTrue(path.exists(), f"missing {path}")
            self.assertEqual(path.read_bytes(), raw, f"mutated {path}")
        snap_dir = paths["snap_dir"]
        self.assertEqual(sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else [], snap_names)
        for name, raw in snap_bytes.items():
            self.assertEqual((snap_dir / name).read_bytes(), raw, f"mutated snapshot {name}")
        self.assertTrue(paths["journal_path"].is_file())

    def test_dl28_shortened_generation_manifest_cannot_hide_missing_web_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            paths = self._dl28_external_reinstall_stopped_before_cleanup(root, second_key=_b64url(b"\xa2" * 32))
            gen_doc = json.loads(paths["gen_path"].read_text(encoding="utf-8"))
            self.assertIn("megaui-next.env", gen_doc["files"])
            gen_doc["files"].remove("megaui-next.env")
            paths["gen_path"].write_text(json.dumps(gen_doc), encoding="utf-8")
            os.chmod(paths["gen_path"], 0o600)
            paths["web_env"].unlink()
            preserved = {
                paths["journal_path"]: paths["journal_path"].read_bytes(),
                paths["gen_path"]: paths["gen_path"].read_bytes(),
                paths["live_compose"]: paths["live_compose"].read_bytes(),
                paths["key_path"]: paths["key_path"].read_bytes(),
            }
            if paths["snap_path"].exists():
                preserved[paths["snap_path"]] = paths["snap_path"].read_bytes()
            snap_dir = paths["snap_dir"]
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}
            with self.assertRaises(sm.Refusal) as preview_err:
                sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as reconcile_err:
                sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
            self.assertFalse(paths["web_env"].exists())
            self._dl28_assert_publish_evidence(paths, preserved, snap_names, snap_bytes)

    def test_dl28_truncated_and_stale_live_compose_are_not_committed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            paths = self._dl28_external_reinstall_stopped_before_cleanup(root, second_key=_b64url(b"\xa2" * 32))
            journal_doc = json.loads(paths["journal_path"].read_text(encoding="utf-8"))
            good_compose = paths["live_compose"].read_bytes()
            self.assertEqual(len(good_compose), journal_doc["expected_live_compose_bytes"])
            self.assertEqual(hashlib.sha256(good_compose).hexdigest(), journal_doc["expected_live_compose_sha256"])
            preserved = {
                paths["journal_path"]: paths["journal_path"].read_bytes(),
                paths["gen_path"]: paths["gen_path"].read_bytes(),
                paths["web_env"]: paths["web_env"].read_bytes(),
                paths["key_path"]: paths["key_path"].read_bytes(),
            }
            if paths["snap_path"].exists():
                preserved[paths["snap_path"]] = paths["snap_path"].read_bytes()
            snap_dir = paths["snap_dir"]
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}
            for mutated in (b"", b"services: {}\n"):
                with self.subTest(mutated=mutated):
                    paths["live_compose"].write_bytes(mutated)
                    os.chmod(paths["live_compose"], 0o600)
                    with self.assertRaises(sm.Refusal) as preview_err:
                        sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
                    self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
                    with self.assertRaises(sm.Refusal) as reconcile_err:
                        sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
                    self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
                    self.assertEqual(paths["live_compose"].read_bytes(), mutated)
                    self._dl28_assert_publish_evidence(paths, preserved, snap_names, snap_bytes)
            paths["live_compose"].write_bytes(good_compose)
            os.chmod(paths["live_compose"], 0o600)
            sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])

    def test_dl28_reused_otp_key_is_bound_into_commit_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            reused = _b64url(b"\xa1" * 32)
            paths = self._dl28_external_reinstall_stopped_before_cleanup(root, second_key=reused)
            journal_doc = json.loads(paths["journal_path"].read_text(encoding="utf-8"))
            self.assertNotIn("otp_rollback", journal_doc)
            self.assertEqual(
                journal_doc["expected_otp_key_sha256"],
                hashlib.sha256(paths["key_path"].read_bytes()).hexdigest(),
            )
            web_line = f"ENTERPRISE_OTP_HMAC_KEY={reused}\n".encode("ascii")
            self.assertIn(web_line, paths["web_env"].read_bytes())
            swapped = (_b64url(b"B" * 32) + "\n").encode("ascii")
            paths["key_path"].write_bytes(swapped)
            os.chmod(paths["key_path"], 0o600)
            preserved = {
                paths["journal_path"]: paths["journal_path"].read_bytes(),
                paths["gen_path"]: paths["gen_path"].read_bytes(),
                paths["live_compose"]: paths["live_compose"].read_bytes(),
                paths["web_env"]: paths["web_env"].read_bytes(),
                paths["key_path"]: paths["key_path"].read_bytes(),
            }
            if paths["snap_path"].exists():
                preserved[paths["snap_path"]] = paths["snap_path"].read_bytes()
            snap_dir = paths["snap_dir"]
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}
            with self.assertRaises(sm.Refusal) as preview_err:
                sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as reconcile_err:
                sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
            self.assertEqual(stat.S_IMODE(paths["key_path"].stat().st_mode), 0o600)
            self._dl28_assert_publish_evidence(paths, preserved, snap_names, snap_bytes)

        reused = _b64url(b"\xa1" * 32)
        for label, raw in (
            ("nolf", reused.encode("ascii")),
            ("crlf", (reused + "\r\n").encode("ascii")),
        ):
            with self.subTest(framing=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    paths = self._dl28_external_reinstall_stopped_before_cleanup(
                        root, second_key=reused, rewrite_key=raw, drop_owner=True
                    )
                    journal_doc = json.loads(paths["journal_path"].read_text(encoding="utf-8"))
                    self.assertNotIn("otp_rollback", journal_doc)
                    self.assertEqual(paths["key_path"].read_bytes(), raw)
                    self.assertEqual(
                        journal_doc["expected_otp_key_sha256"],
                        hashlib.sha256(raw).hexdigest(),
                    )
                    sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
                    sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
                    self.assertFalse(paths["journal_path"].exists())
                    self.assertEqual(paths["key_path"].read_bytes(), raw)

    def test_dl28_completed_publication_missing_compose_refuses_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            paths = self._dl28_external_reinstall_stopped_before_cleanup(
                root, second_key=_b64url(b"\xa2" * 32)
            )
            paths["live_compose"].unlink()
            preserved = {
                paths["journal_path"]: paths["journal_path"].read_bytes(),
                paths["gen_path"]: paths["gen_path"].read_bytes(),
                paths["web_env"]: paths["web_env"].read_bytes(),
                paths["key_path"]: paths["key_path"].read_bytes(),
            }
            if paths["snap_path"].exists():
                preserved[paths["snap_path"]] = paths["snap_path"].read_bytes()
            snap_dir = paths["snap_dir"]
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}
            with self.assertRaises(sm.Refusal) as preview_err:
                sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as reconcile_err:
                sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
            self.assertFalse(paths["live_compose"].exists())
            self._dl28_assert_publish_evidence(paths, preserved, snap_names, snap_bytes)

    def test_dl28_committed_publication_rejects_stale_secret_empty_env_and_foreign_owner(self):
        reused = _b64url(b"\xa1" * 32)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            paths = self._dl28_external_reinstall_stopped_before_cleanup(root, second_key=reused)
            good_env = paths["web_env"].read_bytes()
            stale_env = good_env.replace(b"FEISHU_APP_SECRET=demo-secret\n", b"FEISHU_APP_SECRET=stale-secret\n")
            self.assertNotEqual(stale_env, good_env)
            self.assertIn(f"ENTERPRISE_OTP_HMAC_KEY={reused}\n".encode("ascii"), stale_env)
            paths["web_env"].write_bytes(stale_env)
            os.chmod(paths["web_env"], 0o600)
            preserved = {
                paths["journal_path"]: paths["journal_path"].read_bytes(),
                paths["gen_path"]: paths["gen_path"].read_bytes(),
                paths["live_compose"]: paths["live_compose"].read_bytes(),
                paths["key_path"]: paths["key_path"].read_bytes(),
                paths["web_env"]: paths["web_env"].read_bytes(),
            }
            if paths["snap_path"].exists():
                preserved[paths["snap_path"]] = paths["snap_path"].read_bytes()
            snap_dir = paths["snap_dir"]
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}
            with self.assertRaises(sm.Refusal) as preview_err:
                sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as reconcile_err:
                sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
            self._dl28_assert_publish_evidence(paths, preserved, snap_names, snap_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            paths = self._dl28_external_reinstall_stopped_before_cleanup(
                root, second_key=_b64url(b"\xa2" * 32)
            )
            mega_env = paths["auth_dir"] / "mega2.env"
            self.assertTrue(mega_env.is_file())
            mega_env.write_bytes(b"")
            os.chmod(mega_env, 0o600)
            preserved = {
                paths["journal_path"]: paths["journal_path"].read_bytes(),
                paths["gen_path"]: paths["gen_path"].read_bytes(),
                paths["live_compose"]: paths["live_compose"].read_bytes(),
                paths["web_env"]: paths["web_env"].read_bytes(),
                paths["key_path"]: paths["key_path"].read_bytes(),
                mega_env: mega_env.read_bytes(),
            }
            if paths["snap_path"].exists():
                preserved[paths["snap_path"]] = paths["snap_path"].read_bytes()
            snap_dir = paths["snap_dir"]
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}
            with self.assertRaises(sm.Refusal) as preview_err:
                sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as reconcile_err:
                sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
            self._dl28_assert_publish_evidence(paths, preserved, snap_names, snap_bytes)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            paths = self._dl28_external_reinstall_stopped_before_cleanup(
                root, second_key=_b64url(b"\xa2" * 32)
            )
            owner_path = paths["auth_dir"] / "private" / compose_gen._DL28_OTP_OWNER_NAME
            compose_gen._dl28_write_otp_owner(
                paths["auth_dir"] / "private",
                writer_id="foreign-writer",
                key_sha256=hashlib.sha256(paths["key_path"].read_bytes()).hexdigest(),
            )
            preserved = {
                paths["journal_path"]: paths["journal_path"].read_bytes(),
                paths["gen_path"]: paths["gen_path"].read_bytes(),
                paths["live_compose"]: paths["live_compose"].read_bytes(),
                paths["web_env"]: paths["web_env"].read_bytes(),
                paths["key_path"]: paths["key_path"].read_bytes(),
                owner_path: owner_path.read_bytes(),
            }
            if paths["snap_path"].exists():
                preserved[paths["snap_path"]] = paths["snap_path"].read_bytes()
            snap_dir = paths["snap_dir"]
            snap_names = sorted(p.name for p in snap_dir.iterdir()) if snap_dir.exists() else []
            snap_bytes = {name: (snap_dir / name).read_bytes() for name in snap_names}
            with self.assertRaises(sm.Refusal) as preview_err:
                sm._validate_publish_tx_read_only(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(preview_err.exception.code, "INVALID_PUBLISH_RECORD")
            with self.assertRaises(sm.Refusal) as reconcile_err:
                sm._reconcile_interrupted_publication(paths["auth_dir"], paths["live_compose"])
            self.assertEqual(reconcile_err.exception.code, "INVALID_PUBLISH_RECORD")
            self._dl28_assert_publish_evidence(paths, preserved, snap_names, snap_bytes)

    def _dl28_completed_swap_with_reinstated_journal(self, root):
        key_a = _b64url(b"\x61" * 32)
        key_b = _b64url(b"\x62" * 32)
        comp_deploy = root / "comp_pending" / "deploy"
        comp_priv = comp_deploy / "secrets" / "p1" / "private"
        comp_priv.mkdir(parents=True, mode=0o700)
        comp_key = comp_priv / "ENTERPRISE_OTP_HMAC_KEY"
        comp_key.write_text(key_a + "\n", encoding="utf-8")
        os.chmod(comp_key, 0o600)
        comp_ovr = root / "comp_pending" / "override.yml"
        comp_ovr.write_text("prior-comp\n", encoding="utf-8")
        os.chmod(comp_ovr, 0o600)
        comp_state = _megaui_state(
            **{
                "deployment.deploy_dir": str(comp_deploy),
                "deployment.project_name": "p1",
                "megaui.feishu.enabled": True,
                "megaui.feishu.app_id": "cli_x",
                "megaui.feishu.app_secret": "s3cret-value",
                "megaui.feishu.otp_hmac_key": key_b,
            }
        )
        captured = {}
        real_fsync_dir = compose_gen._dl28_fsync_dir
        pending_file = comp_priv / compose_gen._DL28_PENDING_COMMIT_NAME
        bak_file = comp_priv / compose_gen._DL28_PRIOR_OVERRIDE_BAK_NAME

        def capture_after_both_replaces(directory):
            res = real_fsync_dir(directory)
            if (
                not captured
                and Path(directory).resolve() == comp_priv.resolve()
                and pending_file.exists()
                and comp_key.exists()
                and comp_key.read_text(encoding="utf-8").strip() == key_b
                and comp_ovr.exists()
                and key_b in comp_ovr.read_text(encoding="utf-8")
            ):
                captured["pending"] = pending_file.read_bytes()
                captured["bak"] = bak_file.read_bytes()
            return res

        with mock.patch.object(compose_gen, "_dl28_fsync_dir", side_effect=capture_after_both_replaces):
            rc_comp, err_comp = compose_gen.commit_images(comp_state, comp_ovr)
        self.assertEqual(rc_comp, 0, err_comp)
        self.assertIn("pending", captured)
        pending_file.write_bytes(captured["pending"])
        os.chmod(pending_file, 0o600)
        bak_file.write_bytes(captured["bak"])
        os.chmod(bak_file, 0o600)
        (comp_priv / ".otp-key.lock").unlink(missing_ok=True)
        return comp_priv, comp_key, comp_ovr, pending_file, bak_file

    def test_dl28_committed_swap_refuses_foreign_owner_and_loose_key_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            comp_priv, comp_key, comp_ovr, pending_file, bak_file = self._dl28_completed_swap_with_reinstated_journal(root)
            owner_path = comp_priv / compose_gen._DL28_OTP_OWNER_NAME
            compose_gen._dl28_write_otp_owner(
                comp_priv,
                writer_id="compose-later",
                key_sha256=hashlib.sha256(comp_key.read_bytes()).hexdigest(),
            )
            preserved = {
                comp_key: comp_key.read_bytes(),
                comp_ovr: comp_ovr.read_bytes(),
                pending_file: pending_file.read_bytes(),
                bak_file: bak_file.read_bytes(),
                owner_path: owner_path.read_bytes(),
            }
            with self.assertRaises(schema.ConfigError) as foreign_err:
                compose_gen._cli(["dl28-recover-pending", str(comp_priv)])
            self.assertEqual(foreign_err.exception.code, "OTP_GENERATION_MISMATCH")
            for path, raw in preserved.items():
                self.assertEqual(path.read_bytes(), raw, f"mutated {path}")
            self.assertTrue(pending_file.is_file())
            self.assertTrue(bak_file.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            comp_priv, comp_key, comp_ovr, pending_file, bak_file = self._dl28_completed_swap_with_reinstated_journal(root)
            os.chmod(comp_key, 0o640)
            preserved = {
                comp_key: comp_key.read_bytes(),
                comp_ovr: comp_ovr.read_bytes(),
                pending_file: pending_file.read_bytes(),
                bak_file: bak_file.read_bytes(),
            }
            owner_path = comp_priv / compose_gen._DL28_OTP_OWNER_NAME
            if owner_path.exists():
                preserved[owner_path] = owner_path.read_bytes()
            with self.assertRaises(schema.ConfigError) as mode_err:
                compose_gen._cli(["dl28-recover-pending", str(comp_priv)])
            self.assertEqual(mode_err.exception.code, "OTP_COMMIT_RECOVERY_FAILED")
            self.assertEqual(stat.S_IMODE(comp_key.stat().st_mode), 0o640)
            for path, raw in preserved.items():
                self.assertEqual(path.read_bytes(), raw, f"mutated {path}")
            self.assertTrue(pending_file.is_file())
            self.assertTrue(bak_file.is_file())


if __name__ == "__main__":
    unittest.main()
