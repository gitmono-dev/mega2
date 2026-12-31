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


class OptionsSchemaTests(unittest.TestCase):
    def test_dl04_schema_has_50_options_and_complete_metadata(self):
        self.assertGreaterEqual(len(schema.OPTIONS), 50)
        required = {"type", "default", "secret", "persist", "aliases", "description"}
        for key, metadata in schema.OPTIONS.items():
            with self.subTest(key=key):
                self.assertEqual(key, key.lower())
                self.assertIn(".", key)
                self.assertFalse(required - metadata.keys())
                self.assertIsInstance(metadata["aliases"], list)
                self.assertIsInstance(metadata["secret"], bool)
                self.assertIsInstance(metadata["persist"], bool)
        self.assertIn("deployment.accept_image_drift", schema.OPTIONS)
        self.assertEqual(schema.OPTIONS["deployment.accept_image_drift"]["type"], "boolean")
        self.assertEqual(schema.OPTIONS["deployment.accept_image_drift"]["cli"], "--accept-image-drift")
        for ephemeral in (
            "deployment.accept_image_drift",
            "deployment.non_interactive",
            "deployment.dry_run",
            "deployment.confirm_wipe",
        ):
            self.assertFalse(schema.OPTIONS[ephemeral]["persist"])

    def test_dl04_every_scalar_has_a_four_state_label(self):
        state = schema.load_state(environ={})
        self.assertEqual(set(state["values"]), set(schema.OPTIONS))
        self.assertEqual(set(state["value_states"]), set(schema.OPTIONS))
        self.assertEqual(set(state["provenance"]), set(schema.OPTIONS))
        self.assertTrue(set(state["value_states"].values()) <= set(schema.VALUE_STATES))
        self.assertTrue(set(state["provenance"].values()) <= set(schema.PROVENANCE))
        schema.apply_value(state, "deployment.project_name", "alpha", "tui")
        self.assertEqual(state["value_states"]["deployment.project_name"], "explicit")
        self.assertEqual(state["provenance"]["deployment.project_name"], "tui")
        schema.apply_value(state, "megaui.site_name", "", "tui")
        self.assertEqual(state["value_states"]["megaui.site_name"], "explicit-empty")

    def test_dl04_persistence_excludes_auto_unset_and_nonpersistent_values(self):
        state = schema.load_state(environ={})
        schema.apply_value(state, "deployment.project_name", "alpha", "tui")
        schema.apply_value(state, "megaui.site_name", "", "tui")
        schema.apply_value(state, "test.password", "not-for-disk", "tui")
        schema.apply_value(state, "deployment.accept_image_drift", True, "cli")
        schema.apply_value(state, "deployment.non_interactive", True, "cli")
        schema.apply_value(state, "deployment.dry_run", True, "cli")
        schema.apply_value(state, "deployment.confirm_wipe", True, "cli")
        saved = schema.persistent_state(state)
        self.assertEqual(saved["deployment.project_name"], "alpha")
        self.assertEqual(saved["megaui.site_name"], "")
        self.assertNotIn("paths.secrets_dir", saved)
        self.assertNotIn("mega2.public_url", saved)
        self.assertNotIn("test.password", saved)
        for ephemeral in (
            "deployment.accept_image_drift",
            "deployment.non_interactive",
            "deployment.dry_run",
            "deployment.confirm_wipe",
        ):
            self.assertNotIn(ephemeral, saved)
        for key, value in saved.items():
            self.assertIn(state["value_states"][key], ("explicit", "explicit-empty"))
            self.assertTrue(schema.OPTIONS[key]["persist"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            schema.save_state(state, path)
            reloaded = schema.load_state(saved_path=path, environ={})
            for ephemeral in (
                "deployment.accept_image_drift",
                "deployment.non_interactive",
                "deployment.dry_run",
                "deployment.confirm_wipe",
            ):
                self.assertFalse(reloaded["values"][ephemeral])
                self.assertEqual(reloaded["provenance"][ephemeral], "default")

    def test_dl04_reload_recomputes_auto_urls_and_secret_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = schema.load_state(environ={})
            schema.apply_value(state, "deployment.project_name", "alpha", "tui")
            schema.save_state(state, path)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("paths.secrets_dir", saved["values"])
            self.assertNotIn("mega2.public_url", saved["values"])
            loaded = schema.load_state(
                saved_path=path,
                environ={"MEGA2_DEPLOY_DIR": "/srv/mega2"},
                cli_values={"ports.mega2_http": 19000},
            )
            self.assertEqual(loaded["values"]["paths.secrets_dir"], "/srv/mega2/secrets/alpha")
            self.assertEqual(loaded["value_states"]["paths.secrets_dir"], "auto")
            self.assertEqual(loaded["values"]["mega2.public_url"], "http://127.0.0.1:19000")
            self.assertEqual(loaded["provenance"]["mega2.public_url"], "default")

    def test_dl04_reload_preserves_manual_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = schema.load_state(environ={})
            schema.apply_value(state, "mega2.public_url", "https://git.example.test", "tui")
            schema.apply_value(state, "paths.secrets_dir", "/manual/secrets", "tui")
            schema.save_state(state, path)
            loaded = schema.load_state(
                saved_path=path,
                cli_values={"ports.mega2_http": 19001, "deployment.deploy_dir": "/other"},
            )
            self.assertEqual(loaded["values"]["mega2.public_url"], "https://git.example.test")
            self.assertEqual(loaded["provenance"]["mega2.public_url"], "saved")
            self.assertEqual(loaded["values"]["paths.secrets_dir"], "/manual/secrets")

    def test_dl04_dump_defaults_is_json_schema_and_byte_identical(self):
        direct = app.render(["--dump-defaults"])
        subcommand = app.render(["config", "defaults"])
        self.assertEqual(direct, subcommand)
        document = json.loads(direct)
        self.assertEqual(document["type"], "object")
        self.assertIn("options", document)
        self.assertIn("properties", document)
        self.assertFalse(document["additionalProperties"])
        self.assertIn("deployment", document["properties"])

    def test_dl04_config_show_is_deterministic_and_has_provenance(self):
        first = app.render(["config", "show"], environ={"MEGA2_DEPLOY_DIR": "/tmp/m2-test"})
        second = app.render(["config", "show"], environ={"MEGA2_DEPLOY_DIR": "/tmp/m2-test"})
        self.assertEqual(first, second)
        document = json.loads(first)
        self.assertIn("provenance", document)
        self.assertIn("value_states", document)
        self.assertEqual(document["provenance"]["deployment.deploy_dir"], "env")
        self.assertEqual(document["paths"]["secrets_dir"], "/tmp/m2-test/secrets/mega2")

    def test_dl04_explicit_empty_round_trip_differs_from_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = schema.load_state(environ={})
            schema.apply_value(state, "megaui.admin_emails", "", "tui")
            self.assertEqual(state["value_states"]["megaui.admin_emails"], "explicit-empty")
            schema.save_state(state, path)
            loaded = schema.load_state(saved_path=path, environ={})
            self.assertEqual(loaded["values"]["megaui.admin_emails"], "")
            self.assertEqual(loaded["value_states"]["megaui.admin_emails"], "explicit-empty")
            self.assertEqual(loaded["provenance"]["megaui.admin_emails"], "saved")
            self.assertEqual(loaded["value_states"]["ai.base_url"], "unset")

    def test_dl04_atomic_state_file_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private" / "state.json"
            state = schema.load_state(environ={})
            schema.apply_value(state, "deployment.project_name", "alpha", "tui")
            schema.save_state(state, path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(path.parent.glob("*.tmp-*")), [])

    def test_dl04_bundled_cli_exports_and_runtime_cleanup(self):
        script_bytes = SCRIPT.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            os.chmod(tmp_root, 0o700)
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env["TMPDIR"] = str(tmp_root)
            env["MEGA2_DEPLOY_DIR"] = "/tmp/m2-test"

            p_sub = subprocess.run(["bash", str(SCRIPT), "config", "defaults"], env=env, capture_output=True, text=False)
            p_flag = subprocess.run(["bash", str(SCRIPT), "--dump-defaults"], env=env, capture_output=True, text=False)
            p_pipe = subprocess.run(
                ["bash", "-s", "--", "--dump-defaults"],
                input=script_bytes,
                env=env,
                capture_output=True,
                text=False,
            )
            self.assertEqual(p_sub.returncode, 0, p_sub.stderr.decode("utf-8", "replace"))
            self.assertEqual(p_flag.returncode, 0, p_flag.stderr.decode("utf-8", "replace"))
            self.assertEqual(p_pipe.returncode, 0, p_pipe.stderr.decode("utf-8", "replace"))
            self.assertEqual(p_sub.stdout, p_flag.stdout)
            self.assertEqual(p_pipe.stdout, p_flag.stdout)
            defaults_doc = json.loads(p_sub.stdout.decode("utf-8"))
            self.assertEqual(defaults_doc["type"], "object")
            self.assertIn("options", defaults_doc)

            p_show = subprocess.run(["bash", str(SCRIPT), "config", "show"], env=env, capture_output=True, text=False)
            p_print = subprocess.run(["bash", str(SCRIPT), "--print-config"], env=env, capture_output=True, text=False)
            self.assertEqual(p_show.returncode, 0, p_show.stderr.decode("utf-8", "replace"))
            self.assertEqual(p_print.returncode, 0, p_print.stderr.decode("utf-8", "replace"))
            self.assertEqual(p_show.stdout, p_print.stdout)
            show_doc = json.loads(p_show.stdout.decode("utf-8"))
            self.assertIn("provenance", show_doc)
            self.assertIn("value_states", show_doc)
            self.assertEqual(show_doc["paths"]["secrets_dir"], "/tmp/m2-test/secrets/mega2")

            p_bad = subprocess.run(["bash", str(SCRIPT), "config", "unknown"], env=env, capture_output=True, text=True)
            self.assertEqual(p_bad.returncode, 2)
            bad_doc = json.loads(p_bad.stderr)
            self.assertEqual(bad_doc["error"]["code"], "UNKNOWN_ARGUMENT")
            self.assertEqual(list(tmp_root.glob("deploy-local-py.*")), [])
            self.assertEqual(list(tmp_root.glob("deploy-local.*")), [])

    def test_dl04_cli_ignores_inherited_runtime_env_and_rejects_normalized_root(self):
        for bad_root in ("/", "///", "/.", "/tmp/.."):
            with self.assertRaises(schema.ConfigError):
                schema.coerce_value("deployment.deploy_dir", bad_root)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            os.chmod(tmp_root, 0o700)
            caller_rt = tmp_root / "caller-rt"
            caller_tmp = tmp_root / "caller-tmp"
            caller_rt.mkdir()
            caller_tmp.mkdir()
            (caller_rt / "keep.txt").write_text("keep-rt", encoding="utf-8")
            (caller_tmp / "keep.txt").write_text("keep-tmp", encoding="utf-8")

            link_parent = tmp_root / "parent-link"
            link_parent.symlink_to(caller_rt)
            with self.assertRaises(schema.ConfigError):
                schema.save_state(schema.load_state(environ={}), link_parent / "state.json")
            target_file = caller_tmp / "real-state.json"
            link_file = tmp_root / "state-link.json"
            link_file.symlink_to(target_file)
            with self.assertRaises(schema.ConfigError):
                schema.save_state(schema.load_state(environ={}), link_file)

            env = dict(
                os.environ,
                TMPDIR=str(tmp_root),
                SCRIPT_RUNTIME_DIR=str(caller_rt),
                TMP_DIR=str(caller_tmp),
                DL_OWNED_RUNTIME_DIR=str(caller_rt),
                DL_OWNED_TMP_DIR=str(caller_tmp),
            )
            proc = subprocess.run(["bash", str(SCRIPT), "--dump-defaults"], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((caller_rt / "keep.txt").read_text(encoding="utf-8"), "keep-rt")
            self.assertEqual((caller_tmp / "keep.txt").read_text(encoding="utf-8"), "keep-tmp")
            self.assertEqual(list(tmp_root.glob("deploy-local-py.*")), [])

    def test_dl04_null_rejected_on_nonnullable_options_and_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_saved = Path(tmp) / "bad-saved.json"
            for key in ("deployment.deploy_dir", "deployment.project_name", "ports.web", "ports.collab", "ports.mega2_http"):
                with self.assertRaises(schema.ConfigError) as ctx:
                    schema.coerce_value(key, None)
                self.assertEqual(ctx.exception.code, "INVALID_VALUE")
                with self.assertRaises(schema.ConfigError):
                    schema.load_state(environ={}, config_values={key: None})
                bad_saved.write_text(json.dumps({"schema_version": 1, "values": {key: None}}), encoding="utf-8")
                with self.assertRaises(schema.ConfigError):
                    schema.load_state(saved_path=bad_saved, environ={})

        state = schema.load_state(environ={}, config_values={"paths.data_dir": None, "images.restart_policy": None})
        self.assertIsNone(state["values"]["paths.data_dir"])
        self.assertIsNone(state["values"]["images.restart_policy"])

        js = schema.json_schema()
        props = js["properties"]
        self.assertEqual(props["deployment"]["properties"]["deploy_dir"]["type"], "string")
        self.assertEqual(props["deployment"]["properties"]["project_name"]["type"], "string")
        self.assertEqual(props["ports"]["properties"]["web"]["type"], "integer")
        self.assertEqual(props["ports"]["properties"]["web"]["minimum"], 1024)
        self.assertEqual(props["ports"]["properties"]["web"]["maximum"], 65535)
        self.assertEqual(props["paths"]["properties"]["data_dir"]["type"], ["string", "null"])
        self.assertEqual(props["images"]["properties"]["restart_policy"]["type"], ["string", "null"])

    def test_dl04_control_chars_rejected_across_all_types(self):
        cases = (
            ("test.account", "true\r"),
            ("test.account", "false\n"),
            ("test.account", "true\x00"),
            ("megaui.smtp_port", "587\n"),
            ("ssh.port", "2222\n"),
            ("oci.max_upload_chunk_bytes", "1G\n"),
            ("deployment.deploy_dir", "/tmp/m2\t"),
            ("compose.base_url", "https://example.test\r"),
            ("ui.lang", "zh\n"),
            ("deployment.project_name", "alpha\x1b"),
        )
        for key, bad_val in cases:
            with self.subTest(key=key, bad_val=repr(bad_val)):
                with self.assertRaises(schema.ConfigError) as ctx:
                    schema.coerce_value(key, bad_val)
                self.assertEqual(ctx.exception.code, "CONTROL_CHARACTER")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            os.chmod(tmp_root, 0o700)
            for env_key, env_val in (
                ("MEGA2_SSH_PORT", "2222\n"),
                ("MEGA2_TEST_ACCOUNT", "true\r"),
                ("MEGA2_OCI_MAX_LAYER_SIZE", "1G\n"),
            ):
                env = {
                    k: v
                    for k, v in os.environ.items()
                    if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
                }
                env["TMPDIR"] = str(tmp_root)
                env[env_key] = env_val
                proc = subprocess.run(["bash", str(SCRIPT), "config", "show"], env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(json.loads(proc.stderr)["error"]["code"], "CONTROL_CHARACTER")
            self.assertEqual(list(tmp_root.glob("deploy-local-py.*")), [])

    def test_dl04_symlink_ancestor_and_read_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            real_dir = tmp_root / "real"
            real_dir.mkdir(mode=0o755)
            os.chmod(real_dir, 0o755)
            link_dir = tmp_root / "linkdir"
            link_dir.symlink_to(real_dir)

            state = schema.load_state(environ={})
            schema.apply_value(state, "deployment.project_name", "alpha", "tui")
            with self.assertRaises(schema.ConfigError) as ctx:
                schema.save_state(state, link_dir / "sub" / "state.json")
            self.assertEqual(ctx.exception.code, "UNSAFE_PATH")
            self.assertFalse((real_dir / "sub").exists())
            self.assertEqual(real_dir.stat().st_mode & 0o777, 0o755)

            real_state = real_dir / "real-state.json"
            schema.save_state(state, real_state)
            link_state = tmp_root / "link-state.json"
            link_state.symlink_to(real_state)
            with self.assertRaises(schema.ConfigError) as ctx_file:
                schema.read_saved_values(link_state)
            self.assertEqual(ctx_file.exception.code, "UNSAFE_PATH")

            real_sub = real_dir / "nested"
            real_sub.mkdir()
            schema.save_state(state, real_sub / "state.json")
            with self.assertRaises(schema.ConfigError) as ctx_anc:
                schema.read_saved_values(link_dir / "nested" / "state.json")
            self.assertEqual(ctx_anc.exception.code, "UNSAFE_PATH")

    def test_dl04_collab_public_url_ws_override_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = schema.load_state(environ={})
            self.assertEqual(state["values"]["megaui.collab_public_url"], "ws://127.0.0.1:7002")
            schema.apply_value(state, "megaui.collab_public_url", "ws://127.0.0.1:7002", "tui")
            self.assertEqual(state["value_states"]["megaui.collab_public_url"], "explicit")
            schema.save_state(state, path)
            reloaded = schema.load_state(saved_path=path, cli_values={"ports.collab": 17002}, environ={})
            self.assertEqual(reloaded["values"]["megaui.collab_public_url"], "ws://127.0.0.1:7002")
            self.assertEqual(reloaded["provenance"]["megaui.collab_public_url"], "saved")

            schema.apply_value(state, "megaui.collab_public_url", "wss://collab.example.test", "tui")
            schema.save_state(state, path)
            reloaded_wss = schema.load_state(saved_path=path, cli_values={"ports.collab": 17002}, environ={})
            self.assertEqual(reloaded_wss["values"]["megaui.collab_public_url"], "wss://collab.example.test")

            schema.reset_value(reloaded_wss, "megaui.collab_public_url")
            schema.derive_values(reloaded_wss, environ={})
            self.assertEqual(reloaded_wss["values"]["megaui.collab_public_url"], "ws://127.0.0.1:17002")
            self.assertEqual(reloaded_wss["value_states"]["megaui.collab_public_url"], "auto")

    def test_dl04_runtime_resolution_compose_ref_and_empty_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp).resolve()
            os.chmod(tmp_root, 0o700)
            env_base = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "MEGA2_DEPLOY_DIR", "MEGA2_COMPOSE_REF", "MEGA2_COMPOSE_BASE_URL")
            }
            env_base["TMPDIR"] = str(tmp_root)
            env_base["HOME"] = str(tmp_root / "fakehome")
            env_base["MEGA2_COMPOSE_REF"] = "v0.45.12"
            env_base["MEGA2_DEPLOY_DIR"] = ""
            env_base["MEGA2_DEPLOY_LANG"] = ""
            env_base["MEGA2_DEPLOY_PULL_POLICY"] = ""
            env_base["MEGA2_TEST_ACCOUNT"] = ""
            env_base["MEGA2_SSH_ENABLED"] = ""
            env_base["MEGA2_SSH_PORT"] = ""
            env_base["MEGA2_OCI_MAX_LAYER_SIZE"] = ""

            p_def = subprocess.run(["bash", str(SCRIPT), "config", "show"], cwd=str(tmp_root), env=env_base, capture_output=True, text=True)
            self.assertEqual(p_def.returncode, 0, p_def.stderr)
            doc_def = json.loads(p_def.stdout)
            want_home_dir = str(tmp_root / "fakehome" / ".mega2")
            self.assertEqual(doc_def["values"]["deployment.deploy_dir"], want_home_dir)
            self.assertEqual(doc_def["paths"]["secrets_dir"], f"{want_home_dir}/secrets/mega2")
            self.assertEqual(doc_def["values"]["compose.base_url"], "https://raw.githubusercontent.com/gitmono-dev/mega2/v0.45.12")
            self.assertEqual(doc_def["provenance"]["compose.base_url"], "default")
            self.assertEqual(doc_def["values"]["ui.lang"], "zh")

            env_rel = dict(env_base, MEGA2_DEPLOY_DIR="state")
            p_rel = subprocess.run(["bash", str(SCRIPT), "config", "show"], cwd=str(tmp_root), env=env_rel, capture_output=True, text=True)
            self.assertEqual(p_rel.returncode, 0, p_rel.stderr)
            doc_rel = json.loads(p_rel.stdout)
            want_rel_dir = str(tmp_root / "state")
            self.assertEqual(doc_rel["values"]["deployment.deploy_dir"], want_rel_dir)
            self.assertEqual(doc_rel["paths"]["secrets_dir"], f"{want_rel_dir}/secrets/mega2")
            self.assertEqual(list(tmp_root.glob("deploy-local-py.*")), [])

    def test_dl04_defaults_match_compose_and_gateway_metadata(self):
        gw = app.gateway_defaults({})
        linux_storage_txt = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        linux_megaui_txt = (STAGE / "linux-megaui-compose.yml").read_text(encoding="utf-8")

        self.assertEqual(schema.OPTIONS["images.gateway"]["default"], gw["GATEWAY_IMAGE"])
        self.assertIn(f"image: {schema.OPTIONS['images.gateway']['default']}", linux_megaui_txt)
        self.assertEqual(str(schema.OPTIONS["ports.gateway_web"]["default"]), gw["PREFERRED_WEB"])
        self.assertEqual(str(schema.OPTIONS["ports.gateway_git"]["default"]), gw["PREFERRED_GIT"])
        self.assertEqual(str(schema.OPTIONS["ports.gateway_object"]["default"]), gw["PREFERRED_S3"])
        self.assertEqual(str(schema.OPTIONS["ports.gateway_ssh"]["default"]), gw["PREFERRED_SSH"])
        self.assertIn(f"web: {schema.OPTIONS['ports.gateway_web']['default']}", linux_megaui_txt)
        self.assertIn(f"git: {schema.OPTIONS['ports.gateway_git']['default']}", linux_megaui_txt)
        self.assertIn(f"objects: {schema.OPTIONS['ports.gateway_object']['default']}", linux_megaui_txt)
        self.assertIn(f"ssh: {schema.OPTIONS['ports.gateway_ssh']['default']}", linux_megaui_txt)

        self.assertIn(f"image: {schema.OPTIONS['images.postgres']['default']}", linux_megaui_txt)
        self.assertIn(f"image: {schema.OPTIONS['images.redis']['default']}", linux_megaui_txt)
        self.assertIn(f"image: {schema.OPTIONS['images.rustfs']['default']}", linux_megaui_txt)
        storage_images = schema.parse_compose_images(linux_storage_txt)
        for service in ("mega2", *app.UPGRADE_SERVICES):
            self.assertEqual(storage_images[service], schema.OPTIONS["images.mega2"]["default"])
        self.assertIn(schema.OPTIONS["images.megaui"]["default"], linux_megaui_txt)
        self.assertIn(schema.OPTIONS["images.megaui_db_init"]["default"], linux_megaui_txt)
        self.assertIn(schema.OPTIONS["images.megaui_collab"]["default"], linux_megaui_txt)
        self.assertIn(f"127.0.0.1:{schema.OPTIONS['ports.postgres']['default']}:5432", linux_megaui_txt)
        self.assertIn(f"127.0.0.1:{schema.OPTIONS['ports.redis']['default']}:6379", linux_megaui_txt)
        self.assertIn(f"127.0.0.1:{schema.OPTIONS['ports.rustfs_api']['default']}:9000", linux_megaui_txt)
        self.assertIsNone(schema.OPTIONS["images.restart_policy"]["default"])
        self.assertEqual(schema.OPTIONS["deployment.mode"]["default"], "megaui")

    def test_dl04_url_preserves_ws_paths_queries_and_rejects_empty_authority(self):
        for bad_url in ("wss:///", "https:///", "http://:8080", "wss://host:99999"):
            target = "megaui.collab_public_url" if bad_url.startswith("ws") else "compose.base_url"
            with self.assertRaises(schema.ConfigError) as ctx:
                schema.coerce_value(target, bad_url)
            self.assertEqual(ctx.exception.code, "INVALID_VALUE")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            for endpoint in ("wss://example.org/path/", "wss://example.org/ws?next=/"):
                state = schema.load_state(cli_values={"megaui.collab_public_url": endpoint}, environ={})
                self.assertEqual(state["values"]["megaui.collab_public_url"], endpoint)
                schema.save_state(state, path)
                reloaded = schema.load_state(saved_path=path, environ={})
                self.assertEqual(reloaded["values"]["megaui.collab_public_url"], endpoint)
                self.assertEqual(reloaded["provenance"]["megaui.collab_public_url"], "saved")

    def test_dl04_read_saved_values_fifo_nonblocking_zero_fd_leak_and_malformed_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            fifo_path = tmp_root / "pipe.json"
            os.mkfifo(fifo_path)
            with self.assertRaises(schema.ConfigError) as ctx_fifo:
                schema.read_saved_values(fifo_path)
            self.assertEqual(ctx_fifo.exception.code, "UNSAFE_PATH")

            sub_dir = tmp_root / "dir.json"
            sub_dir.mkdir()
            probe_fd = os.dup(0)
            os.close(probe_fd)
            for _ in range(10):
                with self.assertRaises(schema.ConfigError) as ctx_dir:
                    schema.read_saved_values(sub_dir)
                self.assertEqual(ctx_dir.exception.code, "UNSAFE_PATH")
            after_fd = os.dup(0)
            os.close(after_fd)
            self.assertEqual(after_fd, probe_fd)

            bad_int = tmp_root / "big-int.json"
            bad_int.write_text('{"schema_version": 1, "values": {"x": ' + ("9" * 5000) + "}}", encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as ctx_int:
                schema.read_saved_values(bad_int)
            self.assertEqual(ctx_int.exception.code, "INVALID_SAVED_STATE")

            bad_deep = tmp_root / "deep.json"
            bad_deep.write_text(("[" * 200000) + ("]" * 200000), encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as ctx_deep:
                schema.read_saved_values(bad_deep)
            self.assertEqual(ctx_deep.exception.code, "INVALID_SAVED_STATE")

    def test_dl04_derived_compose_base_url_validates_and_normalizes_ref(self):
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.load_state(environ={"MEGA2_COMPOSE_REF": "bad ref"})
        self.assertEqual(ctx.exception.code, "INVALID_VALUE")

        rel_state = schema.load_state(environ={"MEGA2_COMPOSE_REF": "release/"})
        self.assertEqual(rel_state["values"]["compose.base_url"], "https://raw.githubusercontent.com/gitmono-dev/mega2/release")

        override_state = schema.load_state(
            environ={"MEGA2_COMPOSE_REF": "bad ref", "MEGA2_COMPOSE_BASE_URL": "https://mirror.example.test/m2/"}
        )
        self.assertEqual(override_state["values"]["compose.base_url"], "https://mirror.example.test/m2")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            os.chmod(tmp_root, 0o700)
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "MEGA2_COMPOSE_BASE_URL")
            }
            env["TMPDIR"] = str(tmp_root)
            env["MEGA2_COMPOSE_REF"] = "bad ref"
            proc = subprocess.run(["bash", str(SCRIPT), "config", "show"], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], "INVALID_VALUE")
            self.assertEqual(list(tmp_root.glob("deploy-local-py.*")), [])

    def test_dl04_explicit_tilde_path_uses_supplied_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp).resolve()
            os.chmod(tmp_root, 0o700)
            fake_home = tmp_root / "supplied-home"
            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env["TMPDIR"] = str(tmp_root)
            env["HOME"] = str(fake_home)
            env["MEGA2_DEPLOY_DIR"] = "~/state"

            api_state = schema.load_state(environ=env)
            self.assertEqual(api_state["values"]["deployment.deploy_dir"], f"{fake_home}/state")
            self.assertEqual(api_state["values"]["paths.secrets_dir"], f"{fake_home}/state/secrets/mega2")

            proc = subprocess.run(["bash", str(SCRIPT), "config", "show"], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            doc = json.loads(proc.stdout)
            self.assertEqual(doc["values"]["deployment.deploy_dir"], f"{fake_home}/state")
            self.assertEqual(doc["paths"]["secrets_dir"], f"{fake_home}/state/secrets/mega2")
            self.assertEqual(list(tmp_root.glob("deploy-local-py.*")), [])

    def test_dl04_env_empty_explicit_overrides_data_dir_and_saved_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp).resolve()
            os.chmod(tmp_root, 0o700)
            saved_path = tmp_root / "state.json"
            state = schema.load_state(environ={})
            schema.apply_value(state, "paths.postgres_dir", "/saved/pg", "tui")
            schema.apply_value(state, "test.ssh_pubkey", "ssh-ed25519 AAAA", "tui")
            schema.save_state(state, saved_path)

            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env["TMPDIR"] = str(tmp_root)
            env["MEGA2_DATA_DIR"] = "/srv/d"
            env["MEGA2_RUSTFS_DIR"] = ""
            env["MEGA2_POSTGRES_DIR"] = ""
            env["MEGA2_REDIS_DIR"] = ""
            env["MEGA2_MEGA2_DATA_DIR"] = ""
            env["MEGA2_TEST_SSH_PUBKEY"] = ""
            env["MEGA2_TEST_PASSWORD"] = ""
            env["MEGA2_DEPLOY_LANG"] = ""

            loaded = schema.load_state(saved_path=saved_path, environ=env)
            for key in ("paths.rustfs_dir", "paths.postgres_dir", "paths.redis_dir", "paths.mega2_data_dir", "test.ssh_pubkey", "test.password"):
                self.assertEqual(loaded["values"][key], "")
                self.assertEqual(loaded["value_states"][key], "explicit-empty")
                self.assertEqual(loaded["provenance"][key], "env")
            shown = json.loads(
                app.render(
                    ["config", "show"],
                    environ={"MEGA2_DEPLOY_DIR": str(saved_path.parent), "MEGA2_TEST_PASSWORD": ""},
                ).decode("utf-8")
            )
            self.assertEqual(shown["values"]["test.password"], "<redacted>")
            self.assertEqual(shown["value_states"]["test.password"], "explicit-empty")
            self.assertEqual(shown["provenance"]["test.password"], "env")
            self.assertEqual(loaded["values"]["ui.lang"], "zh")
            self.assertEqual(loaded["provenance"]["ui.lang"], "default")

            proc = subprocess.run(["bash", str(SCRIPT), "config", "show"], env=env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            doc = json.loads(proc.stdout)
            for short_k in ("rustfs_dir", "postgres_dir", "redis_dir", "mega2_data_dir"):
                full_k = f"paths.{short_k}"
                self.assertEqual(doc["paths"][short_k], "")
                self.assertEqual(doc["value_states"][full_k], "explicit-empty")
                self.assertEqual(doc["provenance"][full_k], "env")
            self.assertEqual(list(tmp_root.glob("deploy-local-py.*")), [])

    def test_dl04_cleanup_tmp_ignores_int_and_term_during_removal(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            bin_dir = tmp_root / "bin"
            bin_dir.mkdir()
            fake_rm = bin_dir / "rm"
            fake_rm.write_text(
                "#!/bin/sh\n"
                'if [ ! -e "$DL_TEST_MARKER" ]; then\n'
                '  : > "$DL_TEST_MARKER"\n'
                '  kill "-$DL_TEST_SIGNAL" "$TARGET_BASH_PID" 2>/dev/null || true\n'
                "fi\n"
                'exec /bin/rm "$@"\n',
                encoding="utf-8",
            )
            os.chmod(fake_rm, 0o755)

            for sig, rc in (("INT", 130), ("TERM", 143)):
                fired = tmp_root / f"fired-{sig}"
                tmp_d = tmp_root / f"owned-tmp-{sig}"
                rt_d = tmp_root / f"owned-rt-{sig}"
                tmp_d.mkdir()
                rt_d.mkdir()
                (tmp_d / "a").write_text("1", encoding="utf-8")
                (rt_d / "b").write_text("2", encoding="utf-8")

                env = dict(
                    os.environ,
                    PATH=f"{bin_dir}:{os.environ['PATH']}",
                    DL_TEST_MARKER=str(fired),
                    DL_TEST_SIGNAL=sig,
                )
                bash_cmd = (
                    'export TARGET_BASH_PID="$$"; '
                    f'source {json.dumps(str(SCRIPT))}; '
                    "reset_runtime_state; "
                    f'DL_OWNED_TMP_DIR={json.dumps(str(tmp_d))}; '
                    f'DL_OWNED_RUNTIME_DIR={json.dumps(str(rt_d))}; '
                    f"trap 'exit {rc}' {sig}; "
                    "cleanup_tmp"
                )
                proc = subprocess.run(["bash", "-c", bash_cmd], env=env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, f"{sig}: {proc.stderr}")
                self.assertTrue(fired.exists(), sig)
                self.assertFalse(tmp_d.exists(), sig)
                self.assertFalse(rt_d.exists(), sig)

    def test_dl04_dsn_and_url_errors_never_leak_secrets(self):
        secret = "Sup3rS3cr3tPass!"
        bad_dsns = [
            f"postgres://mega2:{secret}@db.example.com:notaport/mega2",
            f"postgres://mega2:{secret}@:bad/mega2",
            f"postgres://mega2:{secret}@db.example.com:70000/mega2",
            f"postgres://mega2:{secret}@[invalid/mega2",
            f"postgres://mega2:{secret}@db.example.com\uff20bad/mega2",
            f"postgres://mega2:{secret}@bad host/mega2",
            f"mysql://mega2:{secret}@db.example.com/mega2",
            f"postgres://mega2:{secret}@/mega2",
        ]
        for bad in bad_dsns:
            with self.assertRaises(schema.ConfigError) as ctx:
                schema.load_state(cli_values={"database.external_mega2_url": bad})
            self.assertEqual(ctx.exception.code, "INVALID_VALUE")
            self.assertIsNone(ctx.exception.__cause__)
            self.assertNotIn(secret, str(ctx.exception))
            self.assertNotIn(secret, ctx.exception.message)
            self.assertNotIn(secret, json.dumps(ctx.exception.as_dict()))

        bad_urls = [
            f"https://user:{secret}@app.example.com:badport/api",
            f"https://user:{secret}@app.example.com:70000/api",
            f"https://user:{secret}@[invalid/api",
            f"https://user:{secret}@app.example.com\uff20bad/api",
            f"https://user:{secret}@bad host/api",
            f"ftp://user:{secret}@app.example.com/api",
        ]
        for bad in bad_urls:
            with self.assertRaises(schema.ConfigError) as ctx:
                schema.load_state(cli_values={"mega2.public_url": bad})
            self.assertEqual(ctx.exception.code, "INVALID_VALUE")
            self.assertIsNone(ctx.exception.__cause__)
            self.assertNotIn(secret, str(ctx.exception))
            self.assertNotIn(secret, ctx.exception.message)
            self.assertNotIn(secret, json.dumps(ctx.exception.as_dict()))

    def test_dl04_tilde_repeated_slashes_and_saved_path_use_supplied_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            home_a = tmp_root / "home_a"
            home_b = tmp_root / "home_b"
            (home_a / "saved").mkdir(parents=True)
            (home_b / "saved").mkdir(parents=True)

            loaded_pg = schema.load_state(
                cli_values={"paths.postgres_dir": "~//pgdata", "paths.redis_dir": "~///sub/redis"},
                environ={"HOME": str(home_a)},
            )
            self.assertEqual(loaded_pg["values"]["paths.postgres_dir"], os.path.abspath(os.path.join(str(home_a), "pgdata")))
            self.assertEqual(loaded_pg["values"]["paths.redis_dir"], os.path.abspath(os.path.join(str(home_a), "sub", "redis")))

            state_a = schema.load_state(cli_values={"test.user": "alice-home-a"}, environ={"HOME": str(home_a)})
            schema.save_state(state_a, "~/saved/state.json", environ={"HOME": str(home_a)})
            self.assertTrue((home_a / "saved" / "state.json").is_file())
            self.assertFalse((home_b / "saved" / "state.json").exists())

            read_a = schema.load_state(saved_path="~/saved/state.json", environ={"HOME": str(home_a)})
            self.assertEqual(read_a["values"]["test.user"], "alice-home-a")
            self.assertEqual(read_a["provenance"]["test.user"], "saved")

            read_b = schema.load_state(saved_path="~/saved/state.json", environ={"HOME": str(home_b)})
            self.assertNotEqual(read_b["values"]["test.user"], "alice-home-a")

            symlink_dir = home_a / "link_dir"
            symlink_dir.symlink_to(home_b / "saved")
            with self.assertRaises(schema.ConfigError) as ctx_sym:
                schema.load_state(saved_path="~/link_dir/state.json", environ={"HOME": str(home_a)})
            self.assertEqual(ctx_sym.exception.code, "UNSAFE_PATH")

    def test_dl04_unpaired_surrogates_rejected_and_non_bmp_round_trips(self):
        with self.assertRaises(schema.ConfigError) as ctx_ov:
            schema.load_state(cli_values={"test.ssh_pubkey": "\ud800"})
        self.assertEqual(ctx_ov.exception.code, "INVALID_VALUE")

        with self.assertRaises(schema.ConfigError) as ctx_path:
            schema.load_state(cli_values={"paths.postgres_dir": "/tmp/bad-\udfff"})
        self.assertEqual(ctx_path.exception.code, "INVALID_VALUE")

        with self.assertRaises(schema.ConfigError) as ctx_json_bytes:
            schema.json_bytes({"values": {"test.ssh_pubkey": "\ud800"}})
        self.assertEqual(ctx_json_bytes.exception.code, "INVALID_VALUE")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            direct_state = schema.load_state()
            direct_state["values"]["megaui.site_name"] = "\ud800"
            direct_state["value_states"]["megaui.site_name"] = "explicit"
            direct_state["provenance"]["megaui.site_name"] = "cli"
            never_dir = tmp_root / "never_created"
            with self.assertRaises(schema.ConfigError) as ctx_save:
                schema.save_state(direct_state, never_dir / "direct-bad.json")
            self.assertEqual(ctx_save.exception.code, "INVALID_VALUE")
            self.assertFalse(never_dir.exists())

            bad_known = tmp_root / "bad-known.json"
            bad_known.write_text('{"schema_version": 1, "values": {"test.ssh_pubkey": "\\ud800"}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as ctx_known:
                schema.read_saved_values(bad_known)
            self.assertEqual(ctx_known.exception.code, "INVALID_SAVED_STATE")
            self.assertIn("surrogate", ctx_known.exception.message)

            bad_unknown = tmp_root / "bad-unknown.json"
            bad_unknown.write_text('{"schema_version": 1, "values": {"unknown_key": "\\udfff"}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as ctx_unknown:
                schema.read_saved_values(bad_unknown)
            self.assertEqual(ctx_unknown.exception.code, "INVALID_SAVED_STATE")
            self.assertIn("surrogate", ctx_unknown.exception.message)

            bad_key = tmp_root / "bad-key.json"
            bad_key.write_text('{"schema_version": 1, "values": {"bad\\ud800key": "ok"}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as ctx_key:
                schema.read_saved_values(bad_key)
            self.assertEqual(ctx_key.exception.code, "INVALID_SAVED_STATE")
            self.assertIn("surrogate", ctx_key.exception.message)

            saved_path = tmp_root / "non-bmp.json"
            sample = "deploy-\U0001f680-\u6d4b\u8bd5"
            state = schema.load_state(cli_values={"megaui.site_name": sample})
            raw_json = schema.json_bytes(state)
            self.assertIn(sample.encode("utf-8"), raw_json)
            schema.save_state(state, saved_path)
            reloaded = schema.load_state(saved_path=saved_path)
            self.assertEqual(reloaded["values"]["megaui.site_name"], sample)

    def test_dl04_expanded_home_paths_and_save_target_reject_control_and_surrogates(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            dirty_nl_home = f"{t}\nX"
            dirty_sur_home = f"{t}\ud800"
            clean_deploy = str(t / "clean_deploy")

            with self.assertRaises(schema.ConfigError) as ctx_auto:
                schema.load_state(cli_values={"paths.postgres_dir": "~/pg"}, environ={"HOME": dirty_nl_home})
            self.assertEqual(ctx_auto.exception.code, "CONTROL_CHARACTER")

            with self.assertRaises(schema.ConfigError) as ctx_explicit:
                schema.load_state(
                    cli_values={"deployment.deploy_dir": clean_deploy, "paths.postgres_dir": "~/pg"},
                    environ={"HOME": dirty_nl_home},
                )
            self.assertEqual(ctx_explicit.exception.code, "CONTROL_CHARACTER")

            env_cli = {"PATH": os.environ["PATH"], "HOME": dirty_nl_home}
            proc = subprocess.run([str(SCRIPT), "config", "show"], env=env_cli, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], "CONTROL_CHARACTER")

            for cli_map in (
                {"paths.postgres_dir": "~/pg"},
                {"deployment.deploy_dir": clean_deploy, "paths.postgres_dir": "~/pg"},
            ):
                with self.assertRaises(schema.ConfigError) as ctx_sur:
                    schema.load_state(cli_values=cli_map, environ={"HOME": dirty_sur_home})
                self.assertEqual(ctx_sur.exception.code, "INVALID_VALUE")

            before_entries = sorted(os.listdir(t))
            valid_state = schema.load_state(cli_values={"paths.postgres_dir": str(t / "okpg")}, environ={"HOME": str(t)})
            for bad_home, expected_code in ((dirty_nl_home, "CONTROL_CHARACTER"), (dirty_sur_home, "INVALID_VALUE")):
                with self.assertRaises(schema.ConfigError) as ctx_save:
                    schema.save_state(valid_state, "~/sub/s.json", environ={"HOME": bad_home})
                self.assertEqual(ctx_save.exception.code, expected_code)
            self.assertEqual(sorted(os.listdir(t)), before_entries)

    def test_dl04_host_inputs_and_derived_urls_validate_and_preserve_overrides(self):
        invalid_domains = [
            "bad host",
            "http://a.com",
            "a.com:9000",
            "localhost",
            "foo.localhost",
            "bar.localdomain",
            "127.0.0.1",
            "::1",
            "bad..host",
        ]
        invalid_ips = ["::1", "::", "bad host", "", "127.0.0.1:9000", "999.0.0.1"]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            for idx, bad_dom in enumerate(invalid_domains):
                with self.assertRaises(schema.ConfigError) as ctx_mem:
                    schema.load_state(
                        cli_values={"access.scope": "external", "access.domain": bad_dom},
                        environ={},
                    )
                self.assertEqual(ctx_mem.exception.code, "INVALID_VALUE", bad_dom)

                saved = tmp_root / f"bad-dom-{idx}.json"
                saved.write_text(
                    json.dumps({"schema_version": 1, "values": {"access.scope": "external", "access.domain": bad_dom}}),
                    encoding="utf-8",
                )
                with self.assertRaises(schema.ConfigError) as ctx_saved:
                    schema.load_state(saved_path=saved, environ={})
                self.assertEqual(ctx_saved.exception.code, "INVALID_VALUE", bad_dom)

            for idx, bad_ip in enumerate(invalid_ips):
                with self.assertRaises(schema.ConfigError) as ctx_ip:
                    schema.load_state(cli_values={"access.bind_ip": bad_ip}, environ={})
                self.assertEqual(ctx_ip.exception.code, "INVALID_VALUE", bad_ip)

                saved = tmp_root / f"bad-ip-{idx}.json"
                saved.write_text(
                    json.dumps({"schema_version": 1, "values": {"access.bind_ip": bad_ip}}),
                    encoding="utf-8",
                )
                with self.assertRaises(schema.ConfigError) as ctx_saved_ip:
                    schema.load_state(saved_path=saved, environ={})
                self.assertEqual(ctx_saved_ip.exception.code, "INVALID_VALUE", bad_ip)

            tampered_dom = schema.load_state(environ={})
            tampered_dom["values"]["access.scope"] = "external"
            tampered_dom["values"]["access.domain"] = "bad host"
            with self.assertRaises(schema.ConfigError) as ctx_tamp_dom:
                schema.derive_values(tampered_dom, environ={})
            self.assertEqual(ctx_tamp_dom.exception.code, "INVALID_VALUE")

            tampered_loc = schema.load_state(environ={})
            tampered_loc["values"]["access.scope"] = "external"
            tampered_loc["values"]["access.domain"] = "localhost"
            with self.assertRaises(schema.ConfigError) as ctx_tamp_loc:
                schema.derive_values(tampered_loc, environ={})
            self.assertEqual(ctx_tamp_loc.exception.code, "INVALID_VALUE")

            tampered_ip = schema.load_state(environ={})
            tampered_ip["values"]["access.bind_ip"] = "::1"
            with self.assertRaises(schema.ConfigError) as ctx_tamp_ip:
                schema.derive_values(tampered_ip, environ={})
            self.assertEqual(ctx_tamp_ip.exception.code, "INVALID_VALUE")

            ext_state_file = tmp_root / "ext-state.json"
            ext_state = schema.load_state(
                cli_values={
                    "access.scope": "external",
                    "access.domain": "git.example.test",
                    "mega2.public_url": "https://custom.example.test/mega2",
                },
                environ={},
            )
            schema.save_state(ext_state, ext_state_file)
            reloaded = schema.load_state(saved_path=ext_state_file, environ={})
            self.assertEqual(reloaded["values"]["mega2.public_url"], "https://custom.example.test/mega2")
            self.assertEqual(reloaded["provenance"]["mega2.public_url"], "saved")
            expected_urls = {
                "mega2.object_storage_url": "http://git.example.test:29000",
                "megaui.app_url": "http://git.example.test:7001",
                "megaui.collab_url": "http://git.example.test:7002",
                "megaui.collab_public_url": "ws://git.example.test:7002",
                "megaui.auth_url": "http://git.example.test:7001",
                "gateway.web_url": "https://git.example.test:8443",
                "gateway.git_url": "https://git.example.test:9443",
                "gateway.object_url": "https://git.example.test:10443",
            }
            for k, expected in expected_urls.items():
                self.assertEqual(reloaded["values"][k], expected)
                self.assertEqual(schema.coerce_value(k, reloaded["values"][k], environ={}), expected)

            ip_state_file = tmp_root / "ip-state.json"
            ip_state = schema.load_state(
                cli_values={"access.scope": "external", "access.domain": "", "access.bind_ip": "192.0.2.24"},
                environ={},
            )
            schema.save_state(ip_state, ip_state_file)
            reloaded_ip = schema.load_state(saved_path=ip_state_file, environ={})
            self.assertEqual(reloaded_ip["values"]["mega2.public_url"], "http://192.0.2.24:9000")
            self.assertEqual(reloaded_ip["values"]["megaui.collab_public_url"], "ws://192.0.2.24:7002")
            self.assertEqual(reloaded_ip["values"]["gateway.web_url"], "https://192.0.2.24:8443")

    def test_dl04_size_bounds_and_json_export_reject_huge_scaled_values(self):
        before_limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else None
        for raw, expected in (
            ("1M", 1048576),
            ("64M", 67108864),
            ("1G", 1073741824),
            ("64G", 68719476736),
            (1048576, 1048576),
            (68719476736, 68719476736),
        ):
            st = schema.load_state(cli_values={"oci.max_upload_chunk_bytes": raw}, environ={})
            self.assertEqual(st["values"]["oci.max_upload_chunk_bytes"], expected)

        for bad_size in ("512K", 1048575, "65G", "1T", ("9" * 4300) + "T", "9" * 5000, 10**5000):
            with self.assertRaises(schema.ConfigError) as ctx:
                schema.load_state(cli_values={"oci.max_upload_chunk_bytes": bad_size}, environ={})
            self.assertEqual(ctx.exception.code, "INVALID_VALUE")

        for bad_doc in ({"big": 10**5000}, {"bad": float("nan")}):
            with self.assertRaises(schema.ConfigError) as ctx_doc:
                schema.json_bytes(bad_doc)
            self.assertEqual(ctx_doc.exception.code, "INVALID_VALUE")

        with tempfile.TemporaryDirectory() as tmp:
            size_env = {
                "PATH": os.environ["PATH"],
                "HOME": tmp,
                "MEGA2_OCI_MAX_LAYER_SIZE": ("9" * 4300) + "T",
            }
            proc = subprocess.run([str(SCRIPT), "config", "show"], env=size_env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            payload = json.loads(proc.stderr)
            self.assertEqual(payload["error"]["code"], "INVALID_VALUE")
            self.assertEqual(payload["error"]["key"], "oci.max_upload_chunk_bytes")

        formatted = app.format_config_error(schema.ConfigError("UNKNOWN_OPTION", "bad", "k\ud800"))
        formatted.encode("utf-8")
        self.assertEqual(json.loads(formatted)["error"]["key"], "k\ud800")

        buf = io.BytesIO()
        err_stream = io.TextIOWrapper(buf, encoding="utf-8", errors="strict")
        rc = app.cli_main(["config", "show"], environ={"HOME": "/tmp/\ud800"}, stderr=err_stream)
        err_stream.flush()
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(buf.getvalue().decode("utf-8"))["error"]["code"], "INVALID_VALUE")

        if before_limit is not None:
            self.assertEqual(sys.get_int_max_str_digits(), before_limit)


if __name__ == "__main__":
    unittest.main()
