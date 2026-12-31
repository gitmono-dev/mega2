import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema


STAGE = Path(__file__).resolve().parents[2]
SCRIPT = STAGE / "deploy-local.sh"


class ConfigOverrideTests(unittest.TestCase):
    def test_dl05_nested_json_loads_through_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "deployment": {"deploy_dir": "/srv/mega2", "project_name": "alpha"},
                "ports": {"mega2_http": 19000},
                "ssh": {"enabled": True},
                "oci": {"max_layer_size": "64M"},
            }), encoding="utf-8")
            values = config_loader.parse_config(path)
            self.assertEqual(values["deployment.deploy_dir"], "/srv/mega2")
            self.assertEqual(values["ports.mega2_http"], 19000)
            self.assertEqual(values["oci.max_upload_chunk_bytes"], 67108864)
            state = config_loader.load_state(config_path=path, environ={})
            self.assertEqual(state["values"]["paths.secrets_dir"], "/srv/mega2/secrets/alpha")
            self.assertEqual(state["provenance"]["ports.mega2_http"], "config")

    def test_dl05_json_values_wrapper_and_edge_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrapped = root / "wrapped.json"
            wrapped.write_text(json.dumps({"values": {"deployment.project_name": "bravo"}}), encoding="utf-8")
            self.assertEqual(config_loader.parse_config(wrapped)["deployment.project_name"], "bravo")

            nan_cfg = root / "nan.json"
            nan_cfg.write_text('{"ports": {"mega2_http": NaN}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_nan:
                config_loader.parse_config(nan_cfg)
            self.assertEqual(caught_nan.exception.code, "INVALID_JSON")

            dup_json = root / "dup.json"
            dup_json.write_text('{"ui": {"lang": "en", "lang": "zh"}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_dup:
                config_loader.parse_config(dup_json)
            self.assertEqual(caught_dup.exception.code, "DUPLICATE_CONFIG_KEY")

            collision = root / "collide.json"
            collision.write_text('{"oci": {"max_upload_chunk_bytes": "16M", "max_layer_size": "32M"}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_col:
                config_loader.parse_config(collision)
            self.assertEqual(caught_col.exception.code, "DUPLICATE_CONFIG_KEY")

            dotted_collision = root / "dotted.json"
            dotted_collision.write_text('{"ui.lang": "en", "ui": {"lang": "zh"}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_dot:
                config_loader.parse_config(dotted_collision)
            self.assertEqual(caught_dot.exception.code, "DUPLICATE_CONFIG_KEY")

            nested_then_dotted = root / "nested-dotted.json"
            nested_then_dotted.write_text('{"ui": {"lang": "zh"}, "ui.lang": "en"}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_ndot:
                config_loader.parse_config(nested_then_dotted)
            self.assertEqual(caught_ndot.exception.code, "DUPLICATE_CONFIG_KEY")

            surrogate_cfg = root / "surrogate.json"
            surrogate_cfg.write_text(r'{"deployment": {"project_name": "\ud800"}}', encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_sur:
                config_loader.parse_config(surrogate_cfg)
            self.assertEqual(caught_sur.exception.code, "INVALID_JSON")

            deep_dict_cfg = root / "deep-dict.json"
            depth = 5000
            deep_dict_cfg.write_text(('{"deployment":' * depth) + "1" + ("}" * depth), encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_dd:
                config_loader.parse_config(deep_dict_cfg)
            self.assertEqual(caught_dd.exception.code, "INVALID_JSON")

            deep_list_cfg = root / "deep-list.json"
            deep_list_cfg.write_text('{"ssh": {"enabled": ' + ("[" * 100) + "true" + ("]" * 100) + "}}", encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_dl:
                config_loader.parse_config(deep_list_cfg)
            self.assertEqual(caught_dl.exception.code, "INVALID_JSON")

            oversize = root / "big.json"
            oversize.write_text(" " * (config_loader.MAX_CONFIG_BYTES + 1), encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_big:
                config_loader.parse_config(oversize)
            self.assertEqual(caught_big.exception.code, "CONFIG_TOO_LARGE")

            bad_utf8 = root / "bad.env"
            bad_utf8.write_bytes(b"MEGA2_PROJECT_NAME=\xff\xfe\n")
            with self.assertRaises(schema.ConfigError) as caught_utf8:
                config_loader.parse_config(bad_utf8)
            self.assertEqual(caught_utf8.exception.code, "CONFIG_READ_FAILED")

            missing = root / "missing.json"
            with self.assertRaises(schema.ConfigError) as caught_miss:
                config_loader.parse_config(missing)
            self.assertEqual(caught_miss.exception.code, "CONFIG_READ_FAILED")

            with self.assertRaises(schema.ConfigError) as caught_empty:
                config_loader.parse_config("")
            self.assertEqual(caught_empty.exception.code, "INVALID_CONFIG")

    def test_dl05_empty_json_objects_fail_closed_by_path_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_ns = root / "empty-ns.json"
            valid_ns.write_text('{"ssh": {}}', encoding="utf-8")
            self.assertEqual(config_loader.parse_config(valid_ns), {})

            cases = (
                ({"not_declared": {}}, "UNKNOWN_OPTION"),
                ({"deployment": {"not_declared": {}}}, "UNKNOWN_OPTION"),
                ({"ports": {"bogus": {}}}, "UNKNOWN_OPTION"),
                ({"not_declared": {"x": {"y": {}}}}, "UNKNOWN_OPTION"),
                ({"ssh": {"enabled": {}}, "ui": {"lang": "en"}}, "INVALID_VALUE"),
                ({"ports": {"web": {}}}, "INVALID_VALUE"),
                ({"test": {"password": {}}}, "INVALID_VALUE"),
                ({"ui": {"lang": {}}}, "INVALID_VALUE"),
                ({"ui": {"lang": "en"}, "ports": {"bogus": {}}}, "UNKNOWN_OPTION"),
            )
            for idx, (doc, exp_code) in enumerate(cases):
                with self.subTest(doc=doc):
                    cfg_p = root / f"obj-{idx}.json"
                    cfg_p.write_text(json.dumps(doc), encoding="utf-8")
                    with self.assertRaises(schema.ConfigError) as caught:
                        config_loader.parse_config(cfg_p)
                    self.assertEqual(caught.exception.code, exp_code)

    def test_dl05_unknown_json_key_is_structured_and_pre_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            saved_p = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            state = schema._blank_state()
            schema.apply_value(state, "deployment.project_name", "preserved", "tui", environ={})
            schema.save_state(state, saved_p, environ={})
            before = saved_p.read_bytes()

            bad_p = root / "bad.json"
            bad_p.write_text('{"deployment": {"not_declared": true}}', encoding="utf-8")
            out_s, err_s = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ["--config", str(bad_p), "--unset", "deployment.project_name"],
                environ={"MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_s,
                stderr=err_s,
            )
            self.assertEqual((rc, out_s.getvalue()), (2, ""))
            err_doc = json.loads(err_s.getvalue())["error"]
            self.assertEqual(err_doc["code"], "UNKNOWN_OPTION")
            self.assertIn("key", err_doc)
            self.assertEqual(saved_p.read_bytes(), before)

    def test_dl05_json_type_mismatch_is_structured_and_pre_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            saved_p = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            state = schema._blank_state()
            schema.apply_value(state, "deployment.project_name", "preserved", "tui", environ={})
            schema.save_state(state, saved_p, environ={})
            before = saved_p.read_bytes()

            path = root / "bad.json"
            path.write_text('{"ssh": {"enabled": "not-boolean"}}', encoding="utf-8")
            out_s, err_s = io.StringIO(), io.StringIO()
            rc = app.cli_main(
                ["--config", str(path), "--unset", "deployment.project_name"],
                environ={"MEGA2_DEPLOY_DIR": str(deploy_dir)},
                stdout=out_s,
                stderr=err_s,
            )
            self.assertEqual((rc, out_s.getvalue()), (2, ""))
            err_doc = json.loads(err_s.getvalue())["error"]
            self.assertEqual((err_doc["code"], err_doc["key"]), ("INVALID_VALUE", "ssh.enabled"))
            self.assertEqual(saved_p.read_bytes(), before)

    def test_dl05_static_dotenv_accepts_literals_without_mutating_escapes_or_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.env"
            path.write_text(
                "# literal values only\n"
                "MEGA2_DEPLOY_LANG=en\t# tab comment\n"
                "export\tMEGA2_TEST_ACCOUNT=false\n"
                "MEGA2_SSH_ENABLED=true\n"
                "MEGA2_OCI_MAX_LAYER_SIZE=64M\n"
                "NO_COLOR=\n"
                'MEGA2_COMPOSE_BASE_URL=https://mirror.example/r#v2 # trailing comment\n'
                "MEGA2_TEST_PASSWORD=longpassword#1\n"
                'MEGA2_DEPLOY_DIR="/srv/mega two" # comment\n',
                encoding="utf-8",
            )
            values = config_loader.parse_config(path)
            self.assertEqual(values["ui.lang"], "en")
            self.assertFalse(values["test.account"])
            self.assertTrue(values["ssh.enabled"])
            self.assertFalse(values["ui.no_color"])
            self.assertEqual(values["oci.max_upload_chunk_bytes"], 67108864)
            self.assertEqual(values["compose.base_url"], "https://mirror.example/r#v2")
            self.assertEqual(values["test.password"], "longpassword#1")
            self.assertEqual(values["deployment.deploy_dir"], "/srv/mega two")

            # Single quotes preserve backslashes/sequences literally; double quotes allow only \" and \\; zero SyntaxWarning
            pw_cases = [
                ("MEGA2_TEST_PASSWORD=#longpassword\n", "#longpassword"),
                ("MEGA2_TEST_PASSWORD=longpassword\u00a0\n", "longpassword\u00a0"),
                ("MEGA2_TEST_PASSWORD=longpassword\u2003\n", "longpassword\u2003"),
                ("MEGA2_TEST_PASSWORD=\u3000longpassword\n", "\u3000longpassword"),
                ("MEGA2_TEST_PASSWORD='pass\\x41word'\n", "pass\\x41word"),
                ("MEGA2_TEST_PASSWORD='pass\\101word'\n", "pass\\101word"),
                ("MEGA2_TEST_PASSWORD='pass\\\\word1'\n", "pass\\\\word1"),
                ("MEGA2_TEST_PASSWORD='pass\\dword1'\n", "pass\\dword1"),
                ('MEGA2_TEST_PASSWORD="pass\\"word\\\\1"\n', 'pass"word\\1'),
            ]
            for idx, (line, expected) in enumerate(pw_cases):
                with self.subTest(line=line):
                    p = Path(tmp) / f"pw-{idx}.env"
                    p.write_text(line, encoding="utf-8")
                    self.assertEqual(config_loader.parse_config(p)["test.password"], expected)
                    proc = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            "-W",
                            "error",
                            "-c",
                            (
                                "import sys; sys.path.insert(0, sys.argv[1]); "
                                "from deploy_local.py import config_loader; "
                                "assert config_loader.parse_config(sys.argv[2])['test.password'] == sys.argv[3]"
                            ),
                            str(STAGE / "scripts"),
                            str(p),
                            expected,
                        ],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual((proc.returncode, proc.stderr), (0, ""), (line, proc.stderr))

    def test_dl05_dotenv_rejects_command_substitution_and_edge_syntax_without_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "executed"
            payloads = [
                f"MEGA2_DEPLOY_DIR=$(touch {marker})\n",
                f"MEGA2_DEPLOY_DIR=`touch {marker}`\n",
                f"MEGA2_DEPLOY_DIR=/tmp; touch {marker}\n",
                f"MEGA2_DEPLOY_DIR=${{HOME}}; touch {marker}\n",
                'MEGA2_DEPLOY_DIR="$HOME"\n',
                'MEGA2_DEPLOY_DIR="one" "two"\n',
                'MEGA2_DEPLOY_DIR="one" extra\n',
                "MEGA2_DEPLOY_DIR='one' extra\n",
                'MEGA2_DEPLOY_DIR="""triple"""\n',
                "MEGA2_DEPLOY_DIR=/tmp/x\x0bMEGA2_SSH_ENABLED=true\n",
                "MEGA2_DEPLOY_LANG=en\x1c\n",
                "MEGA2_DEPLOY_LANG=en\x1d\n",
                "MEGA2_DEPLOY_LANG=en\x1e\n",
                "MEGA2_DEPLOY_LANG=en\x1f\n",
                "\x1cMEGA2_DEPLOY_LANG=en\n",
                "\x1eMEGA2_DEPLOY_LANG=en\r\n",
                "MEGA2_DEPLOY_LANG=en\x1e\r\n",
                "MEGA2_DEPLOY_LANG=en\r\x1f\n",
                "MEGA2_DEPLOY_DIR=unterminated'\n",
                'MEGA2_TEST_PASSWORD="pass\\N{BULLET}word"\n',
                'MEGA2_TEST_PASSWORD="pass\\x41word"\n',
                'MEGA2_TEST_PASSWORD="pass\\dword1"\n',
                "MEGA2_DEPLOY_DIR=/srv/a\\b\n",
                "MEGA2_DEPLOY_LANG=en\x7f\n",
                "MEGA2_DEPLOY_LANG=en\x85\n",
                "MEGA2_DEPLOY_LANG=en\u2028\n",
                "MEGA2_DEPLOY_LANG=en\u2029\n",
                "export\u00a0MEGA2_DEPLOY_LANG=en\n",
            ]
            for index, payload in enumerate(payloads):
                with self.subTest(index=index):
                    path = Path(tmp) / f"bad-{index}.env"
                    path.write_text(payload, encoding="utf-8")
                    with self.assertRaises(schema.ConfigError) as caught:
                        config_loader.parse_config(path)
                    self.assertEqual(caught.exception.code, "UNSAFE_DOTENV")
                    self.assertFalse(marker.exists())

            dup_env = Path(tmp) / "dup.env"
            dup_env.write_text("MEGA2_DEPLOY_LANG=en\nMEGA2_DEPLOY_LANG=zh\n", encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_dup:
                config_loader.parse_config(dup_env)
            self.assertEqual(caught_dup.exception.code, "DUPLICATE_DOTENV_KEY")

            unk_env = Path(tmp) / "unk.env"
            unk_env.write_text("MEGA2_NOT_REAL=1\n", encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught_unk:
                config_loader.parse_config(unk_env)
            self.assertEqual(caught_unk.exception.code, "UNKNOWN_OPTION")

    def test_dl05_set_nonsecret_is_explicit_cli_value(self):
        state = schema.initial_state()
        config_loader.apply_set(state, "ui.lang=en")
        self.assertEqual(state["values"]["ui.lang"], "en")
        self.assertEqual(state["value_states"]["ui.lang"], "explicit")
        self.assertEqual(state["provenance"]["ui.lang"], "cli")
        config_loader.apply_set(state, "megaui.admin_emails=")
        self.assertEqual(state["value_states"]["megaui.admin_emails"], "explicit-empty")
        with self.assertRaises(schema.ConfigError) as bad_fmt:
            config_loader.apply_set(state, "ui.lang")
        self.assertEqual(bad_fmt.exception.code, "INVALID_SET")

    def test_dl05_set_rejects_every_secret_without_mutating_state(self):
        for key, item in schema.OPTIONS.items():
            if not item["secret"]:
                continue
            with self.subTest(key=key):
                state = schema.initial_state()
                before = dict(state["values"])
                with self.assertRaises(schema.ConfigError) as caught:
                    config_loader.apply_set(state, key + "=plaintext-secret-val")
                self.assertEqual(caught.exception.code, "SECRET_PLAINTEXT_FORBIDDEN")
                self.assertIn("--secret-file", caught.exception.message)
                self.assertIn("--secret-fd", caught.exception.message)
                self.assertNotIn("plaintext-secret-val", caught.exception.message)
                self.assertEqual(state["values"], before)

    def test_dl05_unset_reactivates_auto_and_removes_saved_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deploy-state.json"
            state = schema._blank_state()
            schema.apply_value(state, "mega2.public_url", "https://manual.example.test", "tui", environ={})
            schema.apply_value(state, "deployment.project_name", "alpha", "tui", environ={})
            schema.save_state(state, path, environ={})
            loaded = config_loader.load_state(saved_path=path, environ={})
            config_loader.apply_unset(loaded, "mega2.public_url", environ={})
            self.assertEqual(loaded["value_states"]["mega2.public_url"], "auto")
            self.assertEqual(loaded["values"]["mega2.public_url"], "http://127.0.0.1:9000")
            config_loader.unset_saved_value(path, "mega2.public_url", environ={})
            before_bytes = path.read_bytes()
            with self.assertRaises(schema.ConfigError) as caught:
                config_loader.unset_saved_value(path, "not.declared", environ={})
            self.assertEqual(caught.exception.code, "UNKNOWN_OPTION")
            self.assertEqual(path.read_bytes(), before_bytes)
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertNotIn("mega2.public_url", document["values"])
            self.assertEqual(document["values"]["deployment.project_name"], "alpha")

    def test_dl05_six_layer_precedence_and_cli_ordering_including_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved = Path(tmp) / "state.json"
            state = schema._blank_state()
            schema.apply_value(state, "deployment.project_name", "saved", "tui", environ={})
            schema.save_state(state, saved, environ={})
            loaded = config_loader.load_state(
                saved_path=saved,
                environ={"MEGA2_PROJECT_NAME": "ignored", "MEGA2_DEPLOY_LANG": "en"},
                config_values={"deployment.project_name": "config", "ui.lang": "zh"},
                cli_values={"deployment.project_name": "flag"},
                set_values=["deployment.project_name=set"],
                tui_values={"deployment.project_name": "tui"},
            )
            self.assertEqual(loaded["values"]["deployment.project_name"], "tui")
            self.assertEqual(loaded["provenance"]["deployment.project_name"], "tui")

            # Bad HOME does not break --print-config or intermediate --unset + --set deploy_dir/compose.base_url
            out_h, err_h = io.StringIO(), io.StringIO()
            rc_h = app.cli_main(
                ["--print-config"],
                environ={"HOME": "/tmp/bad\nhome", "MEGA2_DEPLOY_DIR": str(Path(tmp) / "unused-deploy")},
                stdout=out_h,
                stderr=err_h,
            )
            self.assertEqual((rc_h, err_h.getvalue()), (0, ""))
            self.assertEqual(json.loads(out_h.getvalue())["values"]["deployment.deploy_dir"], str(Path(tmp) / "unused-deploy"))

            unset_first_dir = Path(tmp) / "unset-first-dir"
            unset_first_dir.mkdir(mode=0o700)
            uf_saved = unset_first_dir / config_loader.DEFAULT_STATE_FILENAME
            uf_st = schema._blank_state()
            schema.apply_value(uf_st, "ui.lang", "en", "tui", environ={})
            schema.apply_value(uf_st, "deployment.project_name", "kept", "tui", environ={})
            schema.save_state(uf_st, uf_saved, environ={})
            for uf_argv in (
                ["--unset", "ui.lang", "--set", f"deployment.deploy_dir={unset_first_dir}", "--print-config"],
                ["--set", f"deployment.deploy_dir={unset_first_dir}", "--unset", "ui.lang", "--print-config"],
            ):
                u_out, u_err = io.StringIO(), io.StringIO()
                u_rc = app.cli_main(uf_argv, environ={"HOME": "/tmp/bad\nhome"}, stdout=u_out, stderr=u_err)
                self.assertEqual((u_rc, u_err.getvalue()), (0, ""), uf_argv)
                u_doc = json.loads(u_out.getvalue())
                self.assertEqual(u_doc["values"]["ui.lang"], "zh", uf_argv)
                self.assertEqual(u_doc["values"]["deployment.project_name"], "kept", uf_argv)

            for cref_argv in (
                ["--unset", "ui.lang", "--set", "compose.base_url=https://mirror.example/r", "--print-config"],
                ["--set", "compose.base_url=https://mirror.example/r", "--unset", "ui.lang", "--print-config"],
            ):
                c_out, c_err = io.StringIO(), io.StringIO()
                c_rc = app.cli_main(cref_argv, environ={"MEGA2_COMPOSE_REF": "bad ref", "MEGA2_DEPLOY_DIR": str(unset_first_dir)}, stdout=c_out, stderr=c_err)
                self.assertEqual((c_rc, c_err.getvalue()), (0, ""), cref_argv)
                self.assertEqual(json.loads(c_out.getvalue())["values"]["compose.base_url"], "https://mirror.example/r")

            # Fault injection before vs after atomic rename using state_saver= (no mock)
            fault_dir = Path(tmp) / "fault-dir"
            fault_dir.mkdir(mode=0o700)
            fault_p = fault_dir / config_loader.DEFAULT_STATE_FILENAME
            f_st = schema._blank_state()
            schema.apply_value(f_st, "ui.lang", "en", "tui", environ={})
            schema.apply_value(f_st, "deployment.project_name", "preserved", "tui", environ={})
            schema.save_state(f_st, fault_p, environ={})
            pre_bytes = fault_p.read_bytes()

            def _pre_rename_fail(st, p, environ=None):
                raise OSError("disk full before replace")

            def _post_rename_fsync_fail(st, p, environ=None):
                schema.save_state(st, p, environ=environ)
                raise OSError("dir fsync failed after replace")

            pr_out, pr_err = io.StringIO(), io.StringIO()
            pr_rc = app.cli_main(["--unset", "ui.lang"], environ={"MEGA2_DEPLOY_DIR": str(fault_dir)}, stdout=pr_out, stderr=pr_err, state_saver=_pre_rename_fail)
            self.assertEqual((pr_rc, pr_out.getvalue()), (2, ""))
            self.assertEqual(json.loads(pr_err.getvalue())["error"]["code"], "OPERATION_FAILED")
            self.assertEqual(fault_p.read_bytes(), pre_bytes)

            po_out, po_err = io.StringIO(), io.StringIO()
            po_rc = app.cli_main(["--unset", "ui.lang"], environ={"MEGA2_DEPLOY_DIR": str(fault_dir)}, stdout=po_out, stderr=po_err, state_saver=_post_rename_fsync_fail)
            self.assertEqual((po_rc, po_out.getvalue()), (2, ""))
            self.assertEqual(json.loads(po_err.getvalue())["error"]["code"], "OPERATION_FAILED")
            post_saved = schema.read_saved_values(fault_p, environ={})
            self.assertNotIn("ui.lang", post_saved)
            self.assertEqual(post_saved["deployment.project_name"], "preserved")
            after_fsync_bytes = fault_p.read_bytes()

            # Inaccessible state file / EACCES / ELOOP must fail closed via checked lstat (never silently treated as missing)
            def _raise_eacces(_p):
                raise PermissionError(errno.EACCES, "Permission denied")

            def _raise_eloop(_p):
                raise OSError(errno.ELOOP, "Too many levels of symbolic links")

            fix_cfg = Path(tmp) / "fix-check.json"
            fix_cfg.write_text('{"ssh": {"enabled": false}}', encoding="utf-8")
            for stat_args in (
                ["--print-config"],
                ["--config", str(fix_cfg)],
                ["--unset", "deployment.project_name"],
            ):
                s_out, s_err = io.StringIO(), io.StringIO()
                s_rc = app.cli_main(stat_args, environ={"MEGA2_DEPLOY_DIR": str(fault_dir)}, stdout=s_out, stderr=s_err, state_stat=_raise_eacces)
                self.assertEqual((s_rc, s_out.getvalue()), (2, ""), stat_args)
                self.assertEqual(json.loads(s_err.getvalue())["error"]["code"], "CONFIG_READ_FAILED", stat_args)
            self.assertEqual(fault_p.read_bytes(), after_fsync_bytes)

            el_out, el_err = io.StringIO(), io.StringIO()
            el_rc = app.cli_main(["--print-config"], environ={"MEGA2_DEPLOY_DIR": str(fault_dir)}, stdout=el_out, stderr=el_err, state_stat=_raise_eloop)
            self.assertEqual((el_rc, el_out.getvalue()), (2, ""))
            self.assertEqual(json.loads(el_err.getvalue())["error"]["code"], "UNSAFE_PATH")

            self.assertFalse(config_loader.saved_state_exists(fix_cfg / config_loader.DEFAULT_STATE_FILENAME))
            dangling = Path(tmp) / "dangling-state.json"
            dangling.symlink_to(Path(tmp) / "nonexistent-target.json")
            self.assertTrue(config_loader.saved_state_exists(dangling))

            with self.assertRaises(schema.ConfigError) as direct_err:
                config_loader.unset_saved_values(fault_p, ["deployment.project_name"], stat_fn=_raise_eacces)
            self.assertEqual(direct_err.exception.code, "CONFIG_READ_FAILED")
            self.assertEqual(fault_p.read_bytes(), after_fsync_bytes)

            # Library unset_values= single final derivation under bad HOME
            st_uv = config_loader.load_state(
                environ={"HOME": "/tmp/bad\nhome"},
                unset_values=["ui.lang"],
                cli_ops=[("set", f"deployment.deploy_dir={fault_dir}")],
            )
            self.assertEqual(st_uv["values"]["ui.lang"], "zh")
            self.assertEqual(st_uv["values"]["deployment.deploy_dir"], str(fault_dir))

            for argv_order, exp_val, exp_state in (
                (["--set", "deployment.accept_image_drift=false", "--accept-image-drift", "--print-config"], True, "explicit"),
                (["--accept-image-drift", "--set", "deployment.accept_image_drift=false", "--print-config"], False, "explicit"),
                (["--unset", "deployment.accept_image_drift", "--accept-image-drift", "--print-config"], True, "explicit"),
                (["--accept-image-drift", "--unset", "deployment.accept_image_drift", "--print-config"], False, "auto"),
                (["--unset", "deployment.project_name", "--set", "deployment.project_name=bravo", "--print-config"], "bravo", "explicit"),
                (["--set", "deployment.project_name=bravo", "--unset", "deployment.project_name", "--print-config"], "mega2", "auto"),
            ):
                key_name = "deployment.accept_image_drift" if "accept" in " ".join(argv_order) else "deployment.project_name"
                out_o, err_o = io.StringIO(), io.StringIO()
                rc_o = app.cli_main(argv_order, environ={"MEGA2_DEPLOY_DIR": str(Path(tmp) / "unused2")}, stdout=out_o, stderr=err_o)
                self.assertEqual((rc_o, err_o.getvalue()), (0, ""), argv_order)
                doc_o = json.loads(out_o.getvalue())
                self.assertEqual(doc_o["values"][key_name], exp_val, argv_order)
                self.assertEqual(doc_o["value_states"][key_name], exp_state, argv_order)

    def test_dl05_app_combines_config_set_and_cli_validation_edges(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "config.json"
            path.write_text('{"deployment": {"project_name": "alpha"}}', encoding="utf-8")
            stdout = io.StringIO()
            stderr = io.StringIO()
            rc = app.cli_main(
                ["--config", str(path), "--set", "ui.lang=en", "--print-config"],
                environ={"MEGA2_DEPLOY_DIR": str(root / "deploy")},
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(rc, 0, stderr.getvalue())
            document = json.loads(stdout.getvalue())
            self.assertEqual(document["values"]["deployment.project_name"], "alpha")
            self.assertEqual(document["values"]["ui.lang"], "en")
            self.assertEqual(document["provenance"]["ui.lang"], "cli")

            # Validate-only invocation without --print-config returns 0 without printing JSON; invalid config fails 2
            v_out, v_err = io.StringIO(), io.StringIO()
            self.assertEqual(
                app.cli_main(["--config", str(path), "--set=ui.lang=en"], environ={"MEGA2_DEPLOY_DIR": str(root / "deploy")}, stdout=v_out, stderr=v_err),
                0,
            )
            self.assertEqual((v_out.getvalue(), v_err.getvalue()), ("", ""))

            bad_val = root / "bad-val.json"
            bad_val.write_text('{"ghost": {}}', encoding="utf-8")
            vb_out, vb_err = io.StringIO(), io.StringIO()
            self.assertEqual(
                app.cli_main(["--config", str(bad_val)], environ={"MEGA2_DEPLOY_DIR": str(root / "deploy")}, stdout=vb_out, stderr=vb_err),
                2,
            )
            self.assertEqual(json.loads(vb_err.getvalue())["error"]["code"], "UNKNOWN_OPTION")

            vs_out, vs_err = io.StringIO(), io.StringIO()
            self.assertEqual(
                app.cli_main(["--set", "test.password=leaked-val"], environ={"MEGA2_DEPLOY_DIR": str(root / "deploy")}, stdout=vs_out, stderr=vs_err),
                2,
            )
            self.assertEqual(json.loads(vs_err.getvalue())["error"]["code"], "SECRET_PLAINTEXT_FORBIDDEN")
            self.assertNotIn("leaked-val", vs_out.getvalue() + vs_err.getvalue())

            for args_bad, exp_code in (
                (["--config", str(path), "--dump-defaults"], "CONFLICTING_ARGUMENT"),
                (["--set", "ui.lang=en", "config", "defaults"], "CONFLICTING_ARGUMENT"),
                (["--print-config", "--dump-defaults"], "CONFLICTING_ARGUMENT"),
                (["--print-config", "config", "show"], "CONFLICTING_ARGUMENT"),
                (["config", "show", "--print-config"], "CONFLICTING_ARGUMENT"),
                (["--config", str(path), "--config", str(path), "--print-config"], "CONFLICTING_ARGUMENT"),
                ([f"--config={path}", f"--config={path}", "--print-config"], "CONFLICTING_ARGUMENT"),
                (["--print-config", "extra"], "UNKNOWN_ARGUMENT"),
                (["--config"], "UNKNOWN_ARGUMENT"),
                (["--config="], "UNKNOWN_ARGUMENT"),
                (["--config", "--print-config"], "UNKNOWN_ARGUMENT"),
                (["--set"], "UNKNOWN_ARGUMENT"),
                (["--set="], "UNKNOWN_ARGUMENT"),
                (["--set", "--bogus"], "UNKNOWN_ARGUMENT"),
                (["--unset"], "UNKNOWN_ARGUMENT"),
                (["--unset="], "UNKNOWN_ARGUMENT"),
                (["--unset", "--bogus"], "UNKNOWN_ARGUMENT"),
            ):
                b_out, b_err = io.StringIO(), io.StringIO()
                b_rc = app.cli_main(args_bad, environ={"MEGA2_DEPLOY_DIR": str(root / "deploy")}, stdout=b_out, stderr=b_err)
                self.assertEqual((b_rc, b_out.getvalue()), (2, ""), args_bad)
                self.assertEqual(json.loads(b_err.getvalue())["error"]["code"], exp_code, args_bad)

    def test_dl05_default_wizard_flow_is_unchanged(self):
        calls = []
        rc = app.cli_main([], environ={}, stdout=io.StringIO(), stderr=io.StringIO(), wizard=lambda args: calls.append(args) or 0)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [[]])
        rc = app.cli_main(["storage-only"], environ={}, stdout=io.StringIO(), stderr=io.StringIO(), wizard=lambda args: calls.append(args) or 0)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [[], ["storage-only"]])

    def test_dl05_one_hundred_set_values_meet_parse_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "budget.json"
            cfg.write_text('{"deployment": {"project_name": "alpha"}}', encoding="utf-8")
            started = time.monotonic()
            state = config_loader.load_state(
                environ={},
                config_path=cfg,
                set_values=["ui.lang=en"] * 100,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(state["values"]["deployment.project_name"], "alpha")
            self.assertLess(elapsed, 0.1)


class ConfigLoaderBundledTests(unittest.TestCase):
    """End-to-end checks of the bundled `--config`, `--set` and `--unset` surface."""

    def bundle_env(self, tmp, *, deploy_dir="/tmp/m2-test", extra_env=None):
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
        }
        base_env.update({
            "TMPDIR": str(tmp),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
            "MEGA2_DEPLOY_DIR": str(deploy_dir),
        })
        if extra_env:
            base_env.update(extra_env)
        return base_env

    def run_bundle(self, args, *, cwd, timeout=60, detach_tty=False, deploy_dir="/tmp/m2-test", extra_env=None):
        stdin = "" if detach_tty else None
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            proc = subprocess.run(
                ["bash", str(SCRIPT), *args],
                cwd=str(cwd),
                env=self.bundle_env(root, deploy_dir=deploy_dir, extra_env=extra_env),
                input=stdin,
                capture_output=True,
                text=True,
                timeout=timeout,
                start_new_session=detach_tty,
            )
            residue = sorted(p.name for p in root.iterdir() if p.name.startswith("deploy-local"))
            return proc, residue

    def test_dl05_bundled_config_set_unset_and_persisted_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            saved_file = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            state = schema._blank_state()
            schema.apply_value(state, "mega2.public_url", "https://persisted.example.test", "tui", environ={})
            schema.apply_value(state, "deployment.project_name", "alpha", "tui", environ={})
            schema.save_state(state, saved_file, environ={})
            seeded_bytes = saved_file.read_bytes()

            config = root / "config.json"
            config.write_text('{"ports": {"mega2_ssh": 2223}}', encoding="utf-8")
            proc, residue = self.run_bundle(
                ["--config", str(config), "--set", "ui.lang=en", "--print-config"],
                cwd=root,
                deploy_dir=deploy_dir,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            document = json.loads(proc.stdout)
            self.assertEqual(document["values"]["deployment.project_name"], "alpha")
            self.assertEqual(document["provenance"]["deployment.project_name"], "saved")
            self.assertEqual(document["values"]["ports.mega2_ssh"], 2223)
            self.assertEqual(document["provenance"]["ports.mega2_ssh"], "config")
            self.assertEqual(document["values"]["ui.lang"], "en")
            self.assertEqual(document["provenance"]["ui.lang"], "cli")
            self.assertEqual(saved_file.read_bytes(), seeded_bytes)
            self.assertEqual(residue, [])

            # Read-only --print-config with --unset does NOT mutate deploy-state.json
            unset_ro, residue_ro = self.run_bundle(
                ["--unset", "mega2.public_url", "--print-config"],
                cwd=root,
                deploy_dir=deploy_dir,
            )
            self.assertEqual(unset_ro.returncode, 0, unset_ro.stderr)
            doc_ro = json.loads(unset_ro.stdout)
            self.assertEqual(doc_ro["value_states"]["mega2.public_url"], "auto")
            self.assertEqual(saved_file.read_bytes(), seeded_bytes)
            self.assertEqual(residue_ro, [])

            # Invalid companion flag leaves deploy-state.json untouched
            bad_pair, _ = self.run_bundle(
                ["--unset", "mega2.public_url", "--set", "ui.lang=invalid"],
                cwd=root,
                deploy_dir=deploy_dir,
            )
            self.assertEqual(bad_pair.returncode, 2)
            self.assertEqual(saved_file.read_bytes(), seeded_bytes)

            # Standalone --unset commits atomically and a fresh process sees auto derivation + intact siblings
            unset_commit, residue_uc = self.run_bundle(
                ["--unset", "mega2.public_url"],
                cwd=root,
                deploy_dir=deploy_dir,
            )
            self.assertEqual((unset_commit.returncode, unset_commit.stdout, unset_commit.stderr), (0, "", ""))
            self.assertEqual(residue_uc, [])
            fresh_show, _ = self.run_bundle(["--print-config"], cwd=root, deploy_dir=deploy_dir)
            self.assertEqual(fresh_show.returncode, 0, fresh_show.stderr)
            fresh_doc = json.loads(fresh_show.stdout)
            self.assertEqual(fresh_doc["values"]["deployment.project_name"], "alpha")
            self.assertEqual(fresh_doc["value_states"]["mega2.public_url"], "auto")
            self.assertEqual(fresh_doc["values"]["mega2.public_url"], "http://127.0.0.1:9000")
            self.assertNotIn("mega2.public_url", json.loads(saved_file.read_text(encoding="utf-8"))["values"])

            # Bad HOME does not break --print-config when MEGA2_DEPLOY_DIR overrides HOME
            bad_home_proc, _ = self.run_bundle(
                ["--print-config"],
                cwd=root,
                deploy_dir=deploy_dir,
                extra_env={"HOME": "/tmp/bad\nhome"},
            )
            self.assertEqual((bad_home_proc.returncode, bad_home_proc.stderr), (0, ""))

            # Mixed --accept-image-drift & --set/--unset CLI order in bundle
            drift_on, _ = self.run_bundle(
                ["--set", "deployment.accept_image_drift=false", "--accept-image-drift", "--print-config"],
                cwd=root,
                deploy_dir=deploy_dir,
            )
            self.assertEqual(json.loads(drift_on.stdout)["values"]["deployment.accept_image_drift"], True)
            drift_off, _ = self.run_bundle(
                ["--accept-image-drift", "--set", "deployment.accept_image_drift=false", "--print-config"],
                cwd=root,
                deploy_dir=deploy_dir,
            )
            self.assertEqual(json.loads(drift_off.stdout)["values"]["deployment.accept_image_drift"], False)

            dotenv = root / "config.env"
            dotenv.write_text("MEGA2_SSH_PORT=22222\nMEGA2_DEPLOY_LANG=zh\n", encoding="utf-8")
            proc_env, residue_env = self.run_bundle(
                ["--config", str(dotenv), "--print-config"],
                cwd=root,
                deploy_dir=deploy_dir,
            )
            self.assertEqual(proc_env.returncode, 0, proc_env.stderr)
            doc_env = json.loads(proc_env.stdout)
            self.assertEqual(doc_env["values"]["ssh.port"], 22222)
            self.assertEqual(doc_env["provenance"]["ssh.port"], "config")
            self.assertEqual(doc_env["values"]["ui.lang"], "en")
            self.assertEqual(doc_env["provenance"]["ui.lang"], "env")
            self.assertEqual(residue_env, [])

            val_only, residue_val = self.run_bundle(["--config", str(config)], cwd=root, deploy_dir=deploy_dir)
            self.assertEqual((val_only.returncode, val_only.stdout, val_only.stderr), (0, "", ""))
            self.assertEqual(residue_val, [])

            # Corrupt deploy-state.json still fails validate-only --config with INVALID_SAVED_STATE
            corrupt_dir = root / "corrupt-deploy"
            corrupt_dir.mkdir(mode=0o700)
            (corrupt_dir / config_loader.DEFAULT_STATE_FILENAME).write_text("{corrupt", encoding="utf-8")
            cor_proc, _ = self.run_bundle(["--config", str(config)], cwd=root, deploy_dir=corrupt_dir)
            self.assertEqual(cor_proc.returncode, 2)
            self.assertEqual(json.loads(cor_proc.stderr)["error"]["code"], "INVALID_SAVED_STATE")

            # Multi-root saved state precedence + symlinked HOME/deploy_dir + same-key unset+set + unset deploy_dir
            real_home = root / "real-home"
            real_home.mkdir(mode=0o700)
            sym_home = root / "sym-home"
            sym_home.symlink_to(real_home)
            sym_deploy = root / "sym-deploy"
            sym_deploy_target = root / "real-deploy-empty"
            sym_deploy_target.mkdir(mode=0o700)
            sym_deploy.symlink_to(sym_deploy_target)
            for sym_args in (
                ["--print-config"],
                ["--config", str(config)],
                ["--unset", "ui.lang"],
            ):
                sym_proc, _ = self.run_bundle(
                    sym_args,
                    cwd=root,
                    deploy_dir=sym_deploy,
                    extra_env={"HOME": str(sym_home)},
                )
                self.assertEqual((sym_proc.returncode, sym_proc.stderr), (0, ""), sym_args)

            # Existing symlinked deploy-state.json inside real dir still fails UNSAFE_PATH
            real_state_dir = root / "real-state-with-sym"
            real_state_dir.mkdir(mode=0o700)
            actual_st = root / "actual-state.json"
            actual_st.write_text('{"schema_version": 1, "values": {}}', encoding="utf-8")
            (real_state_dir / config_loader.DEFAULT_STATE_FILENAME).symlink_to(actual_st)
            sym_st_proc, _ = self.run_bundle(["--print-config"], cwd=root, deploy_dir=real_state_dir)
            self.assertEqual(sym_st_proc.returncode, 2)
            self.assertEqual(json.loads(sym_st_proc.stderr)["error"]["code"], "UNSAFE_PATH")

            # Distinct default (~/.mega2), config-dir, env-dir, cli-set-dir isolation & --unset deployment.deploy_dir
            def_dir = real_home / ".mega2"
            cfg_dir = root / "cfg-deploy"
            env_dir = root / "env-deploy"
            cli_dir = root / "cli-deploy"
            for d, tag in ((def_dir, "defproj"), (cfg_dir, "cfgproj"), (env_dir, "envproj"), (cli_dir, "cliproj")):
                d.mkdir(mode=0o700)
                st_d = schema._blank_state()
                schema.apply_value(st_d, "ui.lang", "en", "tui", environ={})
                schema.apply_value(st_d, "deployment.project_name", tag, "tui", environ={})
                schema.save_state(st_d, d / config_loader.DEFAULT_STATE_FILENAME, environ={})

            cfg_root_file = root / "cfg-root.json"
            cfg_root_file.write_text(json.dumps({"deployment": {"deploy_dir": str(cfg_dir)}}), encoding="utf-8")
            base_no_dir = {k: v for k, v in os.environ.items() if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR", "MEGA2_DEPLOY_DIR")}
            with tempfile.TemporaryDirectory() as tmp_m:
                os.chmod(tmp_m, 0o700)
                common_m = {**base_no_dir, "TMPDIR": tmp_m, "HOME": str(real_home), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"}
                # 1) config-selected root only
                p_cfg = subprocess.run(["bash", str(SCRIPT), "--config", str(cfg_root_file), "--unset", "ui.lang"], env=common_m, capture_output=True, text=True, check=True)
                self.assertNotIn("ui.lang", schema.read_saved_values(cfg_dir / config_loader.DEFAULT_STATE_FILENAME))
                self.assertEqual(schema.read_saved_values(def_dir / config_loader.DEFAULT_STATE_FILENAME)["ui.lang"], "en")
                self.assertEqual(schema.read_saved_values(env_dir / config_loader.DEFAULT_STATE_FILENAME)["ui.lang"], "en")
                self.assertEqual(schema.read_saved_values(cli_dir / config_loader.DEFAULT_STATE_FILENAME)["ui.lang"], "en")
                # 2) cli --set deployment.deploy_dir wins over env & config; intermediate --unset ui.lang before --set works with bad HOME
                p_cli = subprocess.run(
                    ["bash", str(SCRIPT), "--unset", "ui.lang", "--set", f"deployment.deploy_dir={cli_dir}"],
                    env={**common_m, "HOME": "/tmp/bad\nhome"},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertNotIn("ui.lang", schema.read_saved_values(cli_dir / config_loader.DEFAULT_STATE_FILENAME))
                self.assertEqual(schema.read_saved_values(env_dir / config_loader.DEFAULT_STATE_FILENAME)["ui.lang"], "en")
                # 3) --unset deployment.deploy_dir --unset ui.lang under MEGA2_DEPLOY_DIR edits env_dir, not ~/.mega2
                st_dd = schema._blank_state()
                schema.apply_value(st_dd, "deployment.deploy_dir", str(env_dir), "tui", environ={})
                schema.apply_value(st_dd, "ui.lang", "en", "tui", environ={})
                schema.save_state(st_dd, env_dir / config_loader.DEFAULT_STATE_FILENAME, environ={})
                def_before = (def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                subprocess.run(
                    ["bash", str(SCRIPT), "--unset", "deployment.deploy_dir", "--unset", "ui.lang"],
                    env={**common_m, "MEGA2_DEPLOY_DIR": str(env_dir)},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual((def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), def_before)
                self.assertEqual(schema.read_saved_values(env_dir / config_loader.DEFAULT_STATE_FILENAME), {})
                # 4) --unset K --set K=v preserves saved K on disk
                same_k_before = (def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                subprocess.run(
                    ["bash", str(SCRIPT), "--unset", "ui.lang", "--set", "ui.lang=en"],
                    env=common_m,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual((def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), same_k_before)

                # 5) Multi-root precedence: MEGA2_DEPLOY_DIR beats --config; --set deployment.deploy_dir beats both
                for extra_d in (def_dir, cfg_dir, env_dir, cli_dir):
                    extra_st = schema._blank_state()
                    schema.apply_value(extra_st, "ui.lang", "en", "tui", environ={})
                    schema.apply_value(extra_st, "deployment.project_name", extra_d.name.lstrip(".") or "defproj", "tui", environ={})
                    schema.save_state(extra_st, extra_d / config_loader.DEFAULT_STATE_FILENAME, environ={})
                snap_def = (def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                snap_cfg = (cfg_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                snap_cli = (cli_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                subprocess.run(
                    ["bash", str(SCRIPT), "--config", str(cfg_root_file), "--unset", "ui.lang"],
                    env={**common_m, "MEGA2_DEPLOY_DIR": str(env_dir)},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertNotIn("ui.lang", schema.read_saved_values(env_dir / config_loader.DEFAULT_STATE_FILENAME))
                self.assertEqual((def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), snap_def)
                self.assertEqual((cfg_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), snap_cfg)
                self.assertEqual((cli_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), snap_cli)

                snap_env2 = (env_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                subprocess.run(
                    ["bash", str(SCRIPT), "--config", str(cfg_root_file), "--set", f"deployment.deploy_dir={cli_dir}", "--unset", "ui.lang"],
                    env={**common_m, "MEGA2_DEPLOY_DIR": str(env_dir)},
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertNotIn("ui.lang", schema.read_saved_values(cli_dir / config_loader.DEFAULT_STATE_FILENAME))
                self.assertEqual((def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), snap_def)
                self.assertEqual((cfg_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), snap_cfg)
                self.assertEqual((env_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), snap_env2)

                # 6) Malformed dotenv separator (0x1e) + committing --unset preserves saved state
                bad_rs_env = root / "bad-rs.env"
                bad_rs_env.write_bytes(b"MEGA2_DEPLOY_LANG=en\x1e\n")
                before_def = (def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                rs_proc = subprocess.run(
                    ["bash", str(SCRIPT), "--config", str(bad_rs_env), "--unset", "deployment.project_name"],
                    env=common_m,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(rs_proc.returncode, 2)
                self.assertEqual(json.loads(rs_proc.stderr)["error"]["code"], "UNSAFE_DOTENV")
                self.assertEqual((def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), before_def)

                # 7) Non-root real filesystem chmod 000 directory check
                if os.geteuid() != 0:
                    perm_dir = root / "perm-000"
                    perm_dir.mkdir(mode=0o700)
                    perm_st = schema._blank_state()
                    schema.apply_value(perm_st, "ui.lang", "en", "tui", environ={})
                    schema.save_state(perm_st, perm_dir / config_loader.DEFAULT_STATE_FILENAME, environ={})
                    perm_before = (perm_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                    os.chmod(perm_dir, 0o000)
                    try:
                        for perm_args in (
                            ["--print-config"],
                            ["--config", str(STAGE / "scripts" / "tests" / "fixtures" / "minimal-storage.json")],
                            ["--unset", "ui.lang"],
                        ):
                            pp = subprocess.run(
                                ["bash", str(SCRIPT), *perm_args],
                                env={**common_m, "MEGA2_DEPLOY_DIR": str(perm_dir)},
                                capture_output=True,
                                text=True,
                            )
                            self.assertEqual((pp.returncode, pp.stdout), (2, ""), perm_args)
                            self.assertEqual(json.loads(pp.stderr)["error"]["code"], "CONFIG_READ_FAILED", perm_args)
                    finally:
                        os.chmod(perm_dir, 0o700)
                    self.assertEqual((perm_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), perm_before)

                    perm_0300 = root / "perm-0300"
                    perm_0300.mkdir(mode=0o700)
                    st_0300 = schema._blank_state()
                    schema.apply_value(st_0300, "ui.lang", "en", "tui", environ={})
                    schema.apply_value(st_0300, "deployment.project_name", "keep0300", "tui", environ={})
                    schema.save_state(st_0300, perm_0300 / config_loader.DEFAULT_STATE_FILENAME, environ={})
                    os.chmod(perm_0300, 0o300)
                    try:
                        p0300_show = subprocess.run(
                            ["bash", str(SCRIPT), "--print-config"],
                            env={**common_m, "MEGA2_DEPLOY_DIR": str(perm_0300)},
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual(p0300_show.returncode, 0, p0300_show.stderr)
                        p0300_cfg = subprocess.run(
                            ["bash", str(SCRIPT), "--config", str(STAGE / "scripts" / "tests" / "fixtures" / "minimal-storage.json")],
                            env={**common_m, "MEGA2_DEPLOY_DIR": str(perm_0300)},
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual(p0300_cfg.returncode, 0, p0300_cfg.stderr)
                        p0300_unset = subprocess.run(
                            ["bash", str(SCRIPT), "--unset", "ui.lang"],
                            env={**common_m, "MEGA2_DEPLOY_DIR": str(perm_0300)},
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual((p0300_unset.returncode, p0300_unset.stdout), (2, ""))
                        self.assertEqual(json.loads(p0300_unset.stderr)["error"]["code"], "OPERATION_FAILED")
                    finally:
                        os.chmod(perm_0300, 0o700)
                    saved_0300 = schema.read_saved_values(perm_0300 / config_loader.DEFAULT_STATE_FILENAME, environ={})
                    self.assertNotIn("ui.lang", saved_0300)
                    self.assertEqual(saved_0300["deployment.project_name"], "keep0300")

                    perm_0100 = root / "perm-0100"
                    perm_0100.mkdir(mode=0o700)
                    st_0100 = schema._blank_state()
                    schema.apply_value(st_0100, "ui.lang", "en", "tui", environ={})
                    schema.save_state(st_0100, perm_0100 / config_loader.DEFAULT_STATE_FILENAME, environ={})
                    bytes_0100 = (perm_0100 / config_loader.DEFAULT_STATE_FILENAME).read_bytes()
                    os.chmod(perm_0100, 0o100)
                    try:
                        p0100_show = subprocess.run(
                            ["bash", str(SCRIPT), "--print-config"],
                            env={**common_m, "MEGA2_DEPLOY_DIR": str(perm_0100)},
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual(p0100_show.returncode, 0, p0100_show.stderr)
                        p0100_unset = subprocess.run(
                            ["bash", str(SCRIPT), "--unset", "ui.lang"],
                            env={**common_m, "MEGA2_DEPLOY_DIR": str(perm_0100)},
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual((p0100_unset.returncode, p0100_unset.stdout), (2, ""))
                        self.assertEqual(json.loads(p0100_unset.stderr)["error"]["code"], "OPERATION_FAILED")
                    finally:
                        os.chmod(perm_0100, 0o700)
                    self.assertEqual((perm_0100 / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), bytes_0100)

            wiz_proc, residue_wiz = self.run_bundle(["storage-only"], cwd=root, detach_tty=True, deploy_dir=deploy_dir)
            self.assertEqual(wiz_proc.returncode, 1, wiz_proc.stderr)
            self.assertIn("interactive terminal", wiz_proc.stderr)
            self.assertEqual(residue_wiz, [])

    def test_dl05_bundled_config_rejects_bad_key_type_empty_obj_and_secret_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            bad_key = root / "bad-key.json"
            bad_key.write_text('{"deployment": {"not_declared": true}}', encoding="utf-8")
            proc, residue = self.run_bundle(["--config", str(bad_key), "--print-config"], cwd=root, deploy_dir=deploy_dir)
            self.assertEqual(proc.returncode, 2)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], "UNKNOWN_OPTION")
            self.assertEqual(residue, [])

            for obj_doc, exp_code in (
                ({"not_declared": {}}, "UNKNOWN_OPTION"),
                ({"ssh": {"port": {}}}, "INVALID_VALUE"),
                ({"ui": {"lang": "en"}, "ghost": {}}, "UNKNOWN_OPTION"),
            ):
                p_obj = root / f"empty-{exp_code}.json"
                p_obj.write_text(json.dumps(obj_doc), encoding="utf-8")
                obj_show, _ = self.run_bundle(["--config", str(p_obj), "--print-config"], cwd=root, deploy_dir=deploy_dir)
                self.assertEqual(obj_show.returncode, 2, obj_doc)
                self.assertEqual(json.loads(obj_show.stderr)["error"]["code"], exp_code, obj_doc)
                obj_val, _ = self.run_bundle(["--config", str(p_obj)], cwd=root, deploy_dir=deploy_dir)
                self.assertEqual(obj_val.returncode, 2, obj_doc)
                self.assertEqual(json.loads(obj_val.stderr)["error"]["code"], exp_code, obj_doc)

            bad_type = root / "bad-type.json"
            bad_type.write_text('{"ssh": {"enabled": "not-boolean"}}', encoding="utf-8")
            proc_type, _ = self.run_bundle(["--config", str(bad_type), "--print-config"], cwd=root, deploy_dir=deploy_dir)
            self.assertEqual(proc_type.returncode, 2)
            self.assertEqual(json.loads(proc_type.stderr)["error"]["code"], "INVALID_VALUE")

            secret, _ = self.run_bundle(
                ["--set", "test.password=secret-not-allowed", "--print-config"], cwd=root, deploy_dir=deploy_dir,
            )
            self.assertEqual(secret.returncode, 2)
            self.assertEqual(json.loads(secret.stderr)["error"]["code"], "SECRET_PLAINTEXT_FORBIDDEN")
            self.assertNotIn("secret-not-allowed", secret.stdout + secret.stderr)

            secret_val, _ = self.run_bundle(["--set", "test.password=secret-val-only"], cwd=root, deploy_dir=deploy_dir)
            self.assertEqual(secret_val.returncode, 2)
            self.assertEqual(json.loads(secret_val.stderr)["error"]["code"], "SECRET_PLAINTEXT_FORBIDDEN")
            self.assertNotIn("secret-val-only", secret_val.stdout + secret_val.stderr)

            deep = root / "deep.json"
            deep.write_text(("[" * 200000) + ("]" * 200000), encoding="utf-8")
            proc_deep, _ = self.run_bundle(["--config", str(deep), "--print-config"], cwd=root, deploy_dir=deploy_dir)
            self.assertEqual(proc_deep.returncode, 2)
            self.assertEqual(json.loads(proc_deep.stderr)["error"]["code"], "INVALID_JSON")

    def test_dl05_bundled_config_refuses_fifo_symlink_ancestor_and_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            fifo = root / "config.fifo.json"
            os.mkfifo(fifo)
            started = time.monotonic()
            proc_fifo, residue = self.run_bundle(["--config", str(fifo), "--print-config"], cwd=root, timeout=20)
            self.assertLess(time.monotonic() - started, 15)
            self.assertEqual(proc_fifo.returncode, 2)
            self.assertEqual(json.loads(proc_fifo.stderr)["error"]["code"], "UNSAFE_PATH")
            self.assertEqual(residue, [])
            real_dir = root / "realdir"
            real_dir.mkdir(mode=0o700)
            real = real_dir / "real.json"
            real.write_text('{"ui": {"lang": "en"}}', encoding="utf-8")
            link = root / "link.json"
            link.symlink_to(real)
            proc_link, _ = self.run_bundle(["--config", str(link), "--print-config"], cwd=root)
            self.assertEqual(proc_link.returncode, 2)
            self.assertEqual(json.loads(proc_link.stderr)["error"]["code"], "UNSAFE_PATH")
            link_dir = root / "linkdir"
            link_dir.symlink_to(real_dir)
            proc_anc, _ = self.run_bundle(["--config", str(link_dir / "real.json"), "--print-config"], cwd=root)
            self.assertEqual(proc_anc.returncode, 2)
            self.assertEqual(json.loads(proc_anc.stderr)["error"]["code"], "UNSAFE_PATH")
            directory = root / "dir.json"
            directory.mkdir()
            proc_dir, _ = self.run_bundle(["--config", str(directory), "--print-config"], cwd=root)
            self.assertEqual(proc_dir.returncode, 2)
            self.assertEqual(json.loads(proc_dir.stderr)["error"]["code"], "UNSAFE_PATH")

    def test_dl05_bundled_config_literal_minimal_storage_fixture(self):
        fixture = STAGE / "scripts" / "tests" / "fixtures" / "minimal-storage.json"
        self.assertTrue(fixture.is_file())
        proc, residue = self.run_bundle(["--config", str(fixture), "--print-config"], cwd=STAGE)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        document = json.loads(proc.stdout)
        self.assertEqual(document["values"]["deployment.mode"], "storage-only")
        self.assertEqual(document["provenance"]["deployment.mode"], "config")
        self.assertEqual(residue, [])


if __name__ == "__main__":
    unittest.main()
