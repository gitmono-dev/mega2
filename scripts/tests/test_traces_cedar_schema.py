"""DL-08: Traces server_id/scope and Cedar custom-policy guards."""

import ast
from contextlib import nullcontext
import inspect
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import compose_gen
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema


ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy-local.sh"
CONTAINER_POLICY = schema.DL08_CEDAR_CONTAINER_PATH


def _render(state):
    return compose_gen.render_state(state)


def _load_compose_mega2_env(path):
    """Parse services.mega2.environment from a root Compose YAML template."""
    lines = path.read_text(encoding="utf-8").splitlines()
    in_services = False
    in_mega2 = False
    in_env = False
    in_anchor = ""
    anchors = {}
    env = {}
    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            in_mega2 = False
            in_env = False
            if ":" in stripped and "&" in stripped.split(":", 1)[1]:
                rhs = stripped.split(":", 1)[1].strip()
                in_anchor = rhs[1:].strip() if rhs.startswith("&") else ""
                if in_anchor:
                    anchors.setdefault(in_anchor, {})
            else:
                in_anchor = ""
            continue
        if in_anchor and indent >= 2 and ":" in stripped:
            key, val = stripped.split(":", 1)
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            anchors[in_anchor][key.strip()] = val
            continue
        if in_services and indent == 2 and stripped.endswith(":"):
            in_mega2 = stripped == "mega2:"
            in_env = False
            continue
        if in_mega2 and indent == 4:
            if stripped.startswith("environment:") and "*" in stripped.split(":", 1)[1]:
                alias = stripped.split(":", 1)[1].strip()[1:].strip()
                env.update(anchors.get(alias, {}))
                in_env = False
            else:
                in_env = stripped == "environment:"
            continue
        if in_env and indent >= 6 and ":" in stripped:
            key, val = stripped.split(":", 1)
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            env[key.strip()] = val
    return env


def _isolated_env(root):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
    }
    deploy_dir = Path(root) / "deploy"
    env.update(
        {
            "TMPDIR": str(root),
            "HOME": str(root),
            "MEGA2_DEPLOY_DIR": str(deploy_dir),
            "MEGA2_DEPLOY_LANG": "en",
            "NO_COLOR": "1",
        }
    )
    env.pop("MEGA2_CEDAR_POLICY_PATH", None)
    env.pop("MEGA_CEDAR__POLICY_PATH", None)
    return env, deploy_dir


# Direct apply fixtures use a simulated engine with no authority container
# or deployment manifest. Keep these adapters local to that shell.
_FAKE_AUTHORITY = """
dl15_precheck_write() { return 0; }
dl15_run_guarded() { shift; "$@"; }
dl15_authority_override_path() { return 1; }
dl_post_deploy_test() { return 0; }
"""


class TracesCedarTests(unittest.TestCase):
    def test_dl08_first_enable_generates_non_nil_uuid(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            for name in ("one", "two"):
                with self.subTest(name=name):
                    state = schema.load_state(cli_values={"traces.enabled": True}, environ=env)
                    raw = state["values"]["traces.server_id"]
                    parsed = UUID(raw)
                    self.assertEqual(parsed.version, 4)
                    self.assertTrue(parsed.int)
                    self.assertEqual(raw, str(parsed))
                    self.assertEqual(state["value_states"]["traces.server_id"], "explicit")
                    self.assertEqual(state["provenance"]["traces.server_id"], "generated")
            first = schema.load_state(cli_values={"traces.enabled": True}, environ=env)["values"]["traces.server_id"]
            second = schema.load_state(cli_values={"traces.enabled": True}, environ=env)["values"]["traces.server_id"]
            self.assertNotEqual(first, second)

    def test_dl08_persisted_server_id_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            path = Path(tmp) / "state.json"
            state = schema.load_state(cli_values={"traces.enabled": True}, environ=env)
            schema.save_state(state, path)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["values"]["traces.server_id"], state["values"]["traces.server_id"])
            reloaded = schema.load_state(saved_path=path, cli_values={"traces.scope": "east"}, environ=env)
            self.assertEqual(reloaded["values"]["traces.server_id"], state["values"]["traces.server_id"])
            self.assertEqual(reloaded["provenance"]["traces.server_id"], "saved")
            self.assertEqual(reloaded["values"]["traces.scope"], "east")
            disabled = schema.load_state(saved_path=path, cli_values={"traces.enabled": False}, environ=env)
            self.assertEqual(disabled["values"]["traces.server_id"], state["values"]["traces.server_id"])

    def test_dl08_cli_set_persists_server_id_across_invocations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            first = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            state_path = deploy_dir / "deploy-state.json"
            self.assertTrue(state_path.is_file())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            saved_id = saved["values"]["traces.server_id"]
            self.assertTrue(UUID(saved_id).int)
            second = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.scope=east", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(second.returncode, 0, second.stderr)
            document = json.loads(second.stdout)
            self.assertEqual(document["values"]["traces.server_id"], saved_id)
            self.assertEqual(document["values"]["traces.enabled"], True)
            self.assertEqual(document["values"]["traces.scope"], "east")
            self.assertEqual(
                json.loads(state_path.read_text(encoding="utf-8"))["values"]["traces.server_id"],
                saved_id,
            )
            mutating = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.scope=west"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(mutating.returncode, 0, mutating.stderr)
            persisted_after = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted_after["values"]["traces.server_id"], saved_id)
            self.assertIs(persisted_after["values"]["traces.enabled"], True)
            self.assertEqual(persisted_after["values"]["traces.scope"], "west")

    def test_dl08_cli_inline_set_persists_server_id_across_invocations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            first = subprocess.run(
                ["bash", str(DEPLOY), "--set=traces.enabled=true", "--set=traces.scope=west"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            state_path = deploy_dir / "deploy-state.json"
            self.assertTrue(state_path.is_file())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            saved_id = saved["values"]["traces.server_id"]
            self.assertTrue(UUID(saved_id).int)
            self.assertEqual(saved["values"]["traces.enabled"], True)
            self.assertEqual(saved["values"]["traces.scope"], "west")
            printed = subprocess.run(
                ["bash", str(DEPLOY), "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(printed.returncode, 0, printed.stderr)
            document = json.loads(printed.stdout)
            self.assertEqual(document["values"]["traces.server_id"], saved_id)
            self.assertEqual(document["values"]["traces.scope"], "west")

    def test_dl08_deploy_dir_override_isolates_read_lock_and_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, dir_a = _isolated_env(root)
            dir_b = root / "deploy-b"
            seed_a = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(seed_a.returncode, 0, seed_a.stderr)
            state_a = dir_a / "deploy-state.json"
            lock_a = dir_a / "deploy-state.json.lock"
            before_a = state_a.read_bytes()
            id_a = json.loads(before_a.decode("utf-8"))["values"]["traces.server_id"]
            self.assertTrue(lock_a.exists())
            self.assertFalse((dir_a / ".dl08-server-id.lock").exists())
            lock_a.unlink()

            enable_b = subprocess.run(
                [
                    "bash",
                    str(DEPLOY),
                    "--set",
                    f"deployment.deploy_dir={dir_b}",
                    "--set",
                    "traces.enabled=true",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(enable_b.returncode, 0, enable_b.stderr)
            self.assertEqual(state_a.read_bytes(), before_a)
            self.assertFalse(lock_a.exists())

            state_b = dir_b / "deploy-state.json"
            self.assertTrue(state_b.is_file())
            self.assertTrue((dir_b / "deploy-state.json.lock").exists())
            self.assertFalse((dir_b / ".dl08-server-id.lock").exists())
            id_b = json.loads(state_b.read_text(encoding="utf-8"))["values"]["traces.server_id"]
            self.assertTrue(UUID(id_b).int)
            self.assertNotEqual(id_b, id_a)

            shown_b = subprocess.run(
                ["bash", str(DEPLOY), "--set", f"deployment.deploy_dir={dir_b}", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(shown_b.returncode, 0, shown_b.stderr)
            self.assertEqual(json.loads(shown_b.stdout)["values"]["traces.server_id"], id_b)
            self.assertEqual(state_a.read_bytes(), before_a)

    def test_dl08_config_deploy_dir_and_unset_scope_commit_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, dir_a = _isolated_env(root)
            env.pop("MEGA2_DEPLOY_DIR", None)
            dir_b = root / "cfg-deploy-b"
            cfg = root / "traces-cfg.json"
            cfg.write_text(
                json.dumps(
                    {
                        "deployment": {"deploy_dir": str(dir_b)},
                        "traces": {"enabled": True, "scope": "alpha"},
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                ["bash", str(DEPLOY), "--config", str(cfg)],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state_b = dir_b / "deploy-state.json"
            self.assertTrue(state_b.is_file())
            self.assertFalse((dir_a / "deploy-state.json").exists())
            saved_b = json.loads(state_b.read_text(encoding="utf-8"))
            self.assertTrue(UUID(saved_b["values"]["traces.server_id"]).int)
            self.assertEqual(saved_b["values"]["traces.scope"], "alpha")

            unset_proc = subprocess.run(
                [
                    "bash",
                    str(DEPLOY),
                    "--set",
                    f"deployment.deploy_dir={dir_b}",
                    "--unset=traces.scope",
                    "--set=traces.enabled=true",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(unset_proc.returncode, 0, unset_proc.stderr)
            after_unset = json.loads(state_b.read_text(encoding="utf-8"))
            self.assertEqual(after_unset["values"]["traces.server_id"], saved_b["values"]["traces.server_id"])
            self.assertNotIn("traces.scope", after_unset["values"])

    def test_dl08_guard_rejects_bind_source_mismatch_and_unreadable_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _deploy_dir = _isolated_env(root)
            p1 = root / "p1.cedar"
            p2 = root / "p2.cedar"
            p1.write_text("permit(principal, action, resource);", encoding="utf-8")
            p2.write_text("permit(principal, action, resource);", encoding="utf-8")
            st_file = root / "st.json"
            st_file.write_text(
                json.dumps({"values": {"cedar.policy_path": str(p1), "monorepo.push_policy": "review"}}),
                encoding="utf-8",
            )
            compose_mismatch = root / "mismatch.yml"
            compose_mismatch.write_text(
                (
                    "services:\n  mega2:\n    environment:\n"
                    "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                    "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                    f'    volumes:\n      - "{p2}:{CONTAINER_POLICY}:ro"\n'
                ),
                encoding="utf-8",
            )
            script = 'source "$1"; dl08_cedar_install_guard "$2" "$3"'
            bad_mismatch = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(compose_mismatch), str(st_file)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(bad_mismatch.returncode, 0)
            self.assertIn("does not match", bad_mismatch.stdout + bad_mismatch.stderr)

            unreadable = root / "secret.cedar"
            unreadable.write_text("permit(principal, action, resource);", encoding="utf-8")
            os.chmod(unreadable, 0o000)
            try:
                access_ctx = (
                    nullcontext()
                    if os.geteuid() != 0
                    else mock.patch("os.access", return_value=False)
                )
                with access_ctx:
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(
                            cli_values={"cedar.enforcement": "shadow", "cedar.policy_path": str(unreadable)},
                            environ=env,
                        )
                    self.assertEqual(caught.exception.code, "CEDAR_POLICY_FILE_MISSING")
                compose_unreadable = root / "unreadable.yml"
                compose_unreadable.write_text(
                    (
                        "services:\n  mega2:\n    environment:\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                        "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                        f'    volumes:\n      - "{unreadable}:{CONTAINER_POLICY}:ro"\n'
                    ),
                    encoding="utf-8",
                )
                if os.geteuid() != 0:
                    bad_unreadable = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(compose_unreadable), ""],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                else:
                    unreadable_fifo = root / "fifo.cedar"
                    os.mkfifo(unreadable_fifo)
                    compose_fifo = root / "unreadable-fifo.yml"
                    compose_fifo.write_text(
                        (
                            "services:\n  mega2:\n    environment:\n"
                            "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                            "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                            f'    volumes:\n      - "{unreadable_fifo}:{CONTAINER_POLICY}:ro"\n'
                        ),
                        encoding="utf-8",
                    )
                    bad_unreadable = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(compose_fifo), ""],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                self.assertNotEqual(bad_unreadable.returncode, 0)
                self.assertIn("unreadable", bad_unreadable.stdout + bad_unreadable.stderr)
            finally:
                os.chmod(unreadable, 0o600)

    def test_dl08_guard_validates_state_policy_path_independently_of_legacy_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _deploy_dir = _isolated_env(root)
            missing_policy = root / "dl08-missing.cedar"
            st_file = root / "st.json"
            st_file.write_text(
                json.dumps({"values": {"cedar.policy_path": str(missing_policy)}}),
                encoding="utf-8",
            )
            legacy_target = Path("/etc/hosts")
            if not (legacy_target.is_file() and os.access(legacy_target, os.R_OK)):
                legacy_target = root / "legacy-readable.cedar"
                legacy_target.write_text("permit(principal, action, resource);", encoding="utf-8")
            final_json = root / "final.json"
            final_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CEDAR__ENFORCEMENT": "shadow",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                    "MEGA_CEDAR__POLICY_PATH": str(legacy_target),
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            script = 'source "$1"; MODE=megaui; ACCESS=local; dl08_cedar_install_guard "$2" "$3"'
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(final_json), str(st_file)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(str(missing_policy), proc.stdout + proc.stderr)

    def test_dl08_derive_and_state_from_env_remain_pure_before_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            deploy_dir.mkdir(parents=True)
            state_path = deploy_dir / "deploy-state.json"
            original = '{"schema_version":1,"values":{"traces.enabled":true}}\n'
            state_path.write_text(original, encoding="utf-8")

            # Direct derive_values / load_state must remain pure.
            in_mem = schema.load_state(saved_path=state_path, environ=env)
            self.assertTrue(UUID(in_mem["values"]["traces.server_id"]).int)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)
            self.assertFalse((deploy_dir / "deploy-state.json.lock").exists())
            self.assertFalse((deploy_dir / ".dl08-server-id.lock").exists())

            # Wizard state-from-env seeding must remain pure (no lock, no rewrite).
            seed_out = root / "seed.json"
            script = 'source "$1"; dl06_run_compose_gen state-from-env "$2"'
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(seed_out)],
                env={**env, "DL_DEPLOY_DIR_CLI": str(deploy_dir)},
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            seed_doc = json.loads(seed_out.read_text(encoding="utf-8"))
            self.assertTrue(UUID(seed_doc["values"]["traces.server_id"]).int)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)
            self.assertFalse((deploy_dir / "deploy-state.json.lock").exists())

            # Wizard dl26_seed_effective_images must also leave deploy-state.json untouched.
            seed_fn_script = (
                'source "$1"; reset_runtime_state; dl_ensure_modules; '
                'TMP_DIR="$2"; DEPLOY_DIR="$3"; PLATFORM=linux; PROJECT=mega2; MODE=megaui; '
                'dl26_seed_effective_images "$4"'
            )
            seed_fn = subprocess.run(
                ["bash", "-c", seed_fn_script, "bash", str(DEPLOY), str(root), str(deploy_dir), str(state_path)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(seed_fn.returncode, 0, seed_fn.stderr)
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)
            self.assertFalse((deploy_dir / "deploy-state.json.lock").exists())

            # Explicit post-confirmation commit persists once under shared lock.
            commit_script = 'source "$1"; dl06_run_compose_gen commit-traces-identity "$2"'
            committed = subprocess.run(
                ["bash", "-c", commit_script, "bash", str(DEPLOY), str(seed_out)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(committed.returncode, 0, committed.stderr)
            self.assertTrue((deploy_dir / "deploy-state.json.lock").exists())
            self.assertFalse((deploy_dir / ".dl08-server-id.lock").exists())
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["values"]["traces.server_id"], seed_doc["values"]["traces.server_id"])

    def test_dl08_concurrent_first_enable_reuses_one_server_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            procs = [
                subprocess.Popen(
                    ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for _ in range(2)
            ]
            outputs = [proc.communicate(timeout=120) for proc in procs]
            for proc, (_stdout, stderr) in zip(procs, outputs):
                self.assertEqual(proc.returncode, 0, stderr)
            state_path = deploy_dir / "deploy-state.json"
            saved_id = json.loads(state_path.read_text(encoding="utf-8"))["values"]["traces.server_id"]
            self.assertTrue(UUID(saved_id).int)
            shown = subprocess.run(
                ["bash", str(DEPLOY), "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertEqual(json.loads(shown.stdout)["values"]["traces.server_id"], saved_id)

            # Force two concurrent committers with distinct provisional UUIDs and assert
            # both returned/printed UUIDs match the single persisted winner.
            race_dir = root / "deploy-race"
            race_env = dict(env)
            race_env["MEGA2_DEPLOY_DIR"] = str(race_dir)
            race_env["DL_DEPLOY_DIR_CLI"] = str(race_dir)
            seed_1 = root / "race-seed-1.json"
            seed_2 = root / "race-seed-2.json"
            seed_cmd = 'source "$1"; dl06_run_compose_gen state-from-env "$2" --set traces.enabled=true'
            for seed_path in (seed_1, seed_2):
                seeded = subprocess.run(
                    ["bash", "-c", seed_cmd, "bash", str(DEPLOY), str(seed_path)],
                    env=race_env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(seeded.returncode, 0, seeded.stderr)
            # Ensure distinct provisional UUIDs before concurrent commit.
            doc1 = json.loads(seed_1.read_text(encoding="utf-8"))
            doc2 = json.loads(seed_2.read_text(encoding="utf-8"))
            self.assertNotEqual(doc1["values"]["traces.server_id"], doc2["values"]["traces.server_id"])
            commit_and_print = (
                'source "$1"; dl06_run_compose_gen commit-traces-identity "$2" && '
                'python3 -I -B -c \'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["values"]["traces.server_id"])\' "$2"'
            )
            c_procs = [
                subprocess.Popen(
                    ["bash", "-c", commit_and_print, "bash", str(DEPLOY), str(seed_path)],
                    env=race_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for seed_path in (seed_1, seed_2)
            ]
            c_outs = [proc.communicate(timeout=120) for proc in c_procs]
            returned_ids = []
            for proc, (stdout, stderr) in zip(c_procs, c_outs):
                self.assertEqual(proc.returncode, 0, stderr)
                uid = stdout.strip().splitlines()[-1]
                self.assertTrue(UUID(uid).int)
                returned_ids.append(uid)
            race_saved_id = json.loads((race_dir / "deploy-state.json").read_text(encoding="utf-8"))["values"]["traces.server_id"]
            self.assertEqual(returned_ids[0], race_saved_id)
            self.assertEqual(returned_ids[1], race_saved_id)

            # Concurrent app.main CLI calls returning committed state UUIDs via stdout.
            cli_dir = root / "deploy-cli-race"
            cli_env = dict(env)
            cli_env["MEGA2_DEPLOY_DIR"] = str(cli_dir)
            driver = (
                "import sys\n"
                "from pathlib import Path\n"
                f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                "from deploy_local.py import app, options_schema as schema\n"
                "orig = schema.dl08_persist_traces_identity\n"
                "captured = []\n"
                "def wrapped(*a, **kw):\n"
                "    st = orig(*a, **kw)\n"
                "    captured.append(st['values']['traces.server_id'])\n"
                "    return st\n"
                "schema.dl08_persist_traces_identity = wrapped\n"
                "rc = app.main(['cli', '--set', 'traces.enabled=true'])\n"
                "assert rc == 0, rc\n"
                "print(captured[-1])\n"
            )
            cli_procs = [
                subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", driver],
                    env=cli_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for _ in range(2)
            ]
            cli_outs = [proc.communicate(timeout=120) for proc in cli_procs]
            cli_ids = []
            for proc, (stdout, stderr) in zip(cli_procs, cli_outs):
                self.assertEqual(proc.returncode, 0, stderr)
                uid = stdout.strip().splitlines()[-1]
                self.assertTrue(UUID(uid).int)
                cli_ids.append(uid)
            cli_saved_id = json.loads((cli_dir / "deploy-state.json").read_text(encoding="utf-8"))["values"]["traces.server_id"]
            self.assertEqual(cli_ids[0], cli_saved_id)
            self.assertEqual(cli_ids[1], cli_saved_id)

    def test_dl08_print_config_and_dry_run_stay_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            printed = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(printed.returncode, 0, printed.stderr)
            self.assertTrue(UUID(json.loads(printed.stdout)["values"]["traces.server_id"]).int)
            self.assertFalse((deploy_dir / "deploy-state.json").exists())
            self.assertFalse((deploy_dir / "deploy-state.json.lock").exists())
            self.assertFalse((deploy_dir / ".dl08-server-id.lock").exists())
            dry = subprocess.run(
                ["bash", str(DEPLOY), "--dry-run", "--set", "traces.enabled=true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertFalse((deploy_dir / "deploy-state.json").exists())
            self.assertFalse((deploy_dir / "deploy-state.json.lock").exists())
            self.assertFalse((deploy_dir / ".dl08-server-id.lock").exists())
            # --set cedar.* follows standard non-persisting CLI --set semantics.
            cedar_only = subprocess.run(
                ["bash", str(DEPLOY), "--set", "cedar.enforcement=shadow"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(cedar_only.returncode, 0, cedar_only.stderr)
            self.assertFalse((deploy_dir / "deploy-state.json").exists())

    def test_dl08_invalid_or_missing_server_id_is_refused_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            path = Path(tmp) / "state.json"
            state = schema.load_state(cli_values={"traces.enabled": True}, environ=env)
            schema.save_state(state, path)
            before = path.read_bytes()
            for invalid in ("bad", str(UUID(int=0)), "a-" + "b" * 31, " "):
                with self.subTest(invalid=invalid):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(saved_path=path, cli_values={"traces.server_id": invalid}, environ=env)
                    self.assertEqual(caught.exception.code, "INVALID_TRACES_SERVER_ID")
                    self.assertEqual(path.read_bytes(), before)
            for absent in ("", None):
                with self.subTest(absent=absent):
                    with self.assertRaises(schema.ConfigError) as missing:
                        schema.load_state(saved_path=path, cli_values={"traces.server_id": absent}, environ=env)
                    self.assertEqual(missing.exception.code, "TRACES_SERVER_ID_REQUIRED")
                    self.assertEqual(path.read_bytes(), before)
                    with self.assertRaises(schema.ConfigError) as disabled_missing:
                        schema.load_state(
                            saved_path=path,
                            cli_values={"traces.enabled": False, "traces.server_id": absent},
                            environ=env,
                        )
                    self.assertEqual(disabled_missing.exception.code, "TRACES_SERVER_ID_REQUIRED")
                    self.assertEqual(path.read_bytes(), before)
                    with self.assertRaises(schema.ConfigError) as fresh_disabled_missing:
                        schema.load_state(
                            cli_values={"traces.enabled": False, "traces.server_id": absent},
                            environ=env,
                        )
                    self.assertEqual(fresh_disabled_missing.exception.code, "TRACES_SERVER_ID_REQUIRED")
            with self.assertRaises(schema.ConfigError) as disabled_bad:
                schema.load_state(cli_values={"traces.enabled": False, "traces.server_id": "bad"}, environ=env)
            self.assertEqual(disabled_bad.exception.code, "INVALID_TRACES_SERVER_ID")

            # CLI byte-for-byte state preservation on --set traces.enabled=false --set 'traces.server_id='
            cli_root = Path(tmp) / "cli_case"
            cli_root.mkdir()
            cli_env, cli_deploy_dir = _isolated_env(cli_root)
            enabled_cli = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(enabled_cli.returncode, 0, enabled_cli.stderr)
            cli_state = cli_deploy_dir / "deploy-state.json"
            before_cli = cli_state.read_bytes()
            refused_cli = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=false", "--set", "traces.server_id="],
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(refused_cli.returncode, 2, refused_cli.stderr)
            self.assertEqual(json.loads(refused_cli.stderr)["error"]["code"], "TRACES_SERVER_ID_REQUIRED")
            self.assertEqual(cli_state.read_bytes(), before_cli)

            # Intentional removal via --unset traces.server_id when disabling works cleanly.
            unset_cli = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=false", "--unset", "traces.server_id"],
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(unset_cli.returncode, 0, unset_cli.stderr)
            after_unset = json.loads(cli_state.read_text(encoding="utf-8"))
            self.assertFalse(after_unset["values"]["traces.enabled"])
            self.assertNotIn("traces.server_id", after_unset["values"])

    def test_dl08_effective_traces_parameters_are_rendered_into_mega2_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            state = schema.load_state(cli_values={"traces.enabled": True, "traces.scope": "team a"}, environ=env)
            text = _render(state)
            self.assertIn("MEGA_TRACES__ENABLED", text)
            self.assertIn(state["values"]["traces.server_id"], text)
            self.assertIn("MEGA_TRACES__SCOPE", text)
            self.assertIn("team a", text)
            model = compose_gen.build_model(state)
            self.assertEqual(model["services"]["mega2"]["environment"]["MEGA_TRACES__SCOPE"], "team a")
            for service, body in model["services"].items():
                if service == "mega2":
                    continue
                svc_env = body.get("environment", {})
                self.assertNotIn("MEGA_TRACES__ENABLED", svc_env)
                self.assertNotIn("MEGA_TRACES__SERVER_ID", svc_env)
                self.assertNotIn("MEGA_TRACES__SCOPE", svc_env)

    def test_dl08_whitespace_scope_refused_and_dollar_escaped_in_compose(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            for blank, expected_code in (("", "INVALID_VALUE"), (" ", "INVALID_VALUE"), ("   ", "INVALID_VALUE"), ("\t  ", "CONTROL_CHARACTER")):
                with self.subTest(blank=repr(blank)):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(cli_values={"traces.enabled": True, "traces.scope": blank}, environ=env)
                    self.assertEqual(caught.exception.code, expected_code)
                    self.assertEqual(caught.exception.key, "traces.scope")
            state = schema.load_state(cli_values={"traces.enabled": True, "traces.scope": "team-$REGION"}, environ=env)
            self.assertEqual(state["values"]["traces.scope"], "team-$REGION")
            model = compose_gen.build_model(state)
            self.assertEqual(model["services"]["mega2"]["environment"]["MEGA_TRACES__SCOPE"], "team-$REGION")
            text = _render(state)
            self.assertIn('MEGA_TRACES__SCOPE: "team-$$REGION"', text)

    def test_dl08_disabled_features_inject_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            default_state = schema.load_state(environ=env)
            self.assertEqual(default_state["values"]["monorepo.push_policy"], "review")
            self.assertEqual(compose_gen.dl08_feature_env(default_state), {})
            text = _render(default_state)
            for name in ("MEGA_TRACES__", "MEGA_CEDAR__", "MEGA_BOT_AUTH__", "MEGA_MONOREPO__PUSH_POLICY"):
                self.assertNotIn(name, text)
            disabled = schema.load_state(cli_values={"traces.enabled": False, "cedar.enforcement": "off"}, environ=env)
            self.assertEqual(compose_gen.dl08_feature_env(disabled), {})
            self.assertNotIn(CONTAINER_POLICY, _render(disabled))

    def test_dl08_mode_aware_push_policy_default_and_cedar_constraints(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            megaui_default = schema.load_state(cli_values={"deployment.mode": "megaui"}, environ=env)
            self.assertEqual(megaui_default["values"]["monorepo.push_policy"], "review")
            self.assertEqual(megaui_default["value_states"]["monorepo.push_policy"], "auto")

            storage_default = schema.load_state(cli_values={"deployment.mode": "storage-only"}, environ=env)
            self.assertEqual(storage_default["values"]["monorepo.push_policy"], "trunk")
            self.assertEqual(storage_default["value_states"]["monorepo.push_policy"], "auto")

            for mode in ("shadow", "enforce"):
                with self.subTest(megaui_mode=mode):
                    # megaui defaults monorepo.push_policy to review and needs no cedar.policy_path
                    ok_state = schema.load_state(
                        cli_values={"deployment.mode": "megaui", "cedar.enforcement": mode},
                        environ=env,
                    )
                    self.assertEqual(ok_state["values"]["monorepo.push_policy"], "review")
                    f_env = compose_gen.dl08_feature_env(ok_state)
                    self.assertEqual(f_env["MEGA_CEDAR__ENFORCEMENT"], mode)
                    self.assertEqual(f_env["MEGA_MONOREPO__PUSH_POLICY"], "review")
                    self.assertNotIn("MEGA_CEDAR__POLICY_PATH", f_env)
                    ok_volumes = compose_gen.build_model(ok_state)["services"]["mega2"].get("volumes") or []
                    self.assertFalse(any(CONTAINER_POLICY in str(item) for item in ok_volumes))

                with self.subTest(storage_default_conflict=mode):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(
                            cli_values={"deployment.mode": "storage-only", "cedar.enforcement": mode},
                            environ=env,
                        )
                    self.assertEqual(caught.exception.code, "CEDAR_POLICY_CONFLICT")

            for policy, mode, expected_code in (
                ("review", "on", "INVALID_VALUE"),
                ("trunk", "shadow", "CEDAR_POLICY_CONFLICT"),
                ("trunk", "enforce", "CEDAR_POLICY_CONFLICT"),
            ):
                with self.subTest(policy=policy, mode=mode):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(
                            cli_values={
                                "monorepo.push_policy": policy,
                                "cedar.enforcement": mode,
                            },
                            environ=env,
                        )
                    self.assertEqual(caught.exception.code, expected_code)

    def test_dl08_validate_rs_pairing_renders_push_policy_review_without_unknown_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            policy = Path(tmp) / "team.cedar"
            policy.write_text("permit(principal, action, resource);", encoding="utf-8")

            # storage-only inherits /etc/mega2/config.toml ([git] push_auth = "none"),
            # so active Cedar or monorepo.push_policy=review must be refused before any write.
            for cli in (
                {"deployment.mode": "storage-only", "cedar.enforcement": "shadow"},
                {"deployment.mode": "storage-only", "cedar.enforcement": "shadow", "monorepo.push_policy": "review"},
                {"deployment.mode": "storage-only", "cedar.enforcement": "enforce", "monorepo.push_policy": "review"},
                {"deployment.mode": "storage-only", "monorepo.push_policy": "review", "cedar.enforcement": "off"},
            ):
                with self.subTest(storage_only_refused=cli):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(cli_values=cli, environ=env)
                    self.assertEqual(caught.exception.code, "CEDAR_POLICY_CONFLICT")

            # megaui uses /etc/mega2/config-review.toml (omits git.push_auth) and passes cleanly
            # both with policy_path omitted and with policy_path explicitly set.
            for explicit_path in (False, True):
                with self.subTest(mode="megaui", explicit_policy_path=explicit_path):
                    cli = {"deployment.mode": "megaui", "cedar.enforcement": "shadow"}
                    if explicit_path:
                        cli["cedar.policy_path"] = str(policy)
                    state = schema.load_state(cli_values=cli, environ=env)
                    feature_env = compose_gen.dl08_feature_env(state)
                    self.assertEqual(feature_env["MEGA_CEDAR__ENFORCEMENT"], "shadow")
                    self.assertEqual(feature_env["MEGA_MONOREPO__PUSH_POLICY"], "review")
                    self.assertNotIn("MEGA_CEDAR__POLICY_PATH", feature_env)
                    self.assertNotIn("MEGA_BOT_AUTH__ENABLED", feature_env)
                    self.assertNotIn("MEGA_GIT__PUSH_AUTH", feature_env)
                    model = compose_gen.build_model(state)
                    volumes = model["services"]["mega2"].get("volumes") or []
                    self.assertFalse(any(CONTAINER_POLICY in str(item) for item in volumes))
                    rendered = _render(state)
                    self.assertNotIn(CONTAINER_POLICY, rendered)
                    self.assertNotIn(f"{policy}:{CONTAINER_POLICY}:ro", rendered)
                    self.assertNotIn("MEGA_CEDAR__POLICY_PATH", rendered)
                    self.assertNotIn("MEGA_GIT__PUSH_AUTH", rendered)
                    for platform_name in ("linux", "macos"):
                        root_name = (
                            "linux-megaui-compose.yml"
                            if platform_name == "linux"
                            else "macos-orbstack-megaui-compose.yml"
                        )
                        merged = _load_compose_mega2_env(ROOT / root_name)
                        # Model /etc/mega2/config.toml default push_auth="none" when MEGA_CONFIG is unset.
                        if not merged.get("MEGA_CONFIG") and "MEGA_GIT__PUSH_AUTH" not in merged:
                            merged["MEGA_GIT__PUSH_AUTH"] = "none"
                        for k, v in model["services"]["mega2"]["environment"].items():
                            if v is None:
                                merged.pop(k, None)
                            else:
                                merged[k] = v
                        # validate_trunk_config_surface rules from mega2/src/config/validate.rs:905-933.
                        self.assertEqual(merged["MEGA_CONFIG"], "/etc/mega2/config-review.toml")
                        self.assertEqual(merged["MEGA_CEDAR__ENFORCEMENT"], "shadow")
                        self.assertEqual(merged["MEGA_MONOREPO__PUSH_POLICY"], "review")
                        self.assertNotEqual(merged.get("MEGA_GIT__PUSH_AUTH"), "none")
                        self.assertNotIn("MEGA_CEDAR__POLICY_PATH", merged)

    def test_dl08_noninteractive_missing_policy_file_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"HOME": tmp}
            missing = root / "missing.cedar"
            directory = root / "dir.cedar"
            directory.mkdir()
            for target in (missing, directory):
                with self.subTest(target=target.name):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(
                            cli_values={
                                "monorepo.push_policy": "review",
                                "cedar.enforcement": "off",
                                "cedar.policy_path": str(target),
                                "deployment.non_interactive": True,
                            },
                            environ=env,
                        )
                    self.assertEqual(caught.exception.code, "CEDAR_POLICY_FILE_MISSING")
            policy = root / "policy.cedar"
            policy.write_text("permit(principal, action, resource);", encoding="utf-8")
            state = schema.load_state(
                cli_values={
                    "monorepo.push_policy": "review",
                    "cedar.enforcement": "off",
                    "cedar.policy_path": str(policy),
                    "deployment.non_interactive": True,
                },
                environ=env,
            )
            self.assertEqual(state["values"]["cedar.enforcement"], "off")
            policy.unlink()
            with self.assertRaises(schema.ConfigError) as after_delete:
                schema.load_state(
                    cli_values={
                        "monorepo.push_policy": "review",
                        "cedar.enforcement": "off",
                        "cedar.policy_path": str(policy),
                        "deployment.non_interactive": True,
                    },
                    environ=env,
                )
            self.assertEqual(after_delete.exception.code, "CEDAR_POLICY_FILE_MISSING")

    def test_dl08_noninteractive_flag_cannot_be_downgraded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            missing = root / "absent.cedar"
            refused = subprocess.run(
                [
                    "bash",
                    str(DEPLOY),
                    "--non-interactive",
                    "--set",
                    "cedar.enforcement=off",
                    "--set",
                    f"cedar.policy_path={missing}",
                    "--set",
                    "deployment.non_interactive=false",
                    "--print-config",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(refused.returncode, 2, refused.stderr)
            self.assertEqual(json.loads(refused.stderr)["error"]["code"], "CEDAR_POLICY_FILE_MISSING")
            self.assertFalse((deploy_dir / "deploy-state.json").exists())
            unset = subprocess.run(
                [
                    "bash",
                    str(DEPLOY),
                    "--non-interactive",
                    "--set",
                    "cedar.enforcement=off",
                    "--set",
                    f"cedar.policy_path={missing}",
                    "--unset",
                    "deployment.non_interactive",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(unset.returncode, 2, unset.stderr)
            self.assertEqual(json.loads(unset.stderr)["error"]["code"], "CEDAR_POLICY_FILE_MISSING")
            self.assertFalse((deploy_dir / "deploy-state.json").exists())

    def test_dl08_cli_entry_point_generates_and_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stdout = _Stream()
            stderr = _Stream()
            rc = app.cli_main(
                ["--set", "traces.enabled=true", "--print-config"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(root / "deploy")},
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(rc, 0, stderr.text)
            document = json.loads(stdout.text)
            parsed = UUID(document["values"]["traces.server_id"])
            self.assertTrue(parsed.int)
            self.assertEqual(document["value_states"]["traces.server_id"], "explicit")
            refused_out = _Stream()
            refused_err = _Stream()
            rc_bad = app.cli_main(
                ["--set", "traces.server_id=not-a-uuid", "--print-config"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(root / "deploy")},
                stdout=refused_out,
                stderr=refused_err,
            )
            self.assertEqual(rc_bad, 2)
            self.assertEqual(json.loads(refused_err.text)["error"]["code"], "INVALID_TRACES_SERVER_ID")
            self.assertEqual(refused_out.text, "")
            self.assertFalse((root / "deploy" / "deploy-state.json").exists())

    def test_dl08_config_loader_path_refuses_before_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            original = json.dumps({"traces": {"enabled": True, "server_id": "nope"}})
            config.write_text(original, encoding="utf-8")
            with self.assertRaises(schema.ConfigError) as caught:
                config_loader.load_state(config_path=str(config), environ={"HOME": str(root)})
            self.assertEqual(caught.exception.code, "INVALID_TRACES_SERVER_ID")
            self.assertEqual(config.read_text(encoding="utf-8"), original)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["config.json"])

    def test_dl08_bundled_cli_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            ok = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            document = json.loads(ok.stdout)
            self.assertTrue(UUID(document["values"]["traces.server_id"]).int)
            bad = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.server_id=nope", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(json.loads(bad.stderr)["error"]["code"], "INVALID_TRACES_SERVER_ID")
            self.assertFalse((deploy_dir / "deploy-state.json").exists())
            self.assertEqual(sorted(p.name for p in root.iterdir() if p.name.startswith("deploy-local")), [])

    def test_dl08_cedar_install_guard_accepts_validated_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy_file = root / "policy.cedar"
            policy_file.write_text("permit(principal, action, resource);", encoding="utf-8")
            dollar_policy = root / "team$east.cedar"
            dollar_policy.write_text("permit(principal, action, resource);", encoding="utf-8")
            missing_file = root / "missing.cedar"
            policy_dir = root / "policy_dir"
            policy_dir.mkdir()
            state_file = root / "state.json"
            state_file.write_text(
                json.dumps({"values": {"cedar.policy_path": str(policy_file), "monorepo.push_policy": "review"}}),
                encoding="utf-8",
            )
            dollar_state_file = root / "dollar-state.json"
            dollar_state_obj = schema.load_state(
                cli_values={"cedar.enforcement": "shadow", "cedar.policy_path": str(dollar_policy)},
                environ={"HOME": tmp},
            )
            dollar_state_file.write_text(
                json.dumps(
                    {
                        "values": dollar_state_obj["values"],
                        "value_states": dollar_state_obj["value_states"],
                        "provenance": dollar_state_obj["provenance"],
                    }
                ),
                encoding="utf-8",
            )
            rendered_dollar = _render(dollar_state_obj)
            self.assertNotIn("team$$east.cedar", rendered_dollar)
            self.assertNotIn(CONTAINER_POLICY, rendered_dollar)
            dollar_mount = f"{dollar_policy}:{CONTAINER_POLICY}:ro".replace("$", "$$")

            env, _deploy_dir = _isolated_env(root)
            mount = f"{policy_file}:{CONTAINER_POLICY}:ro"

            cases = (
                (
                    "map_off",
                    "services:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: off\n",
                    "",
                    True,
                    "GUARD_OK",
                ),
                (
                    "map_shadow_valid",
                    f'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_CEDAR__ENFORCEMENT: shadow\n      MEGA_CEDAR__POLICY_PATH: "{policy_file}"\n',
                    "",
                    True,
                    "GUARD_OK",
                ),
                (
                    "list_enforce_valid",
                    f'services:\n  mega2:\n    environment:\n      - MEGA_MONOREPO__PUSH_POLICY=review\n      - MEGA_CEDAR__ENFORCEMENT=enforce\n      - MEGA_CEDAR__POLICY_PATH={policy_file}\n',
                    "",
                    True,
                    "GUARD_OK",
                ),
                (
                    "mounted_container_path",
                    (
                        "services:\n  mega2:\n    environment:\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                        "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                        f'      MEGA_CEDAR__POLICY_PATH: "{CONTAINER_POLICY}"\n'
                        "    volumes:\n"
                        f'      - "{mount}"\n'
                    ),
                    "",
                    True,
                    "GUARD_OK",
                ),
                (
                    "dollar_filename_override_roundtrip",
                    (
                        "services:\n  mega2:\n    environment:\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                        "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                        "    volumes:\n"
                        f'      - "{dollar_mount}"\n'
                    ),
                    str(dollar_state_file),
                    True,
                    "GUARD_OK",
                ),
                (
                    "state_fallback_valid",
                    "services:\n  mega2:\n    environment:\n      - MEGA_CEDAR__ENFORCEMENT=shadow\n",
                    str(state_file),
                    False,
                    "requires review",
                ),
                (
                    "shadow_optional_policy_omitted",
                    "services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_CEDAR__ENFORCEMENT: shadow\n",
                    "",
                    True,
                    "GUARD_OK",
                ),
                (
                    "shadow_nonexistent_file",
                    f'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_CEDAR__ENFORCEMENT: shadow\n      MEGA_CEDAR__POLICY_PATH: "{missing_file}"\n',
                    "",
                    False,
                    "regular file",
                ),
                (
                    "shadow_directory_path",
                    f'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_CEDAR__ENFORCEMENT: shadow\n      MEGA_CEDAR__POLICY_PATH: "{policy_dir}"\n',
                    "",
                    False,
                    "regular file",
                ),
                (
                    "shadow_trunk_conflict",
                    f'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: trunk\n      MEGA_CEDAR__ENFORCEMENT: shadow\n      MEGA_CEDAR__POLICY_PATH: "{policy_file}"\n',
                    "",
                    False,
                    "requires review",
                ),
                (
                    "second_entry_bogus_rejected",
                    f'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_CEDAR__ENFORCEMENT: shadow\n      MEGA_CEDAR__POLICY_PATH: "{policy_file}"\n  other:\n    environment:\n      - MEGA_CEDAR__ENFORCEMENT=bogus\n',
                    "",
                    False,
                    "off, shadow, or enforce",
                ),
                (
                    "list_invalid_on",
                    f'services:\n  mega2:\n    environment:\n      - MEGA_MONOREPO__PUSH_POLICY=review\n      - MEGA_CEDAR__ENFORCEMENT=on\n      - MEGA_CEDAR__POLICY_PATH={policy_file}\n',
                    "",
                    False,
                    "off, shadow, or enforce",
                ),
                (
                    "map_empty_rejected",
                    'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_CEDAR__ENFORCEMENT: ""\n',
                    "",
                    False,
                    "off, shadow, or enforce",
                ),
                (
                    "list_empty_rejected",
                    'services:\n  mega2:\n    environment:\n      - MEGA_MONOREPO__PUSH_POLICY=review\n      - MEGA_CEDAR__ENFORCEMENT=\n',
                    "",
                    False,
                    "off, shadow, or enforce",
                ),
                (
                    "map_bogus_rejected",
                    'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_CEDAR__ENFORCEMENT: bogus\n',
                    "",
                    False,
                    "off, shadow, or enforce",
                ),
                (
                    "multi_service_map_no_cross_leakage",
                    (
                        "services:\n  mega2:\n    environment:\n"
                        "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                        "  other:\n    environment:\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                    ),
                    "",
                    False,
                    "requires review",
                ),
                (
                    "multi_service_list_no_cross_leakage",
                    (
                        "services:\n  mega2:\n    environment:\n"
                        "      - MEGA_CEDAR__ENFORCEMENT=shadow\n"
                        "      - MEGA_MONOREPO__PUSH_POLICY=trunk\n"
                        "  other:\n    environment:\n"
                        "      - MEGA_MONOREPO__PUSH_POLICY=review\n"
                    ),
                    "",
                    False,
                    "requires review",
                ),
                (
                    "multi_service_mega2_review_other_trunk_ok",
                    (
                        "services:\n  mega2:\n    environment:\n"
                        "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                        "  other:\n    environment:\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                    ),
                    "",
                    True,
                    "GUARD_OK",
                ),
                (
                    "inline_map_invalid_rejected",
                    'services:\n  mega2:\n    environment: {MEGA_CEDAR__ENFORCEMENT: "invalid"}\n',
                    "",
                    False,
                    "off, shadow, or enforce",
                ),
                (
                    "inline_map_shadow_trunk_rejected",
                    'services:\n  mega2:\n    environment: {MEGA_CEDAR__ENFORCEMENT: "shadow", MEGA_MONOREPO__PUSH_POLICY: "trunk"}\n',
                    "",
                    False,
                    "requires review",
                ),
                (
                    "review_with_push_auth_none_rejected",
                    "services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_GIT__PUSH_AUTH: none\n",
                    "",
                    False,
                    "push_auth",
                ),
                (
                    "shadow_review_with_push_auth_none_rejected",
                    "services:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: shadow\n      MEGA_MONOREPO__PUSH_POLICY: review\n      MEGA_GIT__PUSH_AUTH: none\n",
                    "",
                    False,
                    "push_auth",
                ),
            )
            script = 'source "$1"; dl08_cedar_install_guard "$2" "$3" && echo GUARD_OK'
            for name, content, st_arg, accepted, needle in cases:
                with self.subTest(name=name):
                    compose_file = root / f"compose-{name}.yml"
                    compose_file.write_text(content, encoding="utf-8")
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(compose_file), st_arg],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if accepted:
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        self.assertIn(needle, proc.stdout)
                    else:
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertIn(needle, proc.stdout + proc.stderr)

            # Merged base + override fragments must validate the combined effective environment.
            base_shadow = root / "merged-base-shadow.yml"
            base_shadow.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: \"shadow\"\n      MEGA_MONOREPO__PUSH_POLICY: \"review\"\n",
                encoding="utf-8",
            )
            ovr_trunk = root / "merged-ovr-trunk.yml"
            ovr_trunk.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: \"trunk\"\n",
                encoding="utf-8",
            )
            merged_script = 'source "$1"; dl08_cedar_install_guard "$2" "" "$3" && echo GUARD_OK'
            merged_bad = subprocess.run(
                ["bash", "-c", merged_script, "bash", str(DEPLOY), str(base_shadow), str(ovr_trunk)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(merged_bad.returncode, 0)
            self.assertIn("requires review", merged_bad.stdout + merged_bad.stderr)

            # Storage-only base + review override (even with null push_auth) must be rejected.
            ovr_review_null = root / "merged-ovr-review-null.yml"
            ovr_review_null.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: \"review\"\n      MEGA_GIT__PUSH_AUTH: null\n",
                encoding="utf-8",
            )
            sto_merged_bad = subprocess.run(
                [
                    "bash",
                    "-c",
                    merged_script,
                    "bash",
                    str(DEPLOY),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ovr_review_null),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(sto_merged_bad.returncode, 0)
            self.assertIn("push_auth", sto_merged_bad.stdout + sto_merged_bad.stderr)

            # Custom Compose omitting MEGA_MONOREPO__PUSH_POLICY succeeds when an actual override supplies review.
            custom_shadow_only = root / "custom-shadow-only.yml"
            custom_shadow_only.write_text(
                "services:\n  mega2:\n    environment:\n      - MEGA_CEDAR__ENFORCEMENT=shadow\n",
                encoding="utf-8",
            )
            ovr_review = root / "merged-ovr-review.yml"
            ovr_review.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: \"review\"\n",
                encoding="utf-8",
            )
            merged_with_state_script = 'source "$1"; dl08_cedar_install_guard "$2" "$3" "$4" && echo GUARD_OK'
            merged_ok = subprocess.run(
                [
                    "bash",
                    "-c",
                    merged_with_state_script,
                    "bash",
                    str(DEPLOY),
                    str(custom_shadow_only),
                    str(state_file),
                    str(ovr_review),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(merged_ok.returncode, 0, merged_ok.stderr)
            self.assertIn("GUARD_OK", merged_ok.stdout)

    def test_dl08_wizard_commit_failure_is_surfaced(self):
        wizard = (ROOT / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
        self.assertIn('commit-traces-identity "$TMP_DIR/dlwb-state.json"', wizard)
        self.assertNotIn(
            'commit-traces-identity "$TMP_DIR/dlwb-state.json" >/dev/null 2>&1 || true',
            wizard,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _deploy_dir = _isolated_env(root)
            missing = root / "missing-state.json"
            script = 'source "$1"; dl06_run_compose_gen commit-traces-identity "$2"'
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(missing)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertTrue(proc.stderr.strip() or proc.stdout.strip())

    def test_dl08_images_only_dlwb_prepare_override_emits_traces_and_cedar_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            fixed_uuid = "11111111-2222-4333-8444-555555555555"
            script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe '
                '--set traces.enabled=true --set traces.scope=team-alpha '
                f'--set traces.server_id={fixed_uuid} --set cedar.enforcement=shadow && '
                'cat "$DLWB_OVERRIDE_FILE"'
            )
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(deploy_dir)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout
            self.assertIn('MEGA_TRACES__ENABLED: "true"', out)
            self.assertIn(f'MEGA_TRACES__SERVER_ID: "{fixed_uuid}"', out)
            self.assertIn('MEGA_TRACES__SCOPE: "team-alpha"', out)
            self.assertIn('MEGA_CEDAR__ENFORCEMENT: "shadow"', out)
            self.assertIn('MEGA_MONOREPO__PUSH_POLICY: "review"', out)

    def test_dl08_wizard_guard_wiring_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            # 1) prepare_deployment enforces dl08_cedar_install_guard on base compose.
            bad_compose = root / "bad-compose.yml"
            bad_compose.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: \"\"\n",
                encoding="utf-8",
            )
            prep_script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; '
                'HOST_OS=linux; prepare_deployment "$2"'
            )
            prep_proc = subprocess.run(
                ["bash", "-c", prep_script, "bash", str(DEPLOY), str(bad_compose)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(prep_proc.returncode, 0)
            self.assertIn("off, shadow, or enforce", prep_proc.stdout + prep_proc.stderr)

            # 1b) prepare_deployment accepts shadow/enforce with MEGA_MONOREPO__PUSH_POLICY=review
            #     and rejects shadow + trunk with 'requires review'.
            for mode in ("shadow", "enforce"):
                with self.subTest(prepare_deployment_accept=mode):
                    good_compose = root / f"good-{mode}-compose.yml"
                    good_compose.write_text(
                        "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                        f"      MEGA_CEDAR__ENFORCEMENT: \"{mode}\"\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: \"review\"\n",
                        encoding="utf-8",
                    )
                    accept_script = (
                        'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; '
                        'load_rendered_config() { echo "REACHED_LOAD_RENDERED_CONFIG"; exit 0; }; '
                        'HOST_OS=linux; prepare_deployment "$2"'
                    )
                    accept_proc = subprocess.run(
                        ["bash", "-c", accept_script, "bash", str(DEPLOY), str(good_compose)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(accept_proc.returncode, 0, accept_proc.stdout + accept_proc.stderr)
                    self.assertIn("REACHED_LOAD_RENDERED_CONFIG", accept_proc.stdout)

            # 1c) Base-only prepare_deployment defers shadow + trunk until merged check,
            #     while merged dl08_cedar_install_guard still rejects final shadow + trunk with 'requires review'.
            trunk_compose = root / "bad-shadow-trunk-compose.yml"
            trunk_compose.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                "      MEGA_CEDAR__ENFORCEMENT: \"shadow\"\n"
                "      MEGA_MONOREPO__PUSH_POLICY: \"trunk\"\n",
                encoding="utf-8",
            )
            trunk_prep_script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; '
                'load_rendered_config() { echo "REACHED_LOAD_RENDERED_CONFIG"; exit 0; }; '
                'HOST_OS=linux; prepare_deployment "$2"'
            )
            trunk_prep_proc = subprocess.run(
                ["bash", "-c", trunk_prep_script, "bash", str(DEPLOY), str(trunk_compose)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(trunk_prep_proc.returncode, 0, trunk_prep_proc.stdout + trunk_prep_proc.stderr)
            self.assertIn("REACHED_LOAD_RENDERED_CONFIG", trunk_prep_proc.stdout)

            trunk_merged_proc = subprocess.run(
                ["bash", "-c", 'set -euo pipefail; source "$1"; dl08_cedar_install_guard "$2" ""', "bash", str(DEPLOY), str(trunk_compose)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(trunk_merged_proc.returncode, 0)
            self.assertIn("requires review", trunk_merged_proc.stdout + trunk_merged_proc.stderr)

            # 2) apply_stack fails closed via dl08_cedar_install_guard when override has invalid Cedar/push_policy.
            script = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; GATEWAY_DIR="$2/secrets/mega2"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$3"; COMPOSE_DIR="$4"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'dlwb_prepare_override() { '
                '  cat >"$TMP_DIR/dlwb-override.yml" <<\'Y\'\nservices:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: "shadow"\n      MEGA_MONOREPO__PUSH_POLICY: "trunk"\nY\n'
                '  DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; '
                '  printf \'%s\\n\' \'{"values":{"monorepo.push_policy":"trunk","images.pull_policy":"never"}}\' >"$TMP_DIR/dlwb-state.json"; '
                '}; '
                'run_builder() { echo "unchanged"; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            apply_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    script,
                    "bash",
                    str(DEPLOY),
                    str(deploy_dir),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(apply_proc.returncode, 0)
            self.assertIn("requires review", apply_proc.stdout + apply_proc.stderr)

    def test_dl08_wizard_concurrent_uuid_adoption_and_commit_failure_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            winner_uuid = "22222222-3333-4444-8555-666666666666"
            auth_dir = deploy_dir / "secrets" / "mega2"
            auth_dir.mkdir(parents=True, mode=0o700)

            # (a) Concurrent writer commits winner_uuid (B) after state-from-env produced provisional (A):
            # apply_stack must adopt B in deploy-state.json, dlwb-override.yml, and deploy-local.compose.yml.
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_cfg = {
                "services": {
                    "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                    "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                    "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                    "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                    "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                }
            }
            (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
            docker_sh = fake_bin / "docker"
            docker_sh.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [[ \"${1:-}\" == compose ]]; then\n"
                "  shift\n"
                "  files=()\n"
                "  while [[ $# -gt 0 ]]; do\n"
                "    case \"$1\" in\n"
                "      -f) files+=(\"$2\"); shift 2 ;;\n"
                "      -p) shift 2 ;;\n"
                "      config)\n"
                "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                f"        python3 -I -B -c 'import copy,json,re,sys; base=json.load(open(sys.argv[1])); "
                "txt=\"\\n\".join(open(f,encoding=\"utf-8\").read() for f in sys.argv[2:] if \"dlwb-override\" in f); "
                "m=re.search(r\"MEGA_TRACES__SERVER_ID:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                "base[\"services\"][\"mega2\"][\"environment\"][\"MEGA_TRACES__SERVER_ID\"]=m.group(1) if m else \"\"; "
                "print(json.dumps(base))' "
                f"{str(fake_bin / 'base.json')!r} \"${{files[@]}}\"; exit 0 ;;\n"
                "      up) exit 0 ;;\n"
                "      *) shift ;;\n"
                "    esac\n"
                "  done\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            docker_sh.chmod(0o755)
            curl_sh = fake_bin / "curl"
            curl_sh.write_text('#!/usr/bin/env bash\nprintf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n', encoding="utf-8")
            curl_sh.chmod(0o755)

            race_env = dict(env)
            race_env["PATH"] = str(fake_bin) + os.pathsep + race_env["PATH"]
            race_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            script_a = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'run_builder() { echo "unchanged"; }; '
                'dl_credentials() { '
                '  case "${1:-}" in '
                '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                '    stage-candidate) '
                '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                '  esac; '
                '}; '
                'dl06_stamp_scope_labels() { :; }; '
                'dl06_verify_final_labels() { :; }; '
                'dl06_validate_scope_evidence() { :; }; '
                'run_py() { :; }; '
                'dl06_write_scope_evidence() { :; }; '
                'prepare_host_volume_dirs() { :; }; '
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                '    python3 -I -B -c "import json,pathlib,sys; p=pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True,exist_ok=True); p.write_text(json.dumps({\\"schema_version\\":1,\\"values\\":{\\"traces.enabled\\":True,\\"traces.server_id\\":sys.argv[2]}})+\\"\\\\n\\")" "$DEPLOY_DIR/deploy-state.json" "$WINNER_UUID"; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            race_env["WINNER_UUID"] = winner_uuid
            proc_a = subprocess.run(
                [
                    "bash",
                    "-c",
                    script_a,
                    "bash",
                    str(DEPLOY),
                    str(deploy_dir),
                    str(auth_dir),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                ],
                env=race_env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(proc_a.returncode, 0, proc_a.stdout + proc_a.stderr)
            saved_after = json.loads((deploy_dir / "deploy-state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_after["values"]["traces.server_id"], winner_uuid)
            published_dlwb = (auth_dir / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn(f'MEGA_TRACES__SERVER_ID: "{winner_uuid}"', published_dlwb)
            published_ovr = (auth_dir / "deploy-local.compose.yml").read_text(encoding="utf-8")
            self.assertIn(winner_uuid, published_ovr)

            # (b) commit-traces-identity failure must keep dl07 rollback armed and NOT mark publication committed.
            prior_dlwb = auth_dir / "dlwb-override.yml"
            prior_dlwb_text = "# prior-dlwb\n"
            prior_dlwb.write_text(prior_dlwb_text, encoding="utf-8")
            prior_dlwb.chmod(0o600)
            flag_file = root / "commit-flags.txt"
            script_b = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'run_builder() { echo "unchanged"; }; '
                'dl_credentials() { '
                '  case "${1:-}" in '
                '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                '    stage-candidate) '
                '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                '  esac; '
                '}; '
                'dl06_stamp_scope_labels() { :; }; '
                'dl06_verify_final_labels() { :; }; '
                'dl06_validate_scope_evidence() { :; }; '
                'run_py() { :; }; '
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                f'    printf "COMMITTED_FLAG=%s ARMED_FLAG=%s\\n" "${{DL07_PUBLICATION_COMMITTED:-unset}}" "${{DL07_BACKUP_ARMED:-unset}}" > {str(flag_file)!r}; '
                '    return 2; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc_b = subprocess.run(
                [
                    "bash",
                    "-c",
                    script_b,
                    "bash",
                    str(DEPLOY),
                    str(deploy_dir),
                    str(auth_dir),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                ],
                env=race_env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertNotEqual(proc_b.returncode, 0)
            self.assertIn("rolled back published files", proc_b.stderr)
            self.assertEqual(flag_file.read_text(encoding="utf-8").strip(), "COMMITTED_FLAG=0 ARMED_FLAG=1")
            self.assertEqual(prior_dlwb.read_text(encoding="utf-8"), prior_dlwb_text)

            # (c) Concurrent identical-value CLI adoption during Wizard A stage-candidate:
            # Wizard A writes provisional UUID U (gen 1) -> pauses at stage-candidate ->
            # CLI B runs `--set traces.enabled=true` (merged == existing, advances gen -> 2, rc=0) ->
            # stage-candidate returns 1 -> Wizard A refuses to unlink deploy-state.json (CLI B + U survive).
            case_c_root = root / "case-c-interleave"
            case_c_root.mkdir()
            env_c, deploy_c = _isolated_env(case_c_root)
            env_c["PATH"] = str(fake_bin) + os.pathsep + env_c["PATH"]
            env_c["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            auth_c = deploy_c / "secrets" / "mega2"
            auth_c.mkdir(parents=True, mode=0o700)
            stage_entered = case_c_root / "stage_entered.flag"
            stage_resume = case_c_root / "stage_resume.flag"
            script_c = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'run_builder() { echo "unchanged"; }; '
                'dl_credentials() { '
                '  case "${1:-}" in '
                '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                f'    stage-candidate) touch {str(stage_entered)!r}; while [[ ! -e {str(stage_resume)!r} ]]; do sleep 0.02; done; return 1 ;; '
                '  esac; '
                '}; '
                'dl06_stamp_scope_labels() { :; }; '
                'dl06_verify_final_labels() { :; }; '
                'dl06_validate_scope_evidence() { :; }; '
                'run_py() { :; }; '
                'dl06_write_scope_evidence() { :; }; '
                'prepare_host_volume_dirs() { :; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc_c = subprocess.Popen(
                [
                    "bash",
                    "-c",
                    script_c,
                    "bash",
                    str(DEPLOY),
                    str(deploy_c),
                    str(auth_c),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                ],
                env=env_c,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 240
                while not stage_entered.exists():
                    self.assertLess(time.monotonic(), deadline)
                    self.assertIsNone(proc_c.poll())
                    time.sleep(0.02)

                state_c_path = deploy_c / "deploy-state.json"
                gen_c_path = deploy_c / ".dl08-traces-gen"
                self.assertTrue(state_c_path.is_file())
                self.assertTrue(gen_c_path.is_file())
                self.assertEqual(stat.S_IMODE(gen_c_path.stat().st_mode), 0o600)
                self.assertEqual(gen_c_path.read_text(encoding="utf-8").strip(), "1")
                prov_doc = json.loads(state_c_path.read_text(encoding="utf-8"))
                self.assertEqual(set(prov_doc.keys()), {"schema_version", "values"})
                provisional_u = prov_doc["values"]["traces.server_id"]
                self.assertTrue(UUID(provisional_u).int)
                self.assertIs(prov_doc["values"]["traces.enabled"], True)

                cli_b = subprocess.run(
                    ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                    env=env_c,
                    capture_output=True,
                    text=True,
                    timeout=300,
                )
                self.assertEqual(cli_b.returncode, 0, cli_b.stdout + cli_b.stderr)
                self.assertEqual(gen_c_path.read_text(encoding="utf-8").strip(), "2")
                self.assertEqual(stat.S_IMODE(gen_c_path.stat().st_mode), 0o600)

                stage_resume.write_text("go", encoding="utf-8")
                c_out, c_err = proc_c.communicate(timeout=300)
                self.assertNotEqual(proc_c.returncode, 0)
                self.assertIn("Credential preflight or candidate validation failed", c_out + c_err)

                self.assertTrue(state_c_path.is_file())
                surviving_doc = json.loads(state_c_path.read_text(encoding="utf-8"))
                self.assertEqual(set(surviving_doc.keys()), {"schema_version", "values"})
                self.assertIs(surviving_doc["values"]["traces.enabled"], True)
                self.assertEqual(surviving_doc["values"]["traces.server_id"], provisional_u)
                self.assertEqual(gen_c_path.read_text(encoding="utf-8").strip(), "2")
            finally:
                if proc_c.poll() is None:
                    stage_resume.write_text("go", encoding="utf-8")
                    proc_c.kill()
                    proc_c.wait(timeout=10)

            # (d) Without concurrent writer, stage-candidate failure genuinely unlinks newly created state AND .dl08-traces-gen.
            case_d_root = root / "case-d-clean-unlink"
            case_d_root.mkdir()
            env_d, deploy_d = _isolated_env(case_d_root)
            env_d["PATH"] = str(fake_bin) + os.pathsep + env_d["PATH"]
            env_d["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            auth_d = deploy_d / "secrets" / "mega2"
            auth_d.mkdir(parents=True, mode=0o700)
            script_d = script_c.replace(
                f"touch {str(stage_entered)!r}; while [[ ! -e {str(stage_resume)!r} ]]; do sleep 0.02; done; return 1",
                "return 1",
            )
            proc_d = subprocess.run(
                [
                    "bash",
                    "-c",
                    script_d,
                    "bash",
                    str(DEPLOY),
                    str(deploy_d),
                    str(auth_d),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                ],
                env=env_d,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertNotEqual(proc_d.returncode, 0)
            self.assertFalse((deploy_d / "deploy-state.json").exists())
            self.assertFalse((deploy_d / ".dl08-traces-gen").exists())

            # (e) Concurrent identical-value direct save_state during Wizard A stage-candidate
            # advances .dl08-traces-gen -> 2 so rollback does not delete the later direct save.
            case_e_root = root / "case-e-direct-save-interleave"
            case_e_root.mkdir()
            env_e, deploy_e = _isolated_env(case_e_root)
            env_e["PATH"] = str(fake_bin) + os.pathsep + env_e["PATH"]
            env_e["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            auth_e = deploy_e / "secrets" / "mega2"
            auth_e.mkdir(parents=True, mode=0o700)
            stage_entered_e = case_e_root / "stage_entered_e.flag"
            stage_resume_e = case_e_root / "stage_resume_e.flag"
            script_e = script_c.replace(
                str(stage_entered),
                str(stage_entered_e),
            ).replace(
                str(stage_resume),
                str(stage_resume_e),
            )
            proc_e = subprocess.Popen(
                [
                    "bash",
                    "-c",
                    script_e,
                    "bash",
                    str(DEPLOY),
                    str(deploy_e),
                    str(auth_e),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                ],
                env=env_e,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 240
                while not stage_entered_e.exists():
                    self.assertLess(time.monotonic(), deadline)
                    self.assertIsNone(proc_e.poll())
                    time.sleep(0.02)

                state_e_path = deploy_e / "deploy-state.json"
                gen_e_path = deploy_e / ".dl08-traces-gen"
                self.assertTrue(state_e_path.is_file())
                self.assertTrue(gen_e_path.is_file())
                self.assertEqual(gen_e_path.read_text(encoding="utf-8").strip(), "1")
                prov_e_doc = json.loads(state_e_path.read_text(encoding="utf-8"))
                provisional_e_u = prov_e_doc["values"]["traces.server_id"]
                self.assertTrue(UUID(provisional_e_u).int)
                self.assertIs(prov_e_doc["values"]["traces.enabled"], True)

                schema.save_state(
                    schema.load_state(saved_path=state_e_path, environ=env_e),
                    state_e_path,
                    environ=env_e,
                )
                self.assertEqual(gen_e_path.read_text(encoding="utf-8").strip(), "2")
                self.assertEqual(stat.S_IMODE(gen_e_path.stat().st_mode), 0o600)

                stage_resume_e.write_text("go", encoding="utf-8")
                e_out, e_err = proc_e.communicate(timeout=300)
                self.assertNotEqual(proc_e.returncode, 0)
                self.assertIn("Credential preflight or candidate validation failed", e_out + e_err)

                self.assertTrue(state_e_path.is_file())
                surviving_e_doc = json.loads(state_e_path.read_text(encoding="utf-8"))
                self.assertEqual(set(surviving_e_doc.keys()), {"schema_version", "values"})
                self.assertIs(surviving_e_doc["values"]["traces.enabled"], True)
                self.assertEqual(surviving_e_doc["values"]["traces.server_id"], provisional_e_u)
                self.assertEqual(gen_e_path.read_text(encoding="utf-8").strip(), "2")
            finally:
                if proc_e.poll() is None:
                    stage_resume_e.write_text("go", encoding="utf-8")
                    proc_e.kill()
                    proc_e.wait(timeout=10)

    def test_dl08_concurrent_scope_update_preserves_newer_server_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            old_id = "11111111-1111-4111-8111-111111111111"
            new_id = "22222222-2222-4222-8222-222222222222"
            seed = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true", "--set", f"traces.server_id={old_id}"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(seed.returncode, 0, seed.stderr)
            state_path = deploy_dir / "deploy-state.json"
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["values"]["traces.server_id"], old_id)

            loaded_flag = root / "writer_a_loaded.flag"
            resume_flag = root / "writer_a_resume.flag"
            writer_a_code = (
                "import sys, time\n"
                f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                "from pathlib import Path\n"
                "from deploy_local.py import app, options_schema as schema\n"
                "orig = schema.dl08_persist_traces_identity\n"
                f"loaded_flag = Path({str(loaded_flag)!r})\n"
                f"resume_flag = Path({str(resume_flag)!r})\n"
                "def paused_persist(*a, **kw):\n"
                "    loaded_flag.write_text('loaded', encoding='utf-8')\n"
                "    deadline = time.monotonic() + 30\n"
                "    while not resume_flag.exists():\n"
                "        assert time.monotonic() < deadline\n"
                "        time.sleep(0.02)\n"
                "    return orig(*a, **kw)\n"
                "schema.dl08_persist_traces_identity = paused_persist\n"
                "rc = app.main(['cli', '--set', 'traces.scope=east'])\n"
                "assert rc == 0, rc\n"
            )
            proc_a = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", writer_a_code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                import time
                deadline = time.monotonic() + 30
                while not loaded_flag.exists():
                    self.assertLess(time.monotonic(), deadline)
                    self.assertIsNone(proc_a.poll())
                    time.sleep(0.02)

                proc_b = subprocess.run(
                    ["bash", str(DEPLOY), "--set", f"traces.server_id={new_id}"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(proc_b.returncode, 0, proc_b.stderr)
                resume_flag.write_text("go", encoding="utf-8")
                out_a, err_a = proc_a.communicate(timeout=120)
                self.assertEqual(proc_a.returncode, 0, out_a + err_a)
            finally:
                if proc_a.poll() is None:
                    proc_a.kill()
                    proc_a.wait()

            final_doc = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(final_doc["values"]["traces.enabled"], True)
            self.assertEqual(final_doc["values"]["traces.scope"], "east")
            self.assertEqual(final_doc["values"]["traces.server_id"], new_id)

    def test_dl08_wizard_failed_tuple_read_and_publish_override_traces_check(self):
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            winner_uuid = "22222222-3333-4444-8555-666666666666"
            other_uuid = "11111111-2222-4333-8444-555555555555"

            def _setup_wizard_case(name, wrapper_snippet):
                case_root = root / name
                case_root.mkdir()
                env, deploy_dir = _isolated_env(case_root)
                auth_dir = deploy_dir / "secrets" / "mega2"
                auth_dir.mkdir(parents=True, mode=0o700)
                fake_bin = case_root / "fake-bin"
                fake_bin.mkdir()
                base_cfg = {
                    "services": {
                        "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                        "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                        "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                        "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                        "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                    }
                }
                (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
                docker_sh = fake_bin / "docker"
                docker_sh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    "if [[ \"${1:-}\" == compose ]]; then\n"
                    "  shift\n"
                    "  files=()\n"
                    "  while [[ $# -gt 0 ]]; do\n"
                    "    case \"$1\" in\n"
                    "      -f) files+=(\"$2\"); shift 2 ;;\n"
                    "      -p) shift 2 ;;\n"
                    "      config)\n"
                    "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                    f"        python3 -I -B -c 'import json,re,sys; base=json.load(open(sys.argv[1])); "
                    "txt=\"\\n\".join(open(f,encoding=\"utf-8\").read() for f in sys.argv[2:] if \"dlwb-override\" in f); "
                    "m=re.search(r\"MEGA_TRACES__SERVER_ID:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "base[\"services\"][\"mega2\"][\"environment\"][\"MEGA_TRACES__SERVER_ID\"]=m.group(1) if m else \"\"; "
                    "print(json.dumps(base))' "
                    f"{str(fake_bin / 'base.json')!r} \"${{files[@]}}\"; exit 0 ;;\n"
                    "      up) exit 0 ;;\n"
                    "      *) shift ;;\n"
                    "    esac\n"
                    "  done\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                docker_sh.chmod(0o755)
                curl_sh = fake_bin / "curl"
                curl_sh.write_text('#!/usr/bin/env bash\nprintf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n', encoding="utf-8")
                curl_sh.chmod(0o755)
                run_env = dict(env)
                run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
                run_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
                run_env["WINNER_UUID"] = winner_uuid
                script = (
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                    'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                    'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                    'run_builder() { echo "unchanged"; }; '
                    'dl_credentials() { '
                    '  case "${1:-}" in '
                    '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                    '    stage-candidate) '
                    '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                    '  esac; '
                    '}; '
                    'dl06_stamp_scope_labels() { :; }; '
                    'dl06_verify_final_labels() { :; }; '
                    'dl06_validate_scope_evidence() { :; }; '
                    'run_py() { :; }; '
                    'dl06_write_scope_evidence() { :; }; '
                    'prepare_host_volume_dirs() { :; }; '
                    'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                    'dl06_run_compose_gen() { '
                    '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                    '    python3 -I -B -c "import json,pathlib,sys; p=pathlib.Path(sys.argv[1]); p.parent.mkdir(parents=True,exist_ok=True); p.write_text(json.dumps({\\"schema_version\\":1,\\"values\\":{\\"traces.enabled\\":True,\\"traces.server_id\\":sys.argv[2]}})+\\"\\\\n\\")" "$DEPLOY_DIR/deploy-state.json" "$WINNER_UUID"; '
                    '  fi; '
                    '  orig_dl06_run_compose_gen "$@"; '
                    '}; '
                    f'{wrapper_snippet} '
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )
                proc = subprocess.run(
                    ["bash", "-c", script, "bash", str(DEPLOY), str(deploy_dir), str(auth_dir), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                    env=run_env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                return proc, deploy_dir, auth_dir

            # (1) Codex P1 reproduction: failing tuple read on pre-commit or post-commit must fail closed
            #     instead of comparing two empty strings equal and omitting re-render.
            always_fail_wrapper = (
                'eval "$(declare -f run_python_code | sed \'1s/run_python_code/orig_run_python_code/\')"; '
                'run_python_code() { '
                '  if [[ "${1:-}" == *\'print(json.dumps([bool(v.get("traces.enabled"))\'* ]]; then '
                '    return 1; '
                '  fi; '
                '  orig_run_python_code "$@"; '
                '};'
            )
            proc_fail_pre, dep_pre, auth_pre = _setup_wizard_case("tuple-fail-pre", always_fail_wrapper)
            self.assertNotEqual(proc_fail_pre.returncode, 0, proc_fail_pre.stdout + proc_fail_pre.stderr)
            self.assertIn("Could not read prepared Traces state tuple", proc_fail_pre.stderr)
            self.assertFalse((dep_pre / "deploy-state.json").exists())
            self.assertFalse((auth_pre / "dlwb-override.yml").exists())

            count_file = root / "tuple_count.txt"
            fail_second_wrapper = (
                'eval "$(declare -f run_python_code | sed \'1s/run_python_code/orig_run_python_code/\')"; '
                'run_python_code() { '
                '  if [[ "${1:-}" == *\'print(json.dumps([bool(v.get("traces.enabled"))\'* ]]; then '
                f'    if [[ -f {str(count_file)!r} ]]; then return 1; fi; '
                f'    printf "1\\n" > {str(count_file)!r}; '
                '  fi; '
                '  orig_run_python_code "$@"; '
                '};'
            )
            proc_fail_post, dep_post, auth_post = _setup_wizard_case("tuple-fail-post", fail_second_wrapper)
            self.assertNotEqual(proc_fail_post.returncode, 0, proc_fail_post.stdout + proc_fail_post.stderr)
            self.assertIn("Could not read committed Traces state tuple", proc_fail_post.stderr)
            self.assertFalse((auth_post / "dlwb-override.yml").exists())
            self.assertEqual(json.loads((dep_post / "deploy-state.json").read_text(encoding="utf-8"))["values"]["traces.server_id"], winner_uuid)

            # (2) Direct dl08-publish-override under-lock verification rejects mismatched UUID, scope, or enabled flag.
            pub_root = root / "direct-publish-traces-verify"
            pub_root.mkdir()
            pub_state_path = pub_root / "deploy" / "deploy-state.json"
            pub_state_path.parent.mkdir(parents=True)
            committed_bytes = (
                json.dumps(
                    {
                        "schema_version": 1,
                        "values": {
                            "traces.enabled": True,
                            "traces.server_id": winner_uuid,
                            "traces.scope": "team$1",
                        },
                    }
                ).encode("utf-8")
                + b"\n"
            )
            pub_state_path.write_bytes(committed_bytes)
            committed_sha = hashlib.sha256(committed_bytes).hexdigest()

            bad_id_src = pub_root / "bad-id.yml"
            bad_id_src.write_text(
                f'services:\n  mega2:\n    environment:\n      MEGA_TRACES__ENABLED: "true"\n      MEGA_TRACES__SERVER_ID: "{other_uuid}"\n      MEGA_TRACES__SCOPE: "team$$1"\n',
                encoding="utf-8",
            )
            pub_dst = pub_root / "out" / "dlwb-override.yml"
            with self.assertRaises(schema.ConfigError) as bad_id_ctx:
                compose_gen._cli(["dl08-publish-override", str(pub_state_path), "1", committed_sha, str(bad_id_src), str(pub_dst)])
            self.assertEqual(bad_id_ctx.exception.code, "TRACES_OVERRIDE_MISMATCH")
            self.assertFalse(pub_dst.exists())

            bad_scope_src = pub_root / "bad-scope.yml"
            bad_scope_src.write_text(
                f'services:\n  mega2:\n    environment:\n      MEGA_TRACES__ENABLED: "true"\n      MEGA_TRACES__SERVER_ID: "{winner_uuid}"\n      MEGA_TRACES__SCOPE: "wrong"\n',
                encoding="utf-8",
            )
            with self.assertRaises(schema.ConfigError) as bad_scope_ctx:
                compose_gen._cli(["dl08-publish-override", str(pub_state_path), "1", committed_sha, str(bad_scope_src), str(pub_dst)])
            self.assertEqual(bad_scope_ctx.exception.code, "TRACES_OVERRIDE_MISMATCH")
            self.assertFalse(pub_dst.exists())

            good_src = pub_root / "good.yml"
            good_src.write_text(
                f'services:\n  mega2:\n    environment:\n      MEGA_TRACES__ENABLED: "true"\n      MEGA_TRACES__SERVER_ID: "{winner_uuid}"\n      MEGA_TRACES__SCOPE: "team$$1"\n',
                encoding="utf-8",
            )
            good_out = _Stream()
            with mock.patch.object(sys, "stdout", good_out):
                rc_good = compose_gen._cli(["dl08-publish-override", str(pub_state_path), "1", committed_sha, str(good_src), str(pub_dst)])
            self.assertEqual(rc_good, 0)
            self.assertEqual(good_out.text.strip(), "PUBLISHED")
            self.assertEqual(pub_dst.read_bytes(), good_src.read_bytes())

            disabled_bytes = json.dumps({"schema_version": 1, "values": {"traces.enabled": False}}).encode("utf-8") + b"\n"
            pub_state_path.write_bytes(disabled_bytes)
            disabled_sha = hashlib.sha256(disabled_bytes).hexdigest()
            pub_dst_dis = pub_root / "out" / "dlwb-override-dis.yml"
            with self.assertRaises(schema.ConfigError) as dis_ctx:
                compose_gen._cli(["dl08-publish-override", str(pub_state_path), "1", disabled_sha, str(good_src), str(pub_dst_dis)])
            self.assertEqual(dis_ctx.exception.code, "TRACES_OVERRIDE_MISMATCH")
            self.assertFalse(pub_dst_dis.exists())

    def test_dl08_direct_save_state_preserves_committed_rotation_over_stale_scope_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deploy-state.json"
            old = "11111111-1111-4111-8111-111111111111"
            new = "22222222-2222-4222-8222-222222222222"
            explicit_new = "33333333-3333-4333-8333-333333333333"
            schema.save_state(
                schema.load_state(environ={}, cli_values={"traces.enabled": True, "traces.server_id": old}),
                p,
                environ={},
            )
            a = schema.load_state(saved_path=p, environ={}, cli_values={"traces.scope": "east"})
            b = schema.load_state(saved_path=p, environ={}, cli_values={"traces.server_id": new})
            schema.save_state(b, p, environ={})
            schema.save_state(a, p, environ={})
            saved = schema.read_saved_values(p, environ={})
            self.assertEqual(saved["traces.server_id"], new)
            self.assertEqual(saved["traces.scope"], "east")
            self.assertEqual(a["values"]["traces.server_id"], new)

            c = schema.load_state(saved_path=p, environ={}, cli_values={"traces.server_id": explicit_new})
            schema.save_state(c, p, environ={})
            self.assertEqual(schema.read_saved_values(p, environ={})["traces.server_id"], explicit_new)

            # Same-ID interleaving: stale scope-only save must not re-enable Traces after a committed disable.
            p_same = Path(tmp) / "same-id" / "deploy-state.json"
            schema.save_state(
                schema.load_state(
                    environ={},
                    cli_values={"traces.enabled": True, "traces.server_id": old},
                ),
                p_same,
                environ={},
            )
            a_same = schema.load_state(saved_path=p_same, environ={}, cli_values={"traces.scope": "east"})
            b_same = schema.load_state(saved_path=p_same, environ={}, cli_values={"traces.enabled": False})
            schema.save_state(b_same, p_same, environ={})
            self.assertIs(schema.read_saved_values(p_same, environ={})["traces.enabled"], False)
            schema.save_state(a_same, p_same, environ={})
            saved_same = schema.read_saved_values(p_same, environ={})
            self.assertEqual(saved_same["traces.scope"], "east")
            self.assertIs(saved_same["traces.enabled"], False)
            self.assertIs(a_same["values"]["traces.enabled"], False)
            next_render = _render(schema.load_state(saved_path=p_same, environ={}))
            self.assertNotIn("MEGA_TRACES__ENABLED", next_render)

            # Concurrent --unset traces.enabled (or unset_saved_values) is also preserved on stale scope save,
            # while direct explicit disable and unset_saved_values keep working.
            p_unset = Path(tmp) / "same-id-unset" / "deploy-state.json"
            schema.save_state(
                schema.load_state(
                    environ={},
                    cli_values={"traces.enabled": True, "traces.server_id": old},
                ),
                p_unset,
                environ={},
            )
            a_unset = schema.load_state(saved_path=p_unset, environ={}, cli_values={"traces.scope": "east"})
            config_loader.unset_saved_values(p_unset, ["traces.enabled"], environ={})
            self.assertNotIn("traces.enabled", schema.read_saved_values(p_unset, environ={}))
            schema.save_state(a_unset, p_unset, environ={})
            saved_unset = schema.read_saved_values(p_unset, environ={})
            self.assertEqual(saved_unset["traces.scope"], "east")
            self.assertNotIn("traces.enabled", saved_unset)
            self.assertNotIn("MEGA_TRACES__ENABLED", _render(schema.load_state(saved_path=p_unset, environ={})))

            # Codex P1 regression: stale scope-only save must preserve concurrent first traces.enabled=True + UUID,
            # while explicit reset/unset and explicit disable still take effect.
            for idx, seed_empty_file in enumerate((True, False)):
                with self.subTest(first_enable_race=seed_empty_file):
                    p_first = Path(tmp) / f"first-enable-{idx}" / "deploy-state.json"
                    if seed_empty_file:
                        schema.save_state(schema.load_state(environ={}), p_first, environ={})
                        a_first = schema.load_state(saved_path=p_first, environ={}, cli_values={"traces.scope": "east"})
                        b_first = schema.load_state(saved_path=p_first, environ={}, cli_values={"traces.enabled": True})
                    else:
                        a_first = schema.load_state(environ={}, cli_values={"traces.scope": "east"})
                        b_first = schema.load_state(environ={}, cli_values={"traces.enabled": True})
                    schema.save_state(b_first, p_first, environ={})
                    winner_first = schema.read_saved_values(p_first, environ={})["traces.server_id"]
                    self.assertTrue(UUID(winner_first).int)
                    schema.save_state(a_first, p_first, environ={})
                    v_first = schema.read_saved_values(p_first, environ={})
                    self.assertIs(v_first.get("traces.enabled"), True)
                    self.assertEqual(v_first.get("traces.server_id"), winner_first)
                    self.assertEqual(v_first.get("traces.scope"), "east")

                    # Explicit reset via load_state(unset_values=...) is not overwritten by disk.
                    u_state = config_loader.load_state(
                        saved_path=p_first,
                        environ={},
                        unset_values=["traces.enabled"],
                    )
                    schema.save_state(u_state, p_first, environ={})
                    after_reset = schema.read_saved_values(p_first, environ={})
                    self.assertNotIn("traces.enabled", after_reset)
                    self.assertEqual(after_reset.get("traces.server_id"), winner_first)

                    # Re-enabling reuses winner_first; explicit disable + explicit unset of server_id removes it.
                    re_on = schema.load_state(saved_path=p_first, environ={}, cli_values={"traces.enabled": True})
                    schema.save_state(re_on, p_first, environ={})
                    self.assertEqual(schema.read_saved_values(p_first, environ={})["traces.server_id"], winner_first)

                    off_st = schema.load_state(saved_path=p_first, environ={}, cli_values={"traces.enabled": False})
                    schema.save_state(off_st, p_first, environ={})
                    self.assertIs(schema.read_saved_values(p_first, environ={})["traces.enabled"], False)

                    unset_id_st = config_loader.load_state(
                        saved_path=p_first,
                        environ={},
                        unset_values=["traces.server_id"],
                    )
                    schema.save_state(unset_id_st, p_first, environ={})
                    self.assertNotIn("traces.server_id", schema.read_saved_values(p_first, environ={}))

    def test_dl08_commit_traces_identity_skips_empty_state_when_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            seed_out = root / "seed-disabled.json"
            script = (
                'set -euo pipefail; source "$1"; '
                'dl06_run_compose_gen state-from-env "$2" && '
                'dl06_run_compose_gen commit-traces-identity "$2"'
            )
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(seed_out)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state_path = deploy_dir / "deploy-state.json"
            lock_path = deploy_dir / "deploy-state.json.lock"
            self.assertFalse(state_path.exists())
            self.assertFalse(lock_path.exists())
            self.assertFalse((deploy_dir / ".dl08-traces-gen").exists())

            observed = []
            orig_saved_exists = config_loader.saved_state_exists

            def _spy_saved_exists(path, environ=None, stat_fn=None):
                observed.append(
                    (
                        lock_path.exists(),
                        stat.S_IMODE(lock_path.stat().st_mode) if lock_path.exists() else None,
                        state_path.exists(),
                    )
                )
                return orig_saved_exists(path, environ=environ, stat_fn=stat_fn)

            with mock.patch.object(config_loader, "saved_state_exists", side_effect=_spy_saved_exists):
                rc = compose_gen._cli(["dl08-state-check", str(state_path), "0", ""])
            self.assertEqual(rc, 0)
            self.assertEqual(observed, [(True, 0o600, False)])
            self.assertFalse(state_path.exists())
            self.assertFalse(lock_path.exists())

            schema.save_state(
                schema.load_state(environ={}, cli_values={"traces.enabled": True}),
                state_path,
                environ={},
            )
            with self.assertRaises(compose_gen.ConfigError) as caught:
                compose_gen._cli(["dl08-state-check", str(state_path), "0", ""])
            self.assertEqual(caught.exception.code, "CONCURRENT_STATE_MODIFICATION")

    def test_dl08_non_interactive_not_read_from_global_sys_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "absent.cedar"
            old_argv = list(sys.argv)
            try:
                sys.argv = ["test_runner", "--non-interactive"]
                self.assertFalse(schema._dl08_cli_non_interactive())
                state = schema.load_state(
                    cli_values={"cedar.enforcement": "off", "cedar.policy_path": str(missing)},
                    environ={},
                )
                self.assertEqual(state["values"]["cedar.policy_path"], str(missing))
            finally:
                sys.argv = old_argv

            # Direct app.cli_main with --non-interactive (while sys.argv lacks it) still enforces fail-closed
            # even when cedar.enforcement stays off and deployment.non_interactive=false is passed later.
            for enf_op in ("cedar.enforcement=off", "cedar.enforcement=shadow"):
                with self.subTest(enforcement=enf_op):
                    out = _Stream()
                    err = _Stream()
                    rc = app.cli_main(
                        [
                            "--non-interactive",
                            "--set",
                            "monorepo.push_policy=review",
                            "--set",
                            enf_op,
                            "--set",
                            f"cedar.policy_path={missing}",
                            "--set",
                            "deployment.non_interactive=false",
                            "--print-config",
                        ],
                        environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(root / "deploy")},
                        stdout=out,
                        stderr=err,
                    )
                    self.assertEqual(rc, 2, out.text + err.text)
                    self.assertEqual(json.loads(err.text)["error"]["code"], "CEDAR_POLICY_FILE_MISSING")

    def test_dl08_cedar_off_noninteractive_missing_and_dir_policy_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            missing = root / "missing.cedar"
            directory = root / "dir.cedar"
            directory.mkdir()
            for target in (missing, directory):
                with self.subTest(target=target.name):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(
                            cli_values={
                                "cedar.enforcement": "off",
                                "cedar.policy_path": str(target),
                                "deployment.non_interactive": True,
                            },
                            environ={},
                        )
                    self.assertEqual(caught.exception.code, "CEDAR_POLICY_FILE_MISSING")

                    for extra_flags in (
                        ["--print-config"],
                        ["--set", "deployment.non_interactive=false", "--print-config"],
                        ["--unset", "deployment.non_interactive", "--print-config"],
                    ):
                        proc = subprocess.run(
                            [
                                "bash",
                                str(DEPLOY),
                                "--non-interactive",
                                "--set",
                                f"cedar.policy_path={target}",
                                *extra_flags,
                            ],
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                        self.assertEqual(json.loads(proc.stderr)["error"]["code"], "CEDAR_POLICY_FILE_MISSING")
                        self.assertFalse((deploy_dir / "deploy-state.json").exists())

    def test_dl08_megaui_trunk_refused_before_write_in_standalone_dl08(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            expected_code = (
                "GIT_PUSH_AUTH_CONFLICT"
                if "git.push_auth" in schema.OPTIONS
                else "CEDAR_POLICY_CONFLICT"
            )
            with self.assertRaises(schema.ConfigError) as caught:
                schema.load_state(
                    cli_values={"deployment.mode": "megaui", "monorepo.push_policy": "trunk"},
                    environ={},
                )
            self.assertEqual(caught.exception.code, expected_code)

            proc = subprocess.run(
                [
                    "bash",
                    str(DEPLOY),
                    "--set",
                    "deployment.mode=megaui",
                    "--set",
                    "monorepo.push_policy=trunk",
                    "--print-config",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stderr)["error"]["code"], expected_code)
            self.assertFalse((deploy_dir / "deploy-state.json").exists())

            compose_trunk = root / "megaui-trunk.yml"
            compose_trunk.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_CONFIG: /etc/mega2/config-review.toml\n      MEGA_MONOREPO__PUSH_POLICY: trunk\n",
                encoding="utf-8",
            )
            guard_proc = subprocess.run(
                ["bash", "-c", 'source "$1"; dl08_cedar_install_guard "$2" ""', "bash", str(DEPLOY), str(compose_trunk)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(guard_proc.returncode, 0)
            self.assertIn("MEGA_GIT__PUSH_AUTH", guard_proc.stdout + guard_proc.stderr)

    def test_dl08_unset_server_id_while_enabled_keeps_stable_uuid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            en = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(en.returncode, 0, en.stderr)
            first_id = json.loads((deploy_dir / "deploy-state.json").read_text(encoding="utf-8"))["values"]["traces.server_id"]
            self.assertTrue(UUID(first_id).int)

            unset_res = subprocess.run(
                ["bash", str(DEPLOY), "--unset", "traces.server_id"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(unset_res.returncode, 0, unset_res.stderr)
            p1 = subprocess.run(
                ["bash", str(DEPLOY), "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            p2 = subprocess.run(
                ["bash", str(DEPLOY), "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            id1 = json.loads(p1.stdout)["values"]["traces.server_id"]
            id2 = json.loads(p2.stdout)["values"]["traces.server_id"]
            self.assertTrue(UUID(id1).int)
            self.assertEqual(id1, id2)
            self.assertEqual(
                json.loads((deploy_dir / "deploy-state.json").read_text(encoding="utf-8"))["values"]["traces.server_id"],
                id1,
            )

    def test_dl08_wizard_commit_preserves_explicit_and_generated_traces_intent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) First explicit enable with supplied UUID + scope.
            supplied_root = root / "supplied"
            supplied_root.mkdir()
            env_s, deploy_s = _isolated_env(supplied_root)
            fixed_uuid = "11111111-2222-4333-8444-555555555555"
            script_s = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe '
                '--set traces.enabled=true --set traces.scope=team-alpha '
                f'--set traces.server_id={fixed_uuid} && '
                'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json"'
            )
            proc_s = subprocess.run(
                ["bash", "-c", script_s, "bash", str(DEPLOY), str(deploy_s)],
                env=env_s,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_s.returncode, 0, proc_s.stdout + proc_s.stderr)
            saved_s = json.loads((deploy_s / "deploy-state.json").read_text(encoding="utf-8"))["values"]
            self.assertEqual(saved_s["traces.enabled"], True)
            self.assertEqual(saved_s["traces.scope"], "team-alpha")
            self.assertEqual(saved_s["traces.server_id"], fixed_uuid)
            reloaded_s = schema.load_state(saved_path=deploy_s / "deploy-state.json", environ={})
            self.assertEqual(reloaded_s["values"]["traces.enabled"], True)
            self.assertEqual(reloaded_s["values"]["traces.scope"], "team-alpha")
            self.assertEqual(reloaded_s["values"]["traces.server_id"], fixed_uuid)

            # 2) First explicit enable with generated UUID + scope, then subsequent scope edit & unset.
            gen_root = root / "generated"
            gen_root.mkdir()
            env_g, deploy_g = _isolated_env(gen_root)
            script_g = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe '
                '--set traces.enabled=true --set traces.scope=team-beta && '
                'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json"'
            )
            proc_g = subprocess.run(
                ["bash", "-c", script_g, "bash", str(DEPLOY), str(deploy_g)],
                env=env_g,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_g.returncode, 0, proc_g.stdout + proc_g.stderr)
            saved_g = json.loads((deploy_g / "deploy-state.json").read_text(encoding="utf-8"))["values"]
            self.assertEqual(saved_g["traces.enabled"], True)
            self.assertEqual(saved_g["traces.scope"], "team-beta")
            self.assertTrue(UUID(saved_g["traces.server_id"]).int)
            reloaded_g = schema.load_state(saved_path=deploy_g / "deploy-state.json", environ={})
            self.assertEqual(reloaded_g["values"]["traces.enabled"], True)
            self.assertEqual(reloaded_g["values"]["traces.scope"], "team-beta")
            self.assertEqual(reloaded_g["values"]["traces.server_id"], saved_g["traces.server_id"])

            # Edit scope + unset scope through wizard path without clobbering server_id.
            script_edit = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe --set traces.scope=team-gamma && '
                'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json" && '
                'dlwb_prepare_override --from-apply-stack --no-probe --unset traces.scope && '
                'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json"'
            )
            proc_edit = subprocess.run(
                ["bash", "-c", script_edit, "bash", str(DEPLOY), str(deploy_g)],
                env=env_g,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_edit.returncode, 0, proc_edit.stdout + proc_edit.stderr)
            saved_after = json.loads((deploy_g / "deploy-state.json").read_text(encoding="utf-8"))["values"]
            self.assertEqual(saved_after["traces.enabled"], True)
            self.assertEqual(saved_after["traces.server_id"], saved_g["traces.server_id"])
            self.assertNotIn("traces.scope", saved_after)

    def test_dl08_wizard_reconciles_concurrent_disable_and_scope_same_uuid_and_candidate_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "22222222-3333-4444-8555-666666666666"

            def _make_fake_env(case_root, *, fail_candidate=False):
                env, deploy_dir = _isolated_env(case_root)
                auth_dir = deploy_dir / "secrets" / "mega2"
                auth_dir.mkdir(parents=True, mode=0o700)
                fake_bin = case_root / "fake-bin"
                fake_bin.mkdir()
                base_cfg = {
                    "services": {
                        "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                        "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                        "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                        "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                        "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                    }
                }
                (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
                fail_check = 'if [[ " ${files[*]} " == *"/deploy-local.compose.yml.candidate "* ]]; then exit 1; fi;' if fail_candidate else ""
                docker_sh = fake_bin / "docker"
                docker_sh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    "if [[ \"${1:-}\" == compose ]]; then\n"
                    "  shift\n"
                    "  files=()\n"
                    "  while [[ $# -gt 0 ]]; do\n"
                    "    case \"$1\" in\n"
                    "      -f) files+=(\"$2\"); shift 2 ;;\n"
                    "      -p) shift 2 ;;\n"
                    "      config)\n"
                    f"        if [[ \" $* \" == *\" --quiet \"* ]]; then {fail_check} exit 0; fi\n"
                    f"        python3 -I -B -c 'import json,re,sys; base=json.load(open(sys.argv[1])); "
                    "txt=\"\\n\".join(open(f,encoding=\"utf-8\").read() for f in sys.argv[2:] if \"dlwb-override\" in f); "
                    "m_en=re.search(r\"MEGA_TRACES__ENABLED:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "m_id=re.search(r\"MEGA_TRACES__SERVER_ID:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "m_sc=re.search(r\"MEGA_TRACES__SCOPE:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "env=base[\"services\"][\"mega2\"][\"environment\"]; "
                    "m_en and env.__setitem__(\"MEGA_TRACES__ENABLED\", m_en.group(1)); "
                    "m_id and env.__setitem__(\"MEGA_TRACES__SERVER_ID\", m_id.group(1)); "
                    "m_sc and env.__setitem__(\"MEGA_TRACES__SCOPE\", m_sc.group(1)); "
                    "print(json.dumps(base))' "
                    f"{str(fake_bin / 'base.json')!r} \"${{files[@]}}\"; exit 0 ;;\n"
                    "      up) exit 0 ;;\n"
                    "      *) shift ;;\n"
                    "    esac\n"
                    "  done\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                docker_sh.chmod(0o755)
                curl_sh = fake_bin / "curl"
                curl_sh.write_text('#!/usr/bin/env bash\nprintf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n', encoding="utf-8")
                curl_sh.chmod(0o755)
                run_env = dict(env)
                run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
                return run_env, deploy_dir, auth_dir

            def _apply_body(hook_snippet):
                return (
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                    'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                    'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                    'run_builder() { echo "unchanged"; }; '
                    'dl_credentials() { '
                    '  case "${1:-}" in '
                    '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                    '    stage-candidate) '
                    '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                    '  esac; '
                    '}; '
                    'dl06_stamp_scope_labels() { :; }; '
                    'dl06_verify_final_labels() { :; }; '
                    'dl06_validate_scope_evidence() { :; }; '
                    'run_py() { :; }; '
                    'dl06_write_scope_evidence() { :; }; '
                    'prepare_host_volume_dirs() { :; }; '
                    f'{hook_snippet} '
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )

            # (1) Concurrent enabled: true -> false with same UUID (saved state only).
            dis_root = root / "concurrent-disable"
            dis_root.mkdir()
            dis_env, dis_deploy, dis_auth = _make_fake_env(dis_root)
            (dis_deploy / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "old"}}) + "\n",
                encoding="utf-8",
            )
            dis_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                f'    python3 -I -B -c "import json,pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text(json.dumps({{\\"schema_version\\":1,\\"values\\":{{\\"traces.enabled\\":False,\\"traces.server_id\\":\\"{fixed_uuid}\\"}}}})+\\"\\\\n\\")" "$DEPLOY_DIR/deploy-state.json"; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
            )
            proc_dis = subprocess.run(
                ["bash", "-c", _apply_body(dis_hook), "bash", str(DEPLOY), str(dis_deploy), str(dis_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=dis_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_dis.returncode, 0, proc_dis.stdout + proc_dis.stderr)
            dis_dlwb = (dis_auth / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertNotIn("MEGA_TRACES__ENABLED", dis_dlwb)
            self.assertNotIn("MEGA_TRACES__SCOPE", dis_dlwb)

            # (2) Concurrent scope: old -> new with same UUID (saved state only).
            scp_root = root / "concurrent-scope"
            scp_root.mkdir()
            scp_env, scp_deploy, scp_auth = _make_fake_env(scp_root)
            (scp_deploy / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "old"}}) + "\n",
                encoding="utf-8",
            )
            scp_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                f'    python3 -I -B -c "import json,pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text(json.dumps({{\\"schema_version\\":1,\\"values\\":{{\\"traces.enabled\\":True,\\"traces.server_id\\":\\"{fixed_uuid}\\",\\"traces.scope\\":\\"new\\"}}}})+\\"\\\\n\\")" "$DEPLOY_DIR/deploy-state.json"; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
            )
            proc_scp = subprocess.run(
                ["bash", "-c", _apply_body(scp_hook), "bash", str(DEPLOY), str(scp_deploy), str(scp_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=scp_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_scp.returncode, 0, proc_scp.stdout + proc_scp.stderr)
            scp_dlwb = (scp_auth / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_TRACES__SCOPE: "new"', scp_dlwb)
            self.assertNotIn('MEGA_TRACES__SCOPE: "old"', scp_dlwb)

            # (3) Candidate validation failure rolls back committed deploy-state.json when unchanged concurrently.
            rb_root = root / "candidate-rollback"
            rb_root.mkdir()
            rb_env, rb_deploy, rb_auth = _make_fake_env(rb_root, fail_candidate=True)
            rb_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            proc_rb = subprocess.run(
                ["bash", "-c", _apply_body(""), "bash", str(DEPLOY), str(rb_deploy), str(rb_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=rb_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_rb.returncode, 0)
            self.assertIn("Invalid private Compose file", proc_rb.stderr)
            self.assertFalse((rb_deploy / "deploy-state.json").exists())

            # (3b) Pre-existing deploy-state.json is restored to its exact pre-commit bytes on candidate failure.
            rb2_root = root / "candidate-rollback-existing"
            rb2_root.mkdir()
            rb2_env, rb2_deploy, rb2_auth = _make_fake_env(rb2_root, fail_candidate=True)
            prior_state_bytes = json.dumps({"schema_version": 1, "values": {"traces.enabled": False, "traces.server_id": fixed_uuid}}) + "\n"
            (rb2_deploy / "deploy-state.json").write_text(prior_state_bytes, encoding="utf-8")
            rb2_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"], ["set", "traces.scope=transient"]])
            proc_rb2 = subprocess.run(
                ["bash", "-c", _apply_body(""), "bash", str(DEPLOY), str(rb2_deploy), str(rb2_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=rb2_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_rb2.returncode, 0)
            self.assertIn("Invalid private Compose file", proc_rb2.stderr)
            self.assertEqual((rb2_deploy / "deploy-state.json").read_text(encoding="utf-8"), prior_state_bytes)

            # (4) Candidate failure preserves a concurrent writer that modified deploy-state.json after our commit.
            conc_root = root / "candidate-concurrent-writer"
            conc_root.mkdir()
            conc_env, conc_deploy, conc_auth = _make_fake_env(conc_root, fail_candidate=True)
            conc_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            conc_payload = json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "later-writer"}}) + "\n"
            conc_env["CONC_PAYLOAD"] = conc_payload
            conc_hook = (
                'eval "$(declare -f dl_credentials | sed \'1s/dl_credentials/orig_dl_credentials/\')"; '
                'dl_credentials() { '
                '  local rc=0; orig_dl_credentials "$@" || rc=$?; '
                '  if [[ "${1:-}" == "stage-candidate" ]]; then '
                '    python3 -I -B -c "import os,pathlib,sys; pathlib.Path(sys.argv[1]).write_text(os.environ[\'CONC_PAYLOAD\'], encoding=\\"utf-8\\")" "$DEPLOY_DIR/deploy-state.json"; '
                '  fi; '
                '  return "$rc"; '
                '}; '
            )
            proc_conc = subprocess.run(
                ["bash", "-c", _apply_body(conc_hook), "bash", str(DEPLOY), str(conc_deploy), str(conc_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=conc_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_conc.returncode, 0)
            self.assertIn("Invalid private Compose file", proc_conc.stderr)
            self.assertTrue((conc_deploy / "deploy-state.json").is_file(), proc_conc.stdout + proc_conc.stderr)
            self.assertEqual((conc_deploy / "deploy-state.json").read_text(encoding="utf-8"), conc_payload)

            # (5) Concurrent write injected immediately after commit-traces-identity returns with empty initial state.
            post_conc_root = root / "post-commit-concurrent-writer"
            post_conc_root.mkdir()
            post_conc_env, post_conc_deploy, post_conc_auth = _make_fake_env(post_conc_root, fail_candidate=True)
            post_conc_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            post_conc_env["CONC_PAYLOAD"] = conc_payload
            post_conc_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  orig_dl06_run_compose_gen "$@" || return $?; '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                '    python3 -I -B -c "import os,pathlib,sys; pathlib.Path(sys.argv[1]).write_text(os.environ[\'CONC_PAYLOAD\'], encoding=\\"utf-8\\")" "$DEPLOY_DIR/deploy-state.json"; '
                '  fi; '
                '}; '
            )
            proc_post_conc = subprocess.run(
                ["bash", "-c", _apply_body(post_conc_hook), "bash", str(DEPLOY), str(post_conc_deploy), str(post_conc_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=post_conc_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_post_conc.returncode, 0)
            self.assertIn("Invalid private Compose file", proc_post_conc.stderr)
            self.assertTrue((post_conc_deploy / "deploy-state.json").is_file(), proc_post_conc.stdout + proc_post_conc.stderr)
            self.assertEqual((post_conc_deploy / "deploy-state.json").read_text(encoding="utf-8"), conc_payload)

            # (6) Failure during meta write / temp-doc rewrite after deploy-state.json replacement compensates inside lock.
            fail_meta_root = root / "fail-after-state-replace"
            fail_meta_root.mkdir()
            fail_meta_env, fail_meta_deploy, fail_meta_auth = _make_fake_env(fail_meta_root, fail_candidate=False)
            fail_meta_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            fail_meta_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                '    mkdir -p "$TMP_DIR/dl08-commit-meta.json"; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
            )
            proc_fail_meta = subprocess.run(
                ["bash", "-c", _apply_body(fail_meta_hook), "bash", str(DEPLOY), str(fail_meta_deploy), str(fail_meta_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=fail_meta_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_fail_meta.returncode, 0)
            self.assertFalse((fail_meta_deploy / "deploy-state.json").exists())

            # Direct temp-doc rewrite failure inside commit-traces-identity also compensates inside the lock.
            fail_doc_root = root / "fail-doc-rewrite"
            fail_doc_root.mkdir()
            fail_doc_env, fail_doc_deploy = _isolated_env(fail_doc_root)
            fail_doc_seed = fail_doc_root / "dlwb-state.json"
            seed_script = 'source "$1"; dl06_run_compose_gen state-from-env "$2" --set traces.enabled=true'
            seed_proc = subprocess.run(
                ["bash", "-c", seed_script, "bash", str(DEPLOY), str(fail_doc_seed)],
                env=fail_doc_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(seed_proc.returncode, 0, seed_proc.stderr)
            doc_fail_driver = (
                "import sys\n"
                f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                "from deploy_local.py import compose_gen\n"
                "def boom(*_a, **_kw):\n"
                "    raise OSError('simulated doc rewrite failure')\n"
                "compose_gen.write_generated = boom\n"
                f"compose_gen.main(['commit-traces-identity', {str(fail_doc_seed)!r}])\n"
            )
            proc_doc_fail = subprocess.run(
                [sys.executable, "-I", "-B", "-c", doc_fail_driver],
                env=fail_doc_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_doc_fail.returncode, 0)
            self.assertFalse((fail_doc_deploy / "deploy-state.json").exists())

            # (7) Full _apply_body with Traces disabled and absent initial state does NOT create deploy-state.json.lock.
            nolock_root = root / "disabled-no-lock"
            nolock_root.mkdir()
            nolock_env, nolock_deploy, nolock_auth = _make_fake_env(nolock_root, fail_candidate=True)
            proc_nolock = subprocess.run(
                ["bash", "-c", _apply_body(""), "bash", str(DEPLOY), str(nolock_deploy), str(nolock_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=nolock_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_nolock.returncode, 0)
            self.assertIn("Invalid private Compose file", proc_nolock.stderr)
            self.assertFalse((nolock_deploy / "deploy-state.json").exists())
            self.assertFalse((nolock_deploy / "deploy-state.json.lock").exists())

            # (8) Failed dl08-state-restore preserves dl08-pre-state.bak and dl08-state-recovery.json
            # outside $TMP_DIR after normal EXIT cleanup removes $TMP_DIR, and recovery from that
            # retained directory restores UUID 1111... while refusing over any subsequent writer.
            ret_root = root / "restore-failure-retained"
            ret_root.mkdir()
            ret_env, ret_deploy, ret_auth = _make_fake_env(ret_root, fail_candidate=False)
            uuid_1 = "11111111-1111-4111-8111-111111111111"
            uuid_2 = "22222222-2222-4222-8222-222222222222"
            prior_1_bytes = (
                json.dumps(
                    {"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": uuid_1}}
                )
                + "\n"
            )
            (ret_deploy / "deploy-state.json").write_text(prior_1_bytes, encoding="utf-8")
            ret_env["DL_SET_OPS_JSON"] = json.dumps(
                [["set", "traces.enabled=true"], ["set", f"traces.server_id={uuid_2}"]]
            )
            tmp_marker_file = ret_root / "owned-tmp-path.txt"
            ret_env["RET_TMP_MARKER"] = str(tmp_marker_file)
            ret_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "dl08-state-restore" ]]; then return 1; fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
                'eval "$(declare -f dl_credentials | sed \'1s/dl_credentials/orig_dl_credentials/\')"; '
                'dl_credentials() { '
                '  if [[ "${1:-}" == "stage-candidate" ]]; then return 1; fi; '
                '  orig_dl_credentials "$@"; '
                '}; '
                'printf "%s\\n" "$TMP_DIR" > "$RET_TMP_MARKER"; '
            )
            proc_ret = subprocess.run(
                [
                    "bash",
                    "-c",
                    _apply_body(ret_hook),
                    "bash",
                    str(DEPLOY),
                    str(ret_deploy),
                    str(ret_auth),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                ],
                env=ret_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_ret.returncode, 0)
            self.assertIn("Credential preflight or candidate validation failed", proc_ret.stderr)
            owned_tmp_dir = Path(tmp_marker_file.read_text(encoding="utf-8").strip())
            self.assertFalse(owned_tmp_dir.exists(), f"cleanup_tmp must remove {owned_tmp_dir}")
            committed_bytes = (ret_deploy / "deploy-state.json").read_bytes()
            committed_gen_bytes = (ret_deploy / ".dl08-traces-gen").read_bytes()
            self.assertEqual(
                json.loads(committed_bytes.decode("utf-8"))["values"]["traces.server_id"],
                uuid_2,
            )
            m_ret = re.search(
                r"Rollback incomplete; private(?: state)? recovery backup preserved at: (\S+)",
                proc_ret.stderr,
            )
            self.assertIsNotNone(m_ret, proc_ret.stderr)
            retained_dir = Path(m_ret.group(1))
            self.assertTrue(retained_dir.is_dir(), f"Missing retained recovery dir: {retained_dir}")
            self.assertEqual(stat.S_IMODE(retained_dir.stat().st_mode), 0o700)
            self.assertNotEqual(retained_dir.resolve(), owned_tmp_dir.resolve())
            self.assertNotIn(str(owned_tmp_dir), str(retained_dir))
            retained_bak = retained_dir / "dl08-pre-state.bak"
            retained_rec = retained_dir / "dl08-state-recovery.json"
            self.assertTrue(retained_bak.is_file(), f"Missing {retained_bak}")
            self.assertTrue(retained_rec.is_file(), f"Missing {retained_rec}")
            self.assertEqual(stat.S_IMODE(retained_bak.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(retained_rec.stat().st_mode), 0o600)
            self.assertEqual(retained_bak.read_text(encoding="utf-8"), prior_1_bytes)
            rec_doc = json.loads(retained_rec.read_text(encoding="utf-8"))
            self.assertEqual(Path(rec_doc["backup_path"]).resolve(), retained_bak.resolve())
            self.assertEqual(Path(rec_doc["state_path"]).resolve(), (ret_deploy / "deploy-state.json").resolve())
            self.assertTrue(rec_doc["pre_exists"])
            self.assertTrue(rec_doc["changed"])

            # Subsequent writer protection: refuse to overwrite if a later writer changed content or generation.
            later_bytes = (
                json.dumps(
                    {
                        "schema_version": 1,
                        "values": {"traces.enabled": True, "traces.server_id": uuid_2, "traces.scope": "later"},
                    }
                )
                + "\n"
            ).encode("utf-8")
            (ret_deploy / "deploy-state.json").write_bytes(later_bytes)
            (ret_deploy / ".dl08-traces-gen").write_text(f"{int(rec_doc['post_gen']) + 1}\n", encoding="utf-8")
            refuse_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; dl06_run_compose_gen dl08-state-restore "$2" "$3" "$4" "$5" "$6" "$7"',
                    "bash",
                    str(DEPLOY),
                    rec_doc["state_path"],
                    "1" if rec_doc["post_exists"] else "0",
                    rec_doc["post_sha256"],
                    "1" if rec_doc["pre_exists"] else "0",
                    rec_doc["backup_path"],
                    str(rec_doc["post_gen"]),
                ],
                env=ret_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(refuse_proc.returncode, 0, refuse_proc.stderr)
            self.assertEqual((ret_deploy / "deploy-state.json").read_bytes(), later_bytes)

            # Matching generation/content: invoking recovery from the retained dir cleanly restores UUID 1111...
            (ret_deploy / "deploy-state.json").write_bytes(committed_bytes)
            (ret_deploy / ".dl08-traces-gen").write_bytes(committed_gen_bytes)
            ok_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; dl06_run_compose_gen dl08-state-restore "$2" "$3" "$4" "$5" "$6" "$7"',
                    "bash",
                    str(DEPLOY),
                    rec_doc["state_path"],
                    "1" if rec_doc["post_exists"] else "0",
                    rec_doc["post_sha256"],
                    "1" if rec_doc["pre_exists"] else "0",
                    rec_doc["backup_path"],
                    str(rec_doc["post_gen"]),
                ],
                env=ret_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)
            self.assertEqual((ret_deploy / "deploy-state.json").read_text(encoding="utf-8"), prior_1_bytes)

    def test_dl08_external_database_refuses_active_features_before_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext_admin = "postgresql://admin:pass@pg.internal:5432/mega2"
            # Negative schema checks: fail closed BEFORE generating UUID or mutating state.
            neg_cases = [
                ("traces", {"database.mode": "external", "database.external_admin_url": ext_admin, "traces.enabled": True}, "traces.enabled"),
                ("cedar_shadow", {"database.mode": "external", "database.external_admin_url": ext_admin, "cedar.enforcement": "shadow"}, "cedar.enforcement"),
                ("cedar_enforce", {"database.mode": "external", "database.external_admin_url": ext_admin, "cedar.enforcement": "enforce"}, "cedar.enforcement"),
                ("push_trunk_megaui", {"database.mode": "external", "database.external_admin_url": ext_admin, "deployment.mode": "megaui", "monorepo.push_policy": "trunk"}, "monorepo.push_policy"),
                ("push_trunk_storage", {"database.mode": "external", "database.external_admin_url": ext_admin, "deployment.mode": "storage-only", "monorepo.push_policy": "trunk"}, "monorepo.push_policy"),
            ]
            for label, cli_vals, expected_key in neg_cases:
                with self.subTest(label=label):
                    with self.assertRaises(schema.ConfigError) as ctx:
                        schema.load_state(cli_values=cli_vals, environ={"HOME": tmp})
                    self.assertEqual(ctx.exception.code, "UNSUPPORTED_EXTERNAL_OVERRIDE")
                    self.assertEqual(ctx.exception.key, expected_key)

            # Mutating and --print-config CLI paths refuse before creating deploy-state.json or lock.
            cli_root = root / "cli-external-refuse"
            cli_root.mkdir()
            cli_env, cli_deploy = _isolated_env(cli_root)
            secret_dsn = cli_root / "admin.dsn"
            secret_dsn.write_text(ext_admin + "\n", encoding="utf-8")
            secret_dsn.chmod(0o600)
            for label, extra_args, expected_key in (
                ("cli_traces", ["--print-config", "--set", "traces.enabled=true"], "traces.enabled"),
                ("cli_traces_mut", ["--set", "traces.enabled=true"], "traces.enabled"),
                ("cli_cedar", ["--print-config", "--set", "cedar.enforcement=enforce"], "cedar.enforcement"),
                ("cli_trunk", ["--print-config", "--mode", "storage-only", "--set", "monorepo.push_policy=trunk"], "monorepo.push_policy"),
            ):
                with self.subTest(cli=label):
                    proc = subprocess.run(
                        [
                            "bash",
                            str(DEPLOY),
                            "--non-interactive",
                            "--set",
                            "database.mode=external",
                            "--secret-file",
                            f"database.external_admin_url={secret_dsn}",
                            *extra_args,
                        ],
                        env=cli_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    err_doc = json.loads(proc.stderr)
                    self.assertEqual(err_doc["error"]["code"], "UNSUPPORTED_EXTERNAL_OVERRIDE")
                    self.assertEqual(err_doc["error"]["key"], expected_key)
                    self.assertFalse((cli_deploy / "deploy-state.json").exists())
                    self.assertFalse((cli_deploy / "deploy-state.json.lock").exists())

            # Default-off external PG positive cases (both megaui and storage-only auto-trunk).
            for mode_val, expected_policy in (("megaui", "review"), ("storage-only", "trunk")):
                with self.subTest(default_off_mode=mode_val):
                    ok_state = schema.load_state(
                        cli_values={
                            "database.mode": "external",
                            "database.external_admin_url": ext_admin,
                            "deployment.mode": mode_val,
                        },
                        environ={"HOME": tmp},
                    )
                    self.assertEqual(ok_state["values"]["monorepo.push_policy"], expected_policy)
                    self.assertFalse(ok_state["values"]["traces.enabled"])
                    self.assertIsNone(ok_state["values"]["traces.server_id"])
                    self.assertEqual(ok_state["values"]["cedar.enforcement"], "off")

    def test_dl08_disabled_snapshot_rereads_and_reconciles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "22222222-3333-4444-8555-666666666666"

            def _make_fake_env(case_root):
                env, deploy_dir = _isolated_env(case_root)
                auth_dir = deploy_dir / "secrets" / "mega2"
                auth_dir.mkdir(parents=True, mode=0o700)
                fake_bin = case_root / "fake-bin"
                fake_bin.mkdir()
                base_cfg = {
                    "services": {
                        "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                        "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                        "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                        "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                        "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                    }
                }
                (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
                docker_sh = fake_bin / "docker"
                docker_sh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    "if [[ \"${1:-}\" == compose ]]; then\n"
                    "  shift\n"
                    "  files=()\n"
                    "  while [[ $# -gt 0 ]]; do\n"
                    "    case \"$1\" in\n"
                    "      -f) files+=(\"$2\"); shift 2 ;;\n"
                    "      -p) shift 2 ;;\n"
                    "      config)\n"
                    "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                    f"        python3 -I -B -c 'import json,re,sys; base=json.load(open(sys.argv[1])); "
                    "txt=\"\\n\".join(open(f,encoding=\"utf-8\").read() for f in sys.argv[2:] if \"dlwb-override\" in f); "
                    "m_en=re.search(r\"MEGA_TRACES__ENABLED:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "m_id=re.search(r\"MEGA_TRACES__SERVER_ID:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "m_sc=re.search(r\"MEGA_TRACES__SCOPE:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "env=base[\"services\"][\"mega2\"][\"environment\"]; "
                    "m_en and env.__setitem__(\"MEGA_TRACES__ENABLED\", m_en.group(1)); "
                    "m_id and env.__setitem__(\"MEGA_TRACES__SERVER_ID\", m_id.group(1)); "
                    "m_sc and env.__setitem__(\"MEGA_TRACES__SCOPE\", m_sc.group(1)); "
                    "print(json.dumps(base))' "
                    f"{str(fake_bin / 'base.json')!r} \"${{files[@]}}\"; exit 0 ;;\n"
                    "      up) exit 0 ;;\n"
                    "      *) shift ;;\n"
                    "    esac\n"
                    "  done\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                docker_sh.chmod(0o755)
                curl_sh = fake_bin / "curl"
                curl_sh.write_text('#!/usr/bin/env bash\nprintf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n', encoding="utf-8")
                curl_sh.chmod(0o755)
                run_env = dict(env)
                run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
                return run_env, deploy_dir, auth_dir

            def _apply_body(hook_snippet):
                return (
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                    'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                    'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                    'run_builder() { echo "unchanged"; }; '
                    'dl_credentials() { '
                    '  case "${1:-}" in '
                    '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                    '    stage-candidate) '
                    '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                    '  esac; '
                    '}; '
                    'dl06_stamp_scope_labels() { :; }; '
                    'dl06_verify_final_labels() { :; }; '
                    'dl06_validate_scope_evidence() { :; }; '
                    'run_py() { :; }; '
                    'dl06_write_scope_evidence() { :; }; '
                    'prepare_host_volume_dirs() { :; }; '
                    f'{hook_snippet} '
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )

            # (a) Absent disabled state creates neither deploy-state.json nor deploy-state.json.lock.
            abs_root = root / "absent-disabled"
            abs_root.mkdir()
            abs_env, abs_deploy, abs_auth = _make_fake_env(abs_root)
            proc_abs = subprocess.run(
                ["bash", "-c", _apply_body(""), "bash", str(DEPLOY), str(abs_deploy), str(abs_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=abs_env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(proc_abs.returncode, 0, proc_abs.stdout + proc_abs.stderr)
            self.assertFalse((abs_deploy / "deploy-state.json").exists())
            self.assertFalse((abs_deploy / "deploy-state.json.lock").exists())

            # (b) Seeded disabled concurrently flipped to enabled before commit-traces-identity rerenders MEGA_TRACES__ENABLED/SERVER_ID.
            en_root = root / "concurrent-enable"
            en_root.mkdir()
            en_env, en_deploy, en_auth = _make_fake_env(en_root)
            (en_deploy / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": False, "traces.server_id": fixed_uuid}}) + "\n",
                encoding="utf-8",
            )
            en_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                f'    python3 -I -B -c "import json,pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text(json.dumps({{\\"schema_version\\":1,\\"values\\":{{\\"traces.enabled\\":True,\\"traces.server_id\\":\\"{fixed_uuid}\\"}}}})+\\"\\\\n\\")" "$DEPLOY_DIR/deploy-state.json"; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
            )
            proc_en = subprocess.run(
                ["bash", "-c", _apply_body(en_hook), "bash", str(DEPLOY), str(en_deploy), str(en_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=en_env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(proc_en.returncode, 0, proc_en.stdout + proc_en.stderr)
            en_dlwb = (en_auth / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_TRACES__ENABLED: "true"', en_dlwb)
            self.assertIn(f'MEGA_TRACES__SERVER_ID: "{fixed_uuid}"', en_dlwb)

            # (c) Seeded enabled concurrently deleted before commit-traces-identity reconciles cleanly.
            del_root = root / "concurrent-delete"
            del_root.mkdir()
            del_env, del_deploy, del_auth = _make_fake_env(del_root)
            (del_deploy / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "old"}}) + "\n",
                encoding="utf-8",
            )
            del_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                '    rm -f "$DEPLOY_DIR/deploy-state.json"; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
            )
            proc_del = subprocess.run(
                ["bash", "-c", _apply_body(del_hook), "bash", str(DEPLOY), str(del_deploy), str(del_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=del_env,
                capture_output=True,
                text=True,
                timeout=300,
            )
            self.assertEqual(proc_del.returncode, 0, proc_del.stdout + proc_del.stderr)
            del_dlwb = (del_auth / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertNotIn("MEGA_TRACES__ENABLED", del_dlwb)
            self.assertNotIn("MEGA_TRACES__SERVER_ID", del_dlwb)
            self.assertNotIn("MEGA_TRACES__SCOPE", del_dlwb)
            self.assertFalse((del_deploy / "deploy-state.json").exists())

    def test_dl08_post_replace_failures_compensate_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "22222222-3333-4444-8555-666666666666"

            def _make_fake_env(case_root):
                env, deploy_dir = _isolated_env(case_root)
                auth_dir = deploy_dir / "secrets" / "mega2"
                auth_dir.mkdir(parents=True, mode=0o700)
                fake_bin = case_root / "fake-bin"
                fake_bin.mkdir()
                base_cfg = {
                    "services": {
                        "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                        "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                        "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                        "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                        "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                    }
                }
                (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
                docker_sh = fake_bin / "docker"
                docker_sh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    "if [[ \"${1:-}\" == compose ]]; then\n"
                    "  shift\n"
                    "  files=()\n"
                    "  while [[ $# -gt 0 ]]; do\n"
                    "    case \"$1\" in\n"
                    "      -f) files+=(\"$2\"); shift 2 ;;\n"
                    "      -p) shift 2 ;;\n"
                    "      config)\n"
                    "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                    f"        python3 -I -B -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))))' {str(fake_bin / 'base.json')!r}; exit 0 ;;\n"
                    "      *) shift ;;\n"
                    "    esac\n"
                    "  done\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                docker_sh.chmod(0o755)
                run_env = dict(env)
                run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
                return run_env, deploy_dir, auth_dir

            def _apply_body(hook_snippet):
                return (
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                    'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                    'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                    'run_builder() { echo "unchanged"; }; '
                    'dl_credentials() { return 0; }; '
                    'dl06_stamp_scope_labels() { :; }; '
                    'dl06_verify_final_labels() { :; }; '
                    'dl06_validate_scope_evidence() { :; }; '
                    'run_py() { :; }; '
                    'dl06_write_scope_evidence() { :; }; '
                    'prepare_host_volume_dirs() { :; }; '
                    f'{hook_snippet} '
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )

            # (1) Missing commit-meta.json after commit-traces-identity returns 0 rolls back absent prior state.
            miss_abs_root = root / "missing-meta-absent"
            miss_abs_root.mkdir()
            miss_abs_env, miss_abs_deploy, miss_abs_auth = _make_fake_env(miss_abs_root)
            miss_abs_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            rm_meta_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  orig_dl06_run_compose_gen "$@" || return $?; '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                '    rm -f "$TMP_DIR/dl08-commit-meta.json"; '
                '  fi; '
                '}; '
            )
            proc_miss_abs = subprocess.run(
                ["bash", "-c", _apply_body(rm_meta_hook), "bash", str(DEPLOY), str(miss_abs_deploy), str(miss_abs_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=miss_abs_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_miss_abs.returncode, 0)
            self.assertIn("Could not verify committed deployment state", proc_miss_abs.stderr)
            self.assertFalse((miss_abs_deploy / "deploy-state.json").exists())

            # (2) Missing commit-meta.json after commit-traces-identity returns 0 restores existing prior state.
            miss_ex_root = root / "missing-meta-existing"
            miss_ex_root.mkdir()
            miss_ex_env, miss_ex_deploy, miss_ex_auth = _make_fake_env(miss_ex_root)
            prior_bytes = json.dumps({"schema_version": 1, "values": {"traces.enabled": False, "traces.server_id": fixed_uuid}}) + "\n"
            (miss_ex_deploy / "deploy-state.json").write_text(prior_bytes, encoding="utf-8")
            miss_ex_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"], ["set", "traces.scope=transient"]])
            proc_miss_ex = subprocess.run(
                ["bash", "-c", _apply_body(rm_meta_hook), "bash", str(DEPLOY), str(miss_ex_deploy), str(miss_ex_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=miss_ex_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_miss_ex.returncode, 0)
            self.assertIn("Could not verify committed deployment state", proc_miss_ex.stderr)
            self.assertEqual((miss_ex_deploy / "deploy-state.json").read_text(encoding="utf-8"), prior_bytes)

            # (3) Missing commit-meta.json still preserves a later concurrent writer via recovery post_sha256 check.
            miss_conc_root = root / "missing-meta-concurrent"
            miss_conc_root.mkdir()
            miss_conc_env, miss_conc_deploy, miss_conc_auth = _make_fake_env(miss_conc_root)
            miss_conc_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            conc_payload = json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "later"}}) + "\n"
            miss_conc_env["CONC_PAYLOAD"] = conc_payload
            rm_meta_conc_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  orig_dl06_run_compose_gen "$@" || return $?; '
                '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                '    rm -f "$TMP_DIR/dl08-commit-meta.json"; '
                '    python3 -I -B -c "import os,pathlib,sys; pathlib.Path(sys.argv[1]).write_text(os.environ[\'CONC_PAYLOAD\'], encoding=\\"utf-8\\")" "$DEPLOY_DIR/deploy-state.json"; '
                '  fi; '
                '}; '
            )
            proc_miss_conc = subprocess.run(
                ["bash", "-c", _apply_body(rm_meta_conc_hook), "bash", str(DEPLOY), str(miss_conc_deploy), str(miss_conc_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=miss_conc_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_miss_conc.returncode, 0)
            self.assertEqual((miss_conc_deploy / "deploy-state.json").read_text(encoding="utf-8"), conc_payload)

            # (4) One-shot OSError on parent-dir fsync after os.replace compensates inside lock (absent & existing).
            for case_name, has_prior in (("dir-fsync-absent", False), ("dir-fsync-existing", True)):
                with self.subTest(case=case_name):
                    fs_root = root / case_name
                    fs_root.mkdir()
                    fs_env, fs_deploy, _fs_auth = _make_fake_env(fs_root)
                    state_path = fs_deploy / "deploy-state.json"
                    if has_prior:
                        state_path.write_text(prior_bytes, encoding="utf-8")
                    seed_file = fs_root / "dlwb-state.json"
                    seed_env = dict(fs_env)
                    seed_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"], ["set", "traces.scope=fsync-test"]])
                    seed_proc = subprocess.run(
                        ["bash", "-c", 'source "$1"; dl06_run_compose_gen state-from-env "$2"', "bash", str(DEPLOY), str(seed_file)],
                        env=seed_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(seed_proc.returncode, 0, seed_proc.stderr)
                    driver = (
                        "import os, stat, sys\n"
                        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                        "from deploy_local.py import compose_gen\n"
                        "orig_fsync = os.fsync\n"
                        "orig_replace = os.replace\n"
                        "state = {'replaced': False, 'failed': False}\n"
                        "def wrapped_replace(src, dst):\n"
                        "    res = orig_replace(src, dst)\n"
                        "    if str(dst).endswith('deploy-state.json'):\n"
                        "        state['replaced'] = True\n"
                        "    return res\n"
                        "def wrapped_fsync(fd):\n"
                        "    if state['replaced'] and not state['failed'] and stat.S_ISDIR(os.fstat(fd).st_mode):\n"
                        "        state['failed'] = True\n"
                        "        raise OSError('simulated dir fsync failure')\n"
                        "    return orig_fsync(fd)\n"
                        "os.replace = wrapped_replace\n"
                        "os.fsync = wrapped_fsync\n"
                        f"compose_gen._cli(['commit-traces-identity', {str(seed_file)!r}])\n"
                    )
                    proc_fs = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", driver],
                        env=fs_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(proc_fs.returncode, 0)
                    self.assertIn("simulated dir fsync failure", proc_fs.stderr)
                    if has_prior:
                        self.assertEqual(state_path.read_text(encoding="utf-8"), prior_bytes)
                    else:
                        self.assertFalse(state_path.exists())

    def test_dl08_saved_string_false_preserved_on_scope_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "33333333-4444-4555-8666-777777777777"
            for idx, spelling in enumerate(("false", "0", "off")):
                with self.subTest(spelling=spelling):
                    case_root = root / f"spelling-{idx}"
                    case_root.mkdir()
                    env, deploy_dir = _isolated_env(case_root)
                    deploy_dir.mkdir(parents=True, mode=0o700)
                    state_path = deploy_dir / "deploy-state.json"
                    state_path.write_text(
                        json.dumps({"schema_version": 1, "values": {"traces.enabled": spelling, "traces.server_id": fixed_uuid}}) + "\n",
                        encoding="utf-8",
                    )
                    env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.scope=team"]])
                    script = (
                        'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                        'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                        'mkdir -p "$AUTHORITY_ROOT"; '
                        'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                        'dlwb_prepare_override --from-apply-stack --no-probe && '
                        'cp "$TMP_DIR/dlwb-state.json" "$3" && '
                        'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json" && '
                        'cp "$TMP_DIR/dlwb-state.json" "$4" && '
                        'dl06_run_compose_gen prepare-state "$TMP_DIR/dlwb-state.json" "$AUTHORITY_ROOT/dlwb-override.yml" --images-only --no-probe'
                    )
                    pre_doc_path = case_root / "pre-dlwb-state.json"
                    post_doc_path = case_root / "post-dlwb-state.json"
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(deploy_dir), str(pre_doc_path), str(post_doc_path)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    pre_vals = json.loads(pre_doc_path.read_text(encoding="utf-8"))["values"]
                    post_vals = json.loads(post_doc_path.read_text(encoding="utf-8"))["values"]
                    saved_vals = json.loads(state_path.read_text(encoding="utf-8"))["values"]
                    self.assertIs(pre_vals["traces.enabled"], False)
                    self.assertIs(post_vals["traces.enabled"], False)
                    self.assertIs(saved_vals["traces.enabled"], False)
                    self.assertEqual(post_vals["traces.scope"], "team")
                    self.assertEqual(saved_vals["traces.scope"], "team")
                    self.assertEqual(saved_vals["traces.server_id"], fixed_uuid)
                    override_txt = (deploy_dir / "secrets" / "mega2" / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertNotIn("MEGA_TRACES__ENABLED", override_txt)

    def test_dl08_no_edit_saved_false_round_trips_through_publish_override(self):
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "33333333-4444-4555-8666-777777777777"
            cases = (
                ("false_with_id", {"traces.enabled": "false", "traces.server_id": fixed_uuid}),
                ("false_without_id", {"traces.enabled": "false"}),
                ("zero_without_id", {"traces.enabled": "0"}),
                ("off_without_id", {"traces.enabled": "off"}),
            )
            for case_name, saved_values in cases:
                with self.subTest(case=case_name):
                    case_root = root / case_name
                    case_root.mkdir()
                    env, deploy_dir = _isolated_env(case_root)
                    deploy_dir.mkdir(parents=True, mode=0o700)
                    state_path = deploy_dir / "deploy-state.json"
                    original_bytes = (
                        json.dumps({"schema_version": 1, "values": saved_values}) + "\n"
                    ).encode("utf-8")
                    state_path.write_bytes(original_bytes)
                    expected_sha = hashlib.sha256(original_bytes).hexdigest()
                    override_path = deploy_dir / "secrets" / "mega2" / "dlwb-override.yml"
                    pub_dst = case_root / "published" / "dlwb-override.yml"
                    script = (
                        'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                        'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                        'mkdir -p "$AUTHORITY_ROOT"; '
                        'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                        'dlwb_prepare_override --from-apply-stack --no-probe && '
                        'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json" && '
                        'dl06_run_compose_gen prepare-state "$TMP_DIR/dlwb-state.json" "$AUTHORITY_ROOT/dlwb-override.yml" --images-only --no-probe'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(deploy_dir)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertEqual(state_path.read_bytes(), original_bytes)
                    override_txt = override_path.read_text(encoding="utf-8")
                    self.assertNotIn("MEGA_TRACES__ENABLED", override_txt)
                    self.assertNotIn("MEGA_TRACES__SERVER_ID", override_txt)
                    self.assertNotIn("MEGA_TRACES__SCOPE", override_txt)

                    with mock.patch.dict(os.environ, env, clear=True):
                        rc_chk = compose_gen._cli([
                            "dl08-state-check",
                            str(state_path),
                            "1",
                            expected_sha,
                            str(override_path),
                        ])
                        self.assertEqual(rc_chk, 0)
                        pub_out = _Stream()
                        with mock.patch.object(sys, "stdout", pub_out):
                            rc_pub = compose_gen._cli([
                                "dl08-publish-override",
                                str(state_path),
                                "1",
                                expected_sha,
                                str(override_path),
                                str(pub_dst),
                            ])
                    self.assertEqual(rc_pub, 0)
                    self.assertEqual(pub_out.text.strip(), "PUBLISHED")
                    self.assertEqual(pub_dst.read_bytes(), override_path.read_bytes())

    def test_dl08_no_edit_saved_uppercase_uuid_round_trips_through_preflight_and_publish(self):
        import hashlib

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            upper_uuid = "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"
            lower_uuid = upper_uuid.lower()
            env, deploy_dir = _isolated_env(root)
            deploy_dir.mkdir(parents=True, mode=0o700)
            state_path = deploy_dir / "deploy-state.json"
            original_bytes = (
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": upper_uuid}})
                + "\n"
            ).encode("utf-8")
            state_path.write_bytes(original_bytes)
            expected_sha = hashlib.sha256(original_bytes).hexdigest()
            override_path = deploy_dir / "secrets" / "mega2" / "dlwb-override.yml"
            pub_dst = root / "published" / "dlwb-override.yml"
            script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'mkdir -p "$AUTHORITY_ROOT"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe && '
                'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json" && '
                'dl06_run_compose_gen prepare-state "$TMP_DIR/dlwb-state.json" "$AUTHORITY_ROOT/dlwb-override.yml" --images-only --no-probe'
            )
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(deploy_dir)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(state_path.read_bytes(), original_bytes)
            override_txt = override_path.read_text(encoding="utf-8")
            self.assertIn(f'MEGA_TRACES__SERVER_ID: "{lower_uuid}"', override_txt)
            self.assertNotIn(upper_uuid, override_txt)

            with mock.patch.dict(os.environ, env, clear=True):
                rc_chk = compose_gen._cli([
                    "dl08-state-check",
                    str(state_path),
                    "1",
                    expected_sha,
                    str(override_path),
                ])
                self.assertEqual(rc_chk, 0)
                pub_out = _Stream()
                with mock.patch.object(sys, "stdout", pub_out):
                    rc_pub = compose_gen._cli([
                        "dl08-publish-override",
                        str(state_path),
                        "1",
                        expected_sha,
                        str(override_path),
                        str(pub_dst),
                    ])
            self.assertEqual(rc_pub, 0)
            self.assertEqual(pub_out.text.strip(), "PUBLISHED")
            self.assertEqual(pub_dst.read_bytes(), override_path.read_bytes())

    def test_dl08_mismatched_staged_override_fails_preflight_before_gateway_removal_or_wipe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "22222222-3333-4444-8555-666666666666"
            env, deploy_dir = _isolated_env(root)
            auth_dir = deploy_dir / "secrets" / "mega2"
            auth_dir.mkdir(parents=True, mode=0o700)
            wipe_log = root / "wipe-events.log"
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_cfg = {
                "services": {
                    "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                    "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                    "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                    "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                    "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                }
            }
            (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
            docker_sh = fake_bin / "docker"
            docker_sh.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [[ \"${1:-}\" == compose ]]; then\n"
                "  shift\n"
                "  files=()\n"
                "  while [[ $# -gt 0 ]]; do\n"
                "    case \"$1\" in\n"
                "      -f) files+=(\"$2\"); shift 2 ;;\n"
                "      -p) shift 2 ;;\n"
                "      config)\n"
                "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                f"        python3 -I -B -c 'import json,re,sys; base=json.load(open(sys.argv[1])); "
                "txt=\"\\n\".join(open(f,encoding=\"utf-8\").read() for f in sys.argv[2:] if \"dlwb-override\" in f); "
                "m_en=re.search(r\"MEGA_TRACES__ENABLED:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                "m_id=re.search(r\"MEGA_TRACES__SERVER_ID:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                "m_sc=re.search(r\"MEGA_TRACES__SCOPE:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                "env=base[\"services\"][\"mega2\"][\"environment\"]; "
                "m_en and env.__setitem__(\"MEGA_TRACES__ENABLED\", m_en.group(1)); "
                "m_id and env.__setitem__(\"MEGA_TRACES__SERVER_ID\", m_id.group(1)); "
                "m_sc and env.__setitem__(\"MEGA_TRACES__SCOPE\", m_sc.group(1)); "
                "print(json.dumps(base))' "
                f"{str(fake_bin / 'base.json')!r} \"${{files[@]}}\"; exit 0 ;;\n"
                "      down)\n"
                f"        echo \"docker_compose_down:$*\" >> {str(wipe_log)!r}\n"
                "        exit 0 ;;\n"
                "      up) exit 0 ;;\n"
                "      *) shift ;;\n"
                "    esac\n"
                "  done\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            docker_sh.chmod(0o755)
            curl_sh = fake_bin / "curl"
            curl_sh.write_text('#!/usr/bin/env bash\nprintf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n', encoding="utf-8")
            curl_sh.chmod(0o755)
            run_env = dict(env)
            run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
            (deploy_dir / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "prod"}}) + "\n",
                encoding="utf-8",
            )
            script = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=wipe; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'run_builder() { echo "unchanged"; }; '
                'dl_credentials() { '
                '  case "${1:-}" in '
                '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                '    stage-candidate) '
                '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                '  esac; '
                '}; '
                'dl06_stamp_scope_labels() { :; }; '
                'dl06_verify_final_labels() { :; }; '
                'dl06_validate_scope_evidence() { :; }; '
                'run_py() { :; }; '
                'dl06_write_scope_evidence() { :; }; '
                'prepare_host_volume_dirs() { :; }; '
                f'remove_our_gateway() {{ echo "remove_our_gateway" >> {str(wipe_log)!r}; return 0; }}; '
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "dl08-state-check" && -n "${DLWB_OVERRIDE_FILE:-}" && -f "$DLWB_OVERRIDE_FILE" ]]; then '
                '    python3 -I -B -c "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.write_text(p.read_text(encoding=\\"utf-8\\").replace(\\"\\\\\\"prod\\\\\\"\\", \\"\\\\\\"tampered\\\\\\"\\"), encoding=\\"utf-8\\")" "$DLWB_OVERRIDE_FILE"; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(deploy_dir), str(auth_dir), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=run_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("Staged override Traces configuration does not match committed deployment state", proc.stderr)
            self.assertFalse(wipe_log.exists(), wipe_log.read_text(encoding="utf-8") if wipe_log.exists() else "")
            self.assertFalse((auth_dir / "dlwb-override.yml").exists())

    def test_dl08_unicode_line_separators_round_trip_render_and_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"HOME": str(root)}
            for sep_name, sep_char in (("nel", "\u0085"), ("ls", "\u2028"), ("ps", "\u2029")):
                scope_value = f"team{sep_char}east"
                state = schema.load_state(
                    cli_values={"traces.enabled": True, "traces.scope": scope_value},
                    environ=env,
                )
                for images_only in (True, False):
                    with self.subTest(separator=sep_name, images_only=images_only):
                        rendered = compose_gen.render_state(state, images_only=images_only)
                        self.assertNotIn(sep_char, rendered)
                        compose_gen._dl08_verify_override_traces_against_state(
                            rendered.encode("utf-8"),
                            state["values"],
                        )
                        extracted = compose_gen._dl08_extract_mega2_env_from_override(rendered)
                        self.assertEqual(extracted.get("MEGA_TRACES__SCOPE"), scope_value)

    def test_dl08_cli_commit_error_emits_structured_json_no_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # (1) Unsafe symlink lock path always raises ConfigError in _dl08_commit_cli_traces -> JSON rc=2.
            sym_root = root / "symlink-lock"
            sym_root.mkdir()
            sym_env, sym_deploy = _isolated_env(sym_root)
            sym_deploy.mkdir(parents=True, mode=0o700)
            (sym_deploy / "deploy-state.json.lock").symlink_to(sym_root / "elsewhere.lock")
            proc_sym = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                env=sym_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_sym.returncode, 2, proc_sym.stdout + proc_sym.stderr)
            self.assertNotIn("Traceback", proc_sym.stdout + proc_sym.stderr)
            sym_err = json.loads(proc_sym.stderr)
            self.assertEqual(sym_err["error"]["code"], "UNSAFE_PATH")

            # (2) Read-only (0555) parent dir raises OSError (when non-root) -> structured JSON rc=2 with no traceback.
            ro_root = root / "readonly-parent"
            ro_root.mkdir()
            ro_locked = ro_root / "locked"
            ro_locked.mkdir(mode=0o755)
            ro_env, _ = _isolated_env(ro_root)
            ro_env["MEGA2_DEPLOY_DIR"] = str(ro_locked / "deploy")
            ro_locked.chmod(0o555)
            try:
                if os.geteuid() != 0:
                    proc_ro = subprocess.run(
                        ["bash", str(DEPLOY), "--set", "traces.enabled=true"],
                        env=ro_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_ro.returncode, 2, proc_ro.stdout + proc_ro.stderr)
                    self.assertNotIn("Traceback", proc_ro.stdout + proc_ro.stderr)
                    ro_err = json.loads(proc_ro.stderr)
                    self.assertEqual(ro_err["error"]["code"], "OPERATION_FAILED")
            finally:
                ro_locked.chmod(0o755)

    def test_dl08_publish_override_serializes_against_concurrent_commit_and_first_creation(self):
        import hashlib
        import stat as _stat
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "22222222-3333-4444-8555-666666666666"

            def _make_fake_env(case_root):
                env, deploy_dir = _isolated_env(case_root)
                auth_dir = deploy_dir / "secrets" / "mega2"
                auth_dir.mkdir(parents=True, mode=0o700)
                fake_bin = case_root / "fake-bin"
                fake_bin.mkdir()
                base_cfg = {
                    "services": {
                        "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                        "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                        "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                        "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                        "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                    }
                }
                (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
                docker_sh = fake_bin / "docker"
                docker_sh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    "if [[ \"${1:-}\" == compose ]]; then\n"
                    "  shift\n"
                    "  files=()\n"
                    "  while [[ $# -gt 0 ]]; do\n"
                    "    case \"$1\" in\n"
                    "      -f) files+=(\"$2\"); shift 2 ;;\n"
                    "      -p) shift 2 ;;\n"
                    "      config)\n"
                    "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                    f"        python3 -I -B -c 'import json,re,sys; base=json.load(open(sys.argv[1])); "
                    "txt=\"\\n\".join(open(f,encoding=\"utf-8\").read() for f in sys.argv[2:] if \"dlwb-override\" in f); "
                    "m_en=re.search(r\"MEGA_TRACES__ENABLED:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "m_id=re.search(r\"MEGA_TRACES__SERVER_ID:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "m_sc=re.search(r\"MEGA_TRACES__SCOPE:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                    "env=base[\"services\"][\"mega2\"][\"environment\"]; "
                    "m_en and env.__setitem__(\"MEGA_TRACES__ENABLED\", m_en.group(1)); "
                    "m_id and env.__setitem__(\"MEGA_TRACES__SERVER_ID\", m_id.group(1)); "
                    "m_sc and env.__setitem__(\"MEGA_TRACES__SCOPE\", m_sc.group(1)); "
                    "print(json.dumps(base))' "
                    f"{str(fake_bin / 'base.json')!r} \"${{files[@]}}\"; exit 0 ;;\n"
                    "      up) exit 0 ;;\n"
                    "      *) shift ;;\n"
                    "    esac\n"
                    "  done\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                docker_sh.chmod(0o755)
                curl_sh = fake_bin / "curl"
                curl_sh.write_text('#!/usr/bin/env bash\nprintf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n', encoding="utf-8")
                curl_sh.chmod(0o755)
                run_env = dict(env)
                run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
                return run_env, deploy_dir, auth_dir

            def _apply_body(commit_staged_snippet):
                return (
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                    'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                    'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                    'run_builder() { echo "unchanged"; }; '
                    'dl_credentials() { '
                    '  case "${1:-}" in '
                    '    preflight|verify-staged|finalize-staged|check-wiped) return 0 ;; '
                    '    commit-staged) '
                    f'      {commit_staged_snippet} '
                    '      return 0 ;; '
                    '    stage-candidate) '
                    '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                    '  esac; '
                    '}; '
                    'dl06_stamp_scope_labels() { :; }; '
                    'dl06_verify_final_labels() { :; }; '
                    'dl06_validate_scope_evidence() { :; }; '
                    'run_py() { :; }; '
                    'dl06_write_scope_evidence() { :; }; '
                    'prepare_host_volume_dirs() { :; }; '
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )

            # (1) Codex P1-1 reproduction: concurrent CLI scope=new completes during commit-staged.
            c1_root = root / "concurrent-during-commit-staged"
            c1_root.mkdir()
            c1_env, c1_deploy, c1_auth = _make_fake_env(c1_root)
            (c1_deploy / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "old"}}) + "\n",
                encoding="utf-8",
            )
            cli_update_cmd = f'env -u TMPDIR bash "{DEPLOY}" --set "deployment.deploy_dir=$DEPLOY_DIR" --set "traces.scope=new" >/dev/null;'
            proc_c1 = subprocess.run(
                ["bash", "-c", _apply_body(cli_update_cmd), "bash", str(DEPLOY), str(c1_deploy), str(c1_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=c1_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc_c1.returncode, 0, proc_c1.stdout + proc_c1.stderr)
            self.assertIn("Saved deployment state changed concurrently before publication", proc_c1.stderr)
            self.assertFalse((c1_auth / "dlwb-override.yml").exists())
            saved_c1 = json.loads((c1_deploy / "deploy-state.json").read_text(encoding="utf-8"))["values"]
            self.assertEqual(saved_c1["traces.scope"], "new")
            self.assertEqual(saved_c1["traces.server_id"], fixed_uuid)

            # (2) Concurrent first creation during commit-staged when wizard started absent-disabled.
            c2_root = root / "concurrent-first-create-during-commit-staged"
            c2_root.mkdir()
            c2_env, c2_deploy, c2_auth = _make_fake_env(c2_root)
            cli_create_cmd = f'env -u TMPDIR bash "{DEPLOY}" --set "deployment.deploy_dir=$DEPLOY_DIR" --set "traces.enabled=true" >/dev/null;'
            proc_c2 = subprocess.run(
                ["bash", "-c", _apply_body(cli_create_cmd), "bash", str(DEPLOY), str(c2_deploy), str(c2_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=c2_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc_c2.returncode, 0, proc_c2.stdout + proc_c2.stderr)
            self.assertIn("Saved deployment state changed concurrently before publication", proc_c2.stderr)
            self.assertFalse((c2_auth / "dlwb-override.yml").exists())
            saved_c2 = json.loads((c2_deploy / "deploy-state.json").read_text(encoding="utf-8"))["values"]
            self.assertIs(saved_c2["traces.enabled"], True)
            self.assertTrue(UUID(saved_c2["traces.server_id"]).int)

            # (2b) Late first creation after commit-staged (right at dl08-publish-override)
            #      still serializes and fails closed with no stale dlwb-override.yml published.
            c2b_root = root / "late-first-create-at-publish"
            c2b_root.mkdir()
            c2b_env, c2b_deploy, c2b_auth = _make_fake_env(c2b_root)
            late_hook = (
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "dl08-publish-override" ]]; then '
                f'    env -u TMPDIR bash "{DEPLOY}" --set "deployment.deploy_dir=$DEPLOY_DIR" --set "traces.enabled=true" >/dev/null; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
            )
            proc_c2b = subprocess.run(
                ["bash", "-c", f'{_apply_body("").replace("apply_stack", late_hook + "apply_stack")}', "bash", str(DEPLOY), str(c2b_deploy), str(c2b_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=c2b_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc_c2b.returncode, 0, proc_c2b.stdout + proc_c2b.stderr)
            self.assertIn("Saved deployment state changed concurrently before publication", proc_c2b.stderr)
            self.assertFalse((c2b_auth / "dlwb-override.yml").exists())
            saved_c2b = json.loads((c2b_deploy / "deploy-state.json").read_text(encoding="utf-8"))["values"]
            self.assertIs(saved_c2b["traces.enabled"], True)
            self.assertTrue(UUID(saved_c2b["traces.server_id"]).int)

            # (3) Direct dl08-publish-override holds locked_saved_state across check + replacement,
            #     and preserves zero-lock absent-disabled fast path.
            fast_root = root / "direct-fast-path"
            fast_root.mkdir()
            fast_deploy = fast_root / "deploy"
            fast_src = fast_root / "staged.yml"
            fast_dst = fast_root / "out" / "dlwb-override.yml"
            fast_src.write_text("services:\n  mega2: {}\n", encoding="utf-8")
            fast_out = _Stream()
            with mock.patch.object(sys, "stdout", fast_out):
                rc_fast = compose_gen._cli([
                    "dl08-publish-override",
                    str(fast_deploy / "deploy-state.json"),
                    "0",
                    "",
                    str(fast_src),
                    str(fast_dst),
                ])
            self.assertEqual(rc_fast, 0)
            self.assertEqual(fast_out.text.strip(), "PUBLISHED")
            self.assertEqual(fast_dst.read_bytes(), fast_src.read_bytes())
            self.assertEqual(_stat.S_IMODE(fast_dst.stat().st_mode), 0o600)
            self.assertFalse((fast_deploy / "deploy-state.json").exists())
            self.assertFalse((fast_deploy / "deploy-state.json.lock").exists())

            # (3b) Direct absent-initial locked race: first writer holds locked_saved_state before
            #      deploy-state.json exists and creates state; dl08-publish-override waits and aborts.
            abs_lock_root = root / "direct-absent-locked-race"
            abs_lock_root.mkdir()
            abs_lock_deploy = abs_lock_root / "deploy"
            abs_lock_deploy.mkdir()
            abs_lock_state_path = abs_lock_deploy / "deploy-state.json"
            abs_lock_src = abs_lock_root / "staged.yml"
            abs_lock_dst = abs_lock_root / "out" / "dlwb-override.yml"
            abs_lock_src.write_text("services:\n  mega2: {}\n", encoding="utf-8")
            abs_held_ready = threading.Event()
            abs_release_holder = threading.Event()

            def _abs_holder():
                with schema.locked_saved_state(abs_lock_state_path, environ={}) as target:
                    abs_held_ready.set()
                    abs_release_holder.wait(timeout=10)
                    new_bytes = json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid}}).encode("utf-8") + b"\n"
                    schema._dl08_atomic_write_bytes(target, new_bytes, mode=0o600)

            t_abs = threading.Thread(target=_abs_holder)
            t_abs.start()
            self.assertTrue(abs_held_ready.wait(timeout=5))
            abs_pub_err = {}

            def _abs_release_soon():
                import time
                time.sleep(0.1)
                abs_release_holder.set()

            t_abs_rel = threading.Thread(target=_abs_release_soon)
            t_abs_rel.start()
            try:
                with self.assertRaises(schema.ConfigError) as abs_pub_ctx:
                    compose_gen._cli([
                        "dl08-publish-override",
                        str(abs_lock_state_path),
                        "0",
                        "",
                        str(abs_lock_src),
                        str(abs_lock_dst),
                    ])
                abs_pub_err["code"] = abs_pub_ctx.exception.code
            finally:
                t_abs.join(timeout=5)
                t_abs_rel.join(timeout=5)
            self.assertEqual(abs_pub_err.get("code"), "CONCURRENT_STATE_MODIFICATION")
            self.assertFalse(abs_lock_dst.exists())

            lock_root = root / "direct-locked-race"
            lock_root.mkdir()
            lock_deploy = lock_root / "deploy"
            lock_deploy.mkdir()
            lock_state_path = lock_deploy / "deploy-state.json"
            init_bytes = json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "old"}}).encode("utf-8") + b"\n"
            lock_state_path.write_bytes(init_bytes)
            init_sha = hashlib.sha256(init_bytes).hexdigest()
            lock_src = lock_root / "staged.yml"
            lock_dst = lock_root / "out" / "dlwb-override.yml"
            lock_src.write_text("services:\n  mega2: {}\n", encoding="utf-8")
            held_ready = threading.Event()
            release_holder = threading.Event()

            def _holder():
                with schema.locked_saved_state(lock_state_path, environ={}) as target:
                    held_ready.set()
                    release_holder.wait(timeout=10)
                    new_bytes = json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "concurrent"}}).encode("utf-8") + b"\n"
                    schema._dl08_atomic_write_bytes(target, new_bytes, mode=0o600)

            t = threading.Thread(target=_holder)
            t.start()
            self.assertTrue(held_ready.wait(timeout=5))
            pub_err = {}

            def _release_soon():
                import time
                time.sleep(0.1)
                release_holder.set()

            t_rel = threading.Thread(target=_release_soon)
            t_rel.start()
            try:
                with self.assertRaises(schema.ConfigError) as pub_ctx:
                    compose_gen._cli([
                        "dl08-publish-override",
                        str(lock_state_path),
                        "1",
                        init_sha,
                        str(lock_src),
                        str(lock_dst),
                    ])
                pub_err["code"] = pub_ctx.exception.code
            finally:
                t.join(timeout=5)
                t_rel.join(timeout=5)
            self.assertEqual(pub_err.get("code"), "CONCURRENT_STATE_MODIFICATION")
            self.assertFalse(lock_dst.exists())

    def test_dl08_publish_override_unexpected_ack_fails_closed_and_enters_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "22222222-3333-4444-8555-666666666666"
            env, deploy_dir = _isolated_env(root)
            auth_dir = deploy_dir / "secrets" / "mega2"
            auth_dir.mkdir(parents=True, mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_cfg = {
                "services": {
                    "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                    "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                    "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                    "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                    "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                }
            }
            (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
            docker_sh = fake_bin / "docker"
            docker_sh.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [[ \"${1:-}\" == compose ]]; then\n"
                "  shift\n"
                "  files=()\n"
                "  while [[ $# -gt 0 ]]; do\n"
                "    case \"$1\" in\n"
                "      -f) files+=(\"$2\"); shift 2 ;;\n"
                "      -p) shift 2 ;;\n"
                "      config)\n"
                "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                f"        python3 -I -B -c 'import json,re,sys; base=json.load(open(sys.argv[1])); "
                "txt=\"\\n\".join(open(f,encoding=\"utf-8\").read() for f in sys.argv[2:] if \"dlwb-override\" in f); "
                "m_en=re.search(r\"MEGA_TRACES__ENABLED:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                "m_id=re.search(r\"MEGA_TRACES__SERVER_ID:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                "m_sc=re.search(r\"MEGA_TRACES__SCOPE:\\s*\\\"([^\\\"]+)\\\"\", txt); "
                "env=base[\"services\"][\"mega2\"][\"environment\"]; "
                "m_en and env.__setitem__(\"MEGA_TRACES__ENABLED\", m_en.group(1)); "
                "m_id and env.__setitem__(\"MEGA_TRACES__SERVER_ID\", m_id.group(1)); "
                "m_sc and env.__setitem__(\"MEGA_TRACES__SCOPE\", m_sc.group(1)); "
                "print(json.dumps(base))' "
                f"{str(fake_bin / 'base.json')!r} \"${{files[@]}}\"; exit 0 ;;\n"
                "      up) exit 0 ;;\n"
                "      *) shift ;;\n"
                "    esac\n"
                "  done\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            docker_sh.chmod(0o755)
            curl_sh = fake_bin / "curl"
            curl_sh.write_text('#!/usr/bin/env bash\nprintf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n', encoding="utf-8")
            curl_sh.chmod(0o755)
            run_env = dict(env)
            run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
            (deploy_dir / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_uuid, "traces.scope": "old"}}) + "\n",
                encoding="utf-8",
            )
            # Seed a prior published override so we verify recovery restores it instead of overwriting with stale override.
            prior_dlwb = auth_dir / "dlwb-override.yml"
            prior_dlwb_text = "# prior-published-dlwb\n"
            prior_dlwb.write_text(prior_dlwb_text, encoding="utf-8")
            prior_dlwb.chmod(0o600)

            script = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'run_builder() { echo "unchanged"; }; '
                'dl_credentials() { '
                '  case "${1:-}" in '
                '    preflight|verify-staged|commit-staged|finalize-staged|check-wiped) return 0 ;; '
                '    stage-candidate) '
                '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}"; return 0 ;; '
                '  esac; '
                '}; '
                'dl06_stamp_scope_labels() { :; }; '
                'dl06_verify_final_labels() { :; }; '
                'dl06_validate_scope_evidence() { :; }; '
                'run_py() { :; }; '
                'dl06_write_scope_evidence() { :; }; '
                'prepare_host_volume_dirs() { :; }; '
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "dl08-publish-override" ]]; then '
                '    orig_dl06_run_compose_gen "$@"; '
                f'    env -u TMPDIR bash "{DEPLOY}" --set "deployment.deploy_dir=$DEPLOY_DIR" --set "traces.scope=newer" >/dev/null; '
                '    printf "EXTRA_ACK_LINE\\n"; '
                '    return 0; '
                '  fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(deploy_dir), str(auth_dir), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                env=run_env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("unexpected confirmation", proc.stderr)
            self.assertEqual(prior_dlwb.read_text(encoding="utf-8"), prior_dlwb_text)
            saved_vals = json.loads((deploy_dir / "deploy-state.json").read_text(encoding="utf-8"))["values"]
            self.assertEqual(saved_vals["traces.scope"], "newer")
            self.assertEqual(saved_vals["traces.server_id"], fixed_uuid)

    def test_dl08_mixed_unset_and_set_commits_atomically_and_preserves_state_on_oserror(self):
        schema._dl08_install_app_hooks()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            env.pop("MEGA2_DEPLOY_DIR", None)
            cfg = root / "traces-cfg.json"
            cfg.write_text(
                json.dumps(
                    {
                        "deployment": {"deploy_dir": str(deploy_dir)},
                        "traces": {"enabled": True, "scope": "alpha"},
                    }
                ),
                encoding="utf-8",
            )
            out_seed = _Stream()
            err_seed = _Stream()
            rc_seed = app.cli_main(["--config", str(cfg)], environ=env, stdout=out_seed, stderr=err_seed)
            self.assertEqual(rc_seed, 0, err_seed.text)
            state_path = deploy_dir / "deploy-state.json"
            self.assertTrue(state_path.is_file())
            before_bytes = state_path.read_bytes()
            before_vals = json.loads(before_bytes.decode("utf-8"))["values"]
            self.assertIs(before_vals["traces.enabled"], True)
            self.assertEqual(before_vals["traces.scope"], "alpha")
            self.assertTrue(UUID(before_vals["traces.server_id"]).int)

            # (1) OSError on deploy-state.json atomic write leaves original file byte-for-byte unchanged.
            orig_atomic_write = schema._dl08_atomic_write_bytes

            def _fail_state_write(target_path, payload, mode=0o600, *, on_replaced=None):
                if Path(target_path) == state_path:
                    raise OSError("simulated atomic write failure")
                return orig_atomic_write(target_path, payload, mode=mode, on_replaced=on_replaced)

            out_fail = _Stream()
            err_fail = _Stream()
            with mock.patch.object(schema, "_dl08_atomic_write_bytes", side_effect=_fail_state_write):
                rc_fail = app.cli_main(
                    [
                        "--set",
                        f"deployment.deploy_dir={deploy_dir}",
                        "--unset",
                        "traces.scope",
                        "--set",
                        "traces.enabled=false",
                    ],
                    environ=env,
                    stdout=out_fail,
                    stderr=err_fail,
                )
            self.assertEqual(rc_fail, 2, err_fail.text)
            self.assertEqual(json.loads(err_fail.text)["error"]["code"], "OPERATION_FAILED")
            self.assertEqual(state_path.read_bytes(), before_bytes)

            # (2) Unwrapped write succeeds in exactly ONE atomic write across ALL targets.
            writes = []

            def _counting_write(target_path, payload, mode=0o600, *, on_replaced=None):
                writes.append(Path(target_path))
                return orig_atomic_write(target_path, payload, mode=mode, on_replaced=on_replaced)

            out_ok = _Stream()
            err_ok = _Stream()
            with mock.patch.object(schema, "_dl08_atomic_write_bytes", side_effect=_counting_write):
                rc_ok = app.cli_main(
                    [
                        "--set",
                        f"deployment.deploy_dir={deploy_dir}",
                        "--unset",
                        "traces.scope",
                        "--set",
                        "traces.enabled=false",
                    ],
                    environ=env,
                    stdout=out_ok,
                    stderr=err_ok,
                )
            self.assertEqual(rc_ok, 0, err_ok.text)
            self.assertEqual(writes, [state_path])
            after_vals = json.loads(state_path.read_text(encoding="utf-8"))["values"]
            self.assertIs(after_vals["traces.enabled"], False)
            self.assertNotIn("traces.scope", after_vals)
            self.assertEqual(after_vals["traces.server_id"], before_vals["traces.server_id"])

            # (3) Codex P1-2: Swapping --config A -> B at entry to _dl08_commit_cli_traces
            #     still commits both unset + set to A in ONE write and never touches B.
            dir_a = root / "swap-a"
            dir_b = root / "swap-b"
            dir_a.mkdir()
            dir_b.mkdir()
            swap_cfg = root / "swap-cfg.json"
            swap_cfg.write_text(
                json.dumps(
                    {
                        "deployment": {"deploy_dir": str(dir_a)},
                        "traces": {"enabled": True, "scope": "alpha"},
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                app.cli_main(["--config", str(swap_cfg)], environ=env, stdout=_Stream(), stderr=_Stream()),
                0,
            )
            state_a = dir_a / "deploy-state.json"
            state_b = dir_b / "deploy-state.json"
            before_a_vals = json.loads(state_a.read_text(encoding="utf-8"))["values"]
            swap_cfg.write_text(json.dumps({"deployment": {"deploy_dir": str(dir_a)}}), encoding="utf-8")

            orig_commit_cli_traces = schema._dl08_commit_cli_traces
            swap_writes = []

            def _swap_and_commit(*c_args, **c_kwargs):
                swap_cfg.write_text(json.dumps({"deployment": {"deploy_dir": str(dir_b)}}), encoding="utf-8")
                return orig_commit_cli_traces(*c_args, **c_kwargs)

            def _count_all_writes(target_path, payload, mode=0o600, *, on_replaced=None):
                swap_writes.append(Path(target_path))
                return orig_atomic_write(target_path, payload, mode=mode, on_replaced=on_replaced)

            out_swap = _Stream()
            err_swap = _Stream()
            with mock.patch.object(schema, "_dl08_commit_cli_traces", side_effect=_swap_and_commit), mock.patch.object(
                schema, "_dl08_atomic_write_bytes", side_effect=_count_all_writes
            ):
                rc_swap = app.cli_main(
                    ["--config", str(swap_cfg), "--unset", "traces.scope", "--set", "traces.enabled=false"],
                    environ=env,
                    stdout=out_swap,
                    stderr=err_swap,
                )
            self.assertEqual(rc_swap, 0, err_swap.text)
            self.assertEqual(swap_writes, [state_a])
            self.assertFalse(state_b.exists())
            self.assertFalse((dir_b / "deploy-state.json.lock").exists())
            after_a_vals = json.loads(state_a.read_text(encoding="utf-8"))["values"]
            self.assertIs(after_a_vals["traces.enabled"], False)
            self.assertNotIn("traces.scope", after_a_vals)
            self.assertEqual(after_a_vals["traces.server_id"], before_a_vals["traces.server_id"])

            # (4) Inconsistent deferred unset target is rejected before ANY write occurs.
            mismatch_writes = []
            before_a_bytes = state_a.read_bytes()

            def _mismatch_commit(*c_args, **c_kwargs):
                c_kwargs["deferred_unsets"] = [(state_b, ("traces.scope",), env, None)]
                return orig_commit_cli_traces(*c_args, **c_kwargs)

            def _count_mismatch_writes(target_path, payload, mode=0o600, *, on_replaced=None):
                mismatch_writes.append(Path(target_path))
                return orig_atomic_write(target_path, payload, mode=mode, on_replaced=on_replaced)

            out_mm = _Stream()
            err_mm = _Stream()
            with mock.patch.object(schema, "_dl08_commit_cli_traces", side_effect=_mismatch_commit), mock.patch.object(
                schema, "_dl08_atomic_write_bytes", side_effect=_count_mismatch_writes
            ):
                rc_mm = app.cli_main(
                    ["--set", f"deployment.deploy_dir={dir_a}", "--set", "traces.enabled=true"],
                    environ=env,
                    stdout=out_mm,
                    stderr=err_mm,
                )
            self.assertEqual(rc_mm, 2, err_mm.text)
            self.assertEqual(mismatch_writes, [])
            self.assertEqual(state_a.read_bytes(), before_a_bytes)
            self.assertFalse(state_b.exists())

    def test_dl08_sigterm_during_commit_recovers_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            uuid_a = "22222222-3333-4444-8555-666666666666"
            uuid_b = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
            prior_a = json.dumps(
                {
                    "schema_version": 1,
                    "values": {
                        "traces.enabled": True,
                        "traces.server_id": uuid_a,
                        "traces.scope": "alpha",
                    },
                }
            ) + "\n"
            conc_c = json.dumps(
                {
                    "schema_version": 1,
                    "values": {
                        "traces.enabled": True,
                        "traces.server_id": uuid_b,
                        "traces.scope": "concurrent-winner",
                    },
                }
            ) + "\n"

            def _make_fake_env(case_root):
                env, deploy_dir = _isolated_env(case_root)
                auth_dir = deploy_dir / "secrets" / "mega2"
                auth_dir.mkdir(parents=True, mode=0o700)
                fake_bin = case_root / "fake-bin"
                fake_bin.mkdir()
                base_cfg = {
                    "services": {
                        "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                        "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                        "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                        "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                        "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "trunk", "MEGA_GIT__PUSH_AUTH": "none"}},
                    }
                }
                (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
                docker_sh = fake_bin / "docker"
                docker_sh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    "if [[ \"${1:-}\" == compose ]]; then\n"
                    "  shift\n"
                    "  while [[ $# -gt 0 ]]; do\n"
                    "    case \"$1\" in\n"
                    "      -f|-p) shift 2 ;;\n"
                    "      config)\n"
                    "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                    f"        python3 -I -B -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))))' {str(fake_bin / 'base.json')!r}; exit 0 ;;\n"
                    "      *) shift ;;\n"
                    "    esac\n"
                    "  done\n"
                    "  exit 0\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="utf-8",
                )
                docker_sh.chmod(0o755)
                run_env = dict(env)
                run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
                return run_env, deploy_dir, auth_dir

            driver_py = root / "sigterm_commit_driver.py"
            driver_py.write_text(
                "import os, pathlib, signal, sys\n"
                "runtime_dir = sys.argv[1]\n"
                "stage = sys.argv[2]\n"
                "marker_file = pathlib.Path(sys.argv[3])\n"
                "cli_args = sys.argv[4:]\n"
                "sys.path.insert(0, runtime_dir)\n"
                "from deploy_local.py import compose_gen, options_schema\n"
                "orig_write = options_schema._dl08_atomic_write_bytes\n"
                "def _state_scope(path):\n"
                "    p = pathlib.Path(path)\n"
                "    if not p.exists():\n"
                "        return 'absent'\n"
                "    import json\n"
                "    return json.loads(p.read_text(encoding='utf-8')).get('values', {}).get('traces.scope', '')\n"
                "def wrapped_write(target_path, payload, mode=0o600, *, on_replaced=None):\n"
                "    name = pathlib.Path(target_path).name\n"
                "    if name == 'deploy-state.json':\n"
                "        if stage == 'before-replace':\n"
                "            marker_file.write_text(f'killed-before-replace:{_state_scope(target_path)}', encoding='utf-8')\n"
                "            os.kill(os.getpid(), signal.SIGTERM)\n"
                "        def wrapped_on_replaced():\n"
                "            if on_replaced is not None:\n"
                "                on_replaced()\n"
                "            if stage == 'after-replace-before-on-commit':\n"
                "                marker_file.write_text(f'killed-after-replace-before-on-commit:{_state_scope(target_path)}', encoding='utf-8')\n"
                "                os.kill(os.getpid(), signal.SIGTERM)\n"
                "        return orig_write(target_path, payload, mode=mode, on_replaced=wrapped_on_replaced)\n"
                "    if name == 'dl08-commit-meta.json' and stage == 'before-meta-out':\n"
                "        marker_file.write_text(f'killed-before-meta-out:{_state_scope(state_target)}', encoding='utf-8')\n"
                "        os.kill(os.getpid(), signal.SIGTERM)\n"
                "    return orig_write(target_path, payload, mode=mode, on_replaced=on_replaced)\n"
                "state_target = None\n"
                "orig_persist = options_schema.dl08_persist_traces_identity\n"
                "def wrapped_persist(state, saved_path=None, environ=None, **kw):\n"
                "    global state_target\n"
                "    from deploy_local.py import config_loader\n"
                "    vals = state.get('values') or {}\n"
                "    if saved_path is not None:\n"
                "        state_target = pathlib.Path(saved_path)\n"
                "    elif vals.get('deployment.deploy_dir'):\n"
                "        state_target = pathlib.Path(str(vals['deployment.deploy_dir'])) / config_loader.DEFAULT_STATE_FILENAME\n"
                "    else:\n"
                "        state_target = config_loader.resolve_saved_state_path(environ=environ or os.environ)\n"
                "    return orig_persist(state, saved_path=saved_path, environ=environ, **kw)\n"
                "options_schema.dl08_persist_traces_identity = wrapped_persist\n"
                "options_schema._dl08_atomic_write_bytes = wrapped_write\n"
                "raise SystemExit(compose_gen._cli(['commit-traces-identity', *cli_args]))\n",
                encoding="utf-8",
            )

            def _apply_body(hook_snippet):
                return (
                    'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                    'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                    'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                    'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                    'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                    'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                    'run_builder() { echo "unchanged"; }; '
                    'dl_credentials() { return 0; }; '
                    'dl06_stamp_scope_labels() { :; }; '
                    'dl06_verify_final_labels() { :; }; '
                    'dl06_validate_scope_evidence() { :; }; '
                    'run_py() { :; }; '
                    'dl06_write_scope_evidence() { :; }; '
                    'prepare_host_volume_dirs() { :; }; '
                    f'{hook_snippet} '
                    + _FAKE_AUTHORITY
                    + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
                )

            cases = (
                ("before-replace", True, False),
                ("before-replace", False, False),
                ("after-replace-before-on-commit", True, False),
                ("after-replace-before-on-commit", False, False),
                ("before-meta-out", True, False),
                ("before-meta-out", False, False),
                ("before-meta-out", True, True),
            )
            for idx, (stage, has_prior, concurrent_after) in enumerate(cases):
                with self.subTest(idx=idx, stage=stage, has_prior=has_prior, concurrent_after=concurrent_after):
                    case_root = root / f"sigterm-{idx}-{stage}"
                    case_root.mkdir()
                    case_env, case_deploy, case_auth = _make_fake_env(case_root)
                    state_path = case_deploy / "deploy-state.json"
                    if has_prior:
                        state_path.write_text(prior_a, encoding="utf-8")
                        case_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.scope=beta"]])
                    else:
                        case_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"], ["set", "traces.scope=beta"]])
                    marker_file = case_root / "killed.marker"
                    case_env["SIGTERM_DRIVER"] = str(driver_py)
                    case_env["SIGTERM_STAGE"] = stage
                    case_env["SIGTERM_MARKER"] = str(marker_file)
                    case_env["CONC_PAYLOAD"] = conc_c
                    concurrent_snippet = (
                        'if [[ "$SIGTERM_CONC" == "1" ]]; then '
                        '  python3 -I -B -c "import os,pathlib,sys; pathlib.Path(sys.argv[1]).write_text(os.environ[\'CONC_PAYLOAD\'], encoding=\\"utf-8\\")" "$DEPLOY_DIR/deploy-state.json"; '
                        'fi; '
                    )
                    case_env["SIGTERM_CONC"] = "1" if concurrent_after else "0"
                    hook = (
                        'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                        'dl06_run_compose_gen() { '
                        '  if [[ "${1:-}" == "commit-traces-identity" ]]; then '
                        '    dl_ensure_modules; '
                        '    local rc=0; '
                        '    python3 -I -B "$SIGTERM_DRIVER" "$SCRIPT_RUNTIME_DIR" "$SIGTERM_STAGE" "$SIGTERM_MARKER" "${@:2}" || rc=$?; '
                        f'   {concurrent_snippet}'
                        '    return "$rc"; '
                        '  fi; '
                        '  orig_dl06_run_compose_gen "$@"; '
                        '}; '
                    )
                    proc = subprocess.run(
                        ["bash", "-c", _apply_body(hook), "bash", str(DEPLOY), str(case_deploy), str(case_auth), str(ROOT / "linux-storage-only-compose.yml"), str(ROOT)],
                        env=case_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("Could not commit Traces server identity", proc.stderr)
                    expected_observed = ("alpha" if has_prior else "absent") if stage == "before-replace" else "beta"
                    self.assertEqual(marker_file.read_text(encoding="utf-8"), f"killed-{stage}:{expected_observed}")
                    self.assertFalse((case_auth / "dlwb-override.yml").exists())
                    if concurrent_after:
                        self.assertEqual(state_path.read_text(encoding="utf-8"), conc_c)
                    elif has_prior:
                        self.assertEqual(state_path.read_text(encoding="utf-8"), prior_a)
                    else:
                        self.assertFalse(state_path.exists())
                        if stage == "before-replace":
                            self.assertFalse((case_deploy / ".dl08-traces-gen").exists())

    def test_dl08_external_megaui_requires_cedar_enforce_separately_from_external_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            schema_env = {"HOME": tmp}

            # Local megaui keeps cedar.enforcement=shadow support intact.
            local_shadow = schema.load_state(
                cli_values={"deployment.mode": "megaui", "access.scope": "local", "cedar.enforcement": "shadow"},
                environ=schema_env,
            )
            self.assertEqual(local_shadow["values"]["cedar.enforcement"], "shadow")
            self.assertEqual(compose_gen.dl08_feature_env(local_shadow)["MEGA_CEDAR__ENFORCEMENT"], "shadow")

            # External ingress megaui (local PostgreSQL) defaults unconfigured cedar.enforcement to enforce.
            ext_default = schema.load_state(
                cli_values={"deployment.mode": "megaui", "access.scope": "external"},
                environ=schema_env,
            )
            self.assertEqual(ext_default["values"]["cedar.enforcement"], "enforce")
            self.assertEqual(ext_default["value_states"]["cedar.enforcement"], "auto")
            self.assertEqual(ext_default["provenance"]["cedar.enforcement"], "default")
            self.assertEqual(compose_gen.dl08_feature_env(ext_default)["MEGA_CEDAR__ENFORCEMENT"], "enforce")
            full_model = compose_gen.build_model(ext_default)
            self.assertEqual(full_model["services"]["mega2"]["environment"]["MEGA_CEDAR__ENFORCEMENT"], "enforce")
            self.assertEqual(full_model["services"]["mega2"]["environment"]["MEGA_MONOREPO__PUSH_POLICY"], "review")
            img_yaml = compose_gen.render_state(ext_default, images_only=True)
            self.assertIn('MEGA_CEDAR__ENFORCEMENT: "enforce"', img_yaml)
            self.assertNotIn('MEGA_CEDAR__ENFORCEMENT: "shadow"', img_yaml)
            self.assertNotIn('MEGA_CEDAR__ENFORCEMENT: "off"', img_yaml)

            # Even if a raw state bypasses derivation, dl08_feature_env / _dl08_overlay_feature_model never emit shadow/off.
            bypassed_state = {
                "values": {
                    "deployment.mode": "megaui",
                    "access.scope": "external",
                    "database.mode": "local",
                    "cedar.enforcement": "shadow",
                    "monorepo.push_policy": "review",
                },
                "value_states": {"cedar.enforcement": "explicit", "monorepo.push_policy": "explicit"},
            }
            self.assertEqual(compose_gen.dl08_feature_env(bypassed_state)["MEGA_CEDAR__ENFORCEMENT"], "enforce")
            overlaid = compose_gen._dl08_overlay_feature_model(
                {"services": {"mega2": {"environment": {"MEGA_CEDAR__ENFORCEMENT": "shadow"}}}},
                bypassed_state,
            )
            self.assertEqual(overlaid["services"]["mega2"]["environment"]["MEGA_CEDAR__ENFORCEMENT"], "enforce")

            # Explicit shadow or off in external megaui is rejected in derivation and CLI before writing.
            for bad_enf in ("shadow", "off"):
                with self.subTest(derivation_refuse=bad_enf):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(
                            cli_values={
                                "deployment.mode": "megaui",
                                "access.scope": "external",
                                "cedar.enforcement": bad_enf,
                            },
                            environ=schema_env,
                        )
                    self.assertEqual(caught.exception.code, "CEDAR_POLICY_CONFLICT")
                    self.assertEqual(caught.exception.key, "cedar.enforcement")

                    cli_bad = subprocess.run(
                        [
                            "bash",
                            str(DEPLOY),
                            "--mode",
                            "megaui",
                            "--set",
                            "access.scope=external",
                            "--set",
                            f"cedar.enforcement={bad_enf}",
                            "--print-config",
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    self.assertEqual(cli_bad.returncode, 2, cli_bad.stdout + cli_bad.stderr)
                    self.assertEqual(json.loads(cli_bad.stderr)["error"]["code"], "CEDAR_POLICY_CONFLICT")
                    self.assertFalse((deploy_dir / "deploy-state.json").exists())

            # dl08_cedar_install_guard in MODE=megaui ACCESS=external rejects shadow/off/missing
            # in both overlay check (base + gateway + override) and final.json check, and accepts enforce.
            ext_state = root / "ext-state.json"
            ext_state.write_text(
                json.dumps({"values": {"deployment.mode": "megaui", "access.scope": "external", "monorepo.push_policy": "review"}}),
                encoding="utf-8",
            )
            gw_json = root / "gateway.json"
            gw_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CEDAR__ENFORCEMENT": "enforce",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            for bad_label, ovr_body, final_env in (
                (
                    "shadow",
                    'services:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: "shadow"\n      MEGA_MONOREPO__PUSH_POLICY: "review"\n',
                    {"MEGA_CEDAR__ENFORCEMENT": "shadow", "MEGA_MONOREPO__PUSH_POLICY": "review"},
                ),
                (
                    "off",
                    'services:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: "off"\n      MEGA_MONOREPO__PUSH_POLICY: "review"\n',
                    {"MEGA_CEDAR__ENFORCEMENT": "off", "MEGA_MONOREPO__PUSH_POLICY": "review"},
                ),
                (
                    "missing",
                    'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: "review"\n',
                    {"MEGA_MONOREPO__PUSH_POLICY": "review"},
                ),
            ):
                with self.subTest(guard_reject=bad_label):
                    ovr = root / f"ovr-{bad_label}.yml"
                    ovr.write_text(ovr_body, encoding="utf-8")
                    if bad_label == "missing":
                        # Without gateway enforce, merged MEGA_CEDAR__ENFORCEMENT is missing.
                        ovr_proc = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'source "$1"; MODE=megaui ACCESS=external dl08_cedar_install_guard "$2" "$3" "$4" && echo GUARD_OK',
                                "bash",
                                str(DEPLOY),
                                str(root / f"base-{bad_label}.yml" if False else ovr),
                                str(ext_state),
                                str(ovr),
                            ],
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                    else:
                        ovr_proc = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'source "$1"; MODE=megaui ACCESS=external dl08_cedar_install_guard "$2" "$3" "$4" "$5" && echo GUARD_OK',
                                "bash",
                                str(DEPLOY),
                                str(ROOT / "linux-megaui-compose.yml"),
                                str(ext_state),
                                str(gw_json),
                                str(ovr),
                            ],
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                    self.assertNotEqual(ovr_proc.returncode, 0)
                    self.assertIn("MEGA_CEDAR__ENFORCEMENT=enforce", ovr_proc.stdout + ovr_proc.stderr)

                    final_json = root / f"final-{bad_label}.json"
                    final_json.write_text(json.dumps({"services": {"mega2": {"environment": final_env}}}), encoding="utf-8")
                    fin_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; MODE=megaui ACCESS=external dl08_cedar_install_guard "$2" "$3" && echo GUARD_OK',
                            "bash",
                            str(DEPLOY),
                            str(final_json),
                            str(ext_state),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(fin_proc.returncode, 0)
                    self.assertIn("MEGA_CEDAR__ENFORCEMENT=enforce", fin_proc.stdout + fin_proc.stderr)

            ovr_ok = root / "ovr-enforce.yml"
            ovr_ok.write_text(
                'services:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: "enforce"\n      MEGA_MONOREPO__PUSH_POLICY: "review"\n',
                encoding="utf-8",
            )
            ok_ovr_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; MODE=megaui ACCESS=external dl08_cedar_install_guard "$2" "$3" "$4" "$5" && echo GUARD_OK',
                    "bash",
                    str(DEPLOY),
                    str(ROOT / "linux-megaui-compose.yml"),
                    str(ext_state),
                    str(gw_json),
                    str(ovr_ok),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ok_ovr_proc.returncode, 0, ok_ovr_proc.stdout + ok_ovr_proc.stderr)
            self.assertIn("GUARD_OK", ok_ovr_proc.stdout)

    def test_dl08_app_cli_main_persists_traces_on_first_call_both_import_orders(self):
        scripts_dir = str(ROOT / "scripts")
        for label, import_stmt in (
            ("direct_app", "from deploy_local.py import app"),
            ("options_schema_then_app", "from deploy_local.py import options_schema\nfrom deploy_local.py import app"),
        ):
            with self.subTest(order=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    deploy_dir = root / "deploy"
                    snippet = (
                        f"{import_stmt}\n"
                        "import json\n"
                        "from pathlib import Path\n"
                        "from uuid import UUID\n"
                        f"env = {{'HOME': {tmp!r}, 'MEGA2_DEPLOY_DIR': {str(deploy_dir)!r}}}\n"
                        "rc = app.cli_main(['--set', 'traces.enabled=true'], environ=env)\n"
                        "assert rc == 0, f'unexpected rc={rc}'\n"
                        "state_file = Path(env['MEGA2_DEPLOY_DIR']) / 'deploy-state.json'\n"
                        "assert state_file.is_file(), 'deploy-state.json was not written on first cli_main call'\n"
                        "doc = json.loads(state_file.read_text(encoding='utf-8'))\n"
                        "assert doc['values']['traces.enabled'] is True\n"
                        "uid = UUID(doc['values']['traces.server_id'])\n"
                        "assert uid.version == 4 and uid.int != 0\n"
                    )
                    sub_env = {
                        k: v
                        for k, v in os.environ.items()
                        if k not in ("PYTHONPATH", "MEGA2_DEPLOY_DIR")
                    }
                    sub_env["HOME"] = tmp
                    sub_env["TMPDIR"] = tmp
                    sub_env["PYTHONDONTWRITEBYTECODE"] = "1"
                    proc = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", f"import sys; sys.path.insert(0, {scripts_dir!r})\n{snippet}"],
                        env=sub_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    state_path = deploy_dir / "deploy-state.json"
                    self.assertTrue(state_path.is_file())
                    saved = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertTrue(saved["values"]["traces.enabled"])
                    self.assertTrue(UUID(saved["values"]["traces.server_id"]).int)

    def test_dl08_cedar_install_guard_resolves_compose_variable_interpolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _deploy_dir = _isolated_env(root)
            env.pop("CEDAR_MODE", None)
            env.pop("PUSH_POL", None)

            # Valid interpolated default (${CEDAR_MODE:-shadow}) with CEDAR_MODE unset -> accepted.
            valid_default = root / "interp-valid-default.yml"
            valid_default.write_text(
                'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: "${PUSH_POL:-review}"\n      MEGA_CEDAR__ENFORCEMENT: "${CEDAR_MODE:-shadow}"\n',
                encoding="utf-8",
            )
            ok_proc = subprocess.run(
                ["bash", "-c", 'source "$1"; dl08_cedar_install_guard "$2" && echo GUARD_OK', "bash", str(DEPLOY), str(valid_default)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertIn("GUARD_OK", ok_proc.stdout)

            # Valid alternate (${CEDAR_MODE:+enforce}) when CEDAR_MODE=1 -> accepted.
            alt_env = dict(env, CEDAR_MODE="1")
            valid_alt = root / "interp-valid-alt.yml"
            valid_alt.write_text(
                'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: "review"\n      MEGA_CEDAR__ENFORCEMENT: "${CEDAR_MODE:+enforce}"\n',
                encoding="utf-8",
            )
            alt_proc = subprocess.run(
                ["bash", "-c", 'source "$1"; dl08_cedar_install_guard "$2" && echo GUARD_OK', "bash", str(DEPLOY), str(valid_alt)],
                env=alt_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(alt_proc.returncode, 0, alt_proc.stdout + alt_proc.stderr)
            self.assertIn("GUARD_OK", alt_proc.stdout)

            # Invalid resolved default (${CEDAR_MODE:-bogus}) -> refused bad_mode.
            bad_default = root / "interp-bad-default.yml"
            bad_default.write_text(
                'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: "review"\n      MEGA_CEDAR__ENFORCEMENT: "${CEDAR_MODE:-bogus}"\n',
                encoding="utf-8",
            )
            bad_def_proc = subprocess.run(
                ["bash", "-c", 'source "$1"; dl08_cedar_install_guard "$2"', "bash", str(DEPLOY), str(bad_default)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(bad_def_proc.returncode, 0)
            self.assertIn("bogus", bad_def_proc.stdout + bad_def_proc.stderr)
            self.assertIn("off, shadow, or enforce", bad_def_proc.stdout + bad_def_proc.stderr)

            # Invalid resolved env override (CEDAR_MODE=bogus with ${CEDAR_MODE:-shadow}) -> refused bad_mode.
            bogus_env = dict(env, CEDAR_MODE="bogus")
            bad_env_proc = subprocess.run(
                ["bash", "-c", 'source "$1"; dl08_cedar_install_guard "$2"', "bash", str(DEPLOY), str(valid_default)],
                env=bogus_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(bad_env_proc.returncode, 0)
            self.assertIn("bogus", bad_env_proc.stdout + bad_env_proc.stderr)
            self.assertIn("off, shadow, or enforce", bad_env_proc.stdout + bad_env_proc.stderr)

            # Required substitution ${CEDAR_MODE:?must set cedar} when unset -> refused.
            req_yml = root / "interp-req.yml"
            req_yml.write_text(
                'services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: "review"\n      MEGA_CEDAR__ENFORCEMENT: "${CEDAR_MODE:?must set cedar}"\n',
                encoding="utf-8",
            )
            req_proc = subprocess.run(
                ["bash", "-c", 'source "$1"; dl08_cedar_install_guard "$2"', "bash", str(DEPLOY), str(req_yml)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(req_proc.returncode, 0)
            self.assertIn("must set cedar", req_proc.stdout + req_proc.stderr)

            # Escaped $$ must remain literal $ and NOT expand environment variables.
            dollar_policy = root / "team$east.cedar"
            dollar_policy.write_text("permit(principal, action, resource);", encoding="utf-8")
            esc_env = dict(env, east="WRONG_EXPAND")
            esc_yml = root / "escaped-dollar.yml"
            esc_mount = f"{dollar_policy}:{CONTAINER_POLICY}:ro".replace("$", "$$")
            esc_yml.write_text(
                (
                    "services:\n  mega2:\n    environment:\n"
                    "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                    "      MEGA_CEDAR__ENFORCEMENT: shadow\n"
                    f'    volumes:\n      - "{esc_mount}"\n'
                ),
                encoding="utf-8",
            )
            esc_proc = subprocess.run(
                ["bash", "-c", 'source "$1"; dl08_cedar_install_guard "$2" && echo GUARD_OK', "bash", str(DEPLOY), str(esc_yml)],
                env=esc_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(esc_proc.returncode, 0, esc_proc.stdout + esc_proc.stderr)
            self.assertIn("GUARD_OK", esc_proc.stdout)

    def test_dl08_external_access_post_rerender_guard_failure_rolls_back_traces_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            auth_dir = deploy_dir / "secrets" / "mega2"
            auth_dir.mkdir(parents=True, mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_cfg = {
                "services": {
                    "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                    "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                    "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                    "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                    "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "environment": {"MEGA_MONOREPO__PUSH_POLICY": "review", "MEGA_CEDAR__ENFORCEMENT": "enforce"}},
                }
            }
            (fake_bin / "base.json").write_text(json.dumps(base_cfg), encoding="utf-8")
            (fake_bin / "docker").write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [[ \"${1:-}\" == compose ]]; then\n"
                "  shift\n"
                "  while [[ $# -gt 0 ]]; do\n"
                "    case \"$1\" in\n"
                "      -f|-p) shift 2 ;;\n"
                "      config)\n"
                "        if [[ \" $* \" == *\" --quiet \"* ]]; then exit 0; fi\n"
                f"        cat {str(fake_bin / 'base.json')!r}; exit 0 ;;\n"
                "      *) shift ;;\n"
                "    esac\n"
                "  done\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            (fake_bin / "docker").chmod(0o755)
            run_env = dict(env)
            run_env["PATH"] = str(fake_bin) + os.pathsep + run_env["PATH"]
            run_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"]])
            body = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=megaui; ACCESS=external; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; IMAGE_WEB=genedna/megaui:latest; IMAGE_DBINIT=genedna/megaui-db-init:latest; IMAGE_COLLAB=genedna/megaui-collab:latest; GATEWAY_IMAGE=nginx:stable-alpine; '
                'BIND_IP=192.0.2.24; DOMAIN=workspace.mega2.internal; '
                'PORT_MEGA2=18000; PORT_WEB=17001; PORT_COLLAB=17002; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'GW_WEB=8443; GW_GIT=9443; GW_S3=10443; GW_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'dlwb_prepare_override() { '
                '  cat >"$TMP_DIR/dlwb-override.yml" <<\'Y\'\nservices:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: "enforce"\n      MEGA_MONOREPO__PUSH_POLICY: "review"\nY\n'
                '  DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; DLWB_OVERRIDE_IMAGES_ONLY=1; '
                '  printf \'%s\\n\' \'{"values":{"deployment.mode":"megaui","access.scope":"external","monorepo.push_policy":"review","cedar.enforcement":"enforce","traces.enabled":true,"traces.server_id":"11111111-2222-4333-8444-555555555555","images.pull_policy":"never"}}\' >"$TMP_DIR/dlwb-state.json"; '
                '}; '
                'run_builder() { echo "unchanged"; }; '
                'dl_credentials() { return 0; }; '
                'dl06_stamp_scope_labels() { :; }; dl06_verify_final_labels() { :; }; dl06_orb_dns_probe() { :; }; '
                'eval "$(declare -f run_py | sed \'1s/run_py/orig_run_py/\')"; '
                'run_py() { '
                '  if [[ "${1:-}" == "audit-bindings" ]]; then return 0; fi; '
                '  if [[ "${1:-}" == "gateway" ]]; then '
                '    printf \'{"services":{"mega2":{"environment":{"MEGA_CEDAR__ENFORCEMENT":"enforce","MEGA_MONOREPO__PUSH_POLICY":"review"}}}}\\n\' >"$3"; return 0; '
                '  fi; '
                '  orig_run_py "$@"; '
                '}; '
                'eval "$(declare -f dl06_run_compose_gen | sed \'1s/dl06_run_compose_gen/orig_dl06_run_compose_gen/\')"; '
                'dl06_run_compose_gen() { '
                '  if [[ "${1:-}" == "prepare-state" ]]; then '
                '    orig_dl06_run_compose_gen "$@" || return $?; '
                '    cat >"$3" <<\'Y\'\nservices:\n  mega2:\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: "shadow"\n      MEGA_MONOREPO__PUSH_POLICY: "review"\nY\n'
                '    return 0; '
                '  fi; '
                '  if [[ "${1:-}" == "verify-override" ]]; then return 0; fi; '
                '  orig_dl06_run_compose_gen "$@"; '
                '}; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc = subprocess.run(
                ["bash", "-c", body, "bash", str(DEPLOY), str(deploy_dir), str(auth_dir), str(ROOT / "linux-megaui-compose.yml"), str(ROOT)],
                env=run_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("MEGA_CEDAR__ENFORCEMENT=enforce", proc.stdout + proc.stderr)
            self.assertFalse((deploy_dir / "deploy-state.json").exists())
            self.assertFalse((auth_dir / "dlwb-override.yml").exists())

    def test_dl08_cedar_auto_resets_when_leaving_external_megaui(self):
        with tempfile.TemporaryDirectory() as tmp:
            schema_env = {"HOME": tmp}
            fresh_local = schema.load_state(
                cli_values={"deployment.mode": "megaui", "access.scope": "local"},
                environ=schema_env,
            )
            self.assertEqual(fresh_local["values"]["cedar.enforcement"], "off")
            self.assertEqual(compose_gen.dl08_feature_env(fresh_local), {})

            # 1) megaui/external -> local resets auto cedar.enforcement back to off/default and back to enforce on external.
            state_local = schema.load_state(
                cli_values={"deployment.mode": "megaui", "access.scope": "external"},
                environ=schema_env,
            )
            self.assertEqual(state_local["values"]["cedar.enforcement"], "enforce")
            self.assertEqual(state_local["value_states"]["cedar.enforcement"], "auto")
            schema.apply_value(state_local, "access.scope", "local", "tui", environ=schema_env)
            schema.derive_values(state_local, environ=schema_env)
            self.assertEqual(state_local["values"]["cedar.enforcement"], "off")
            self.assertEqual(state_local["value_states"]["cedar.enforcement"], "auto")
            self.assertEqual(state_local["provenance"]["cedar.enforcement"], "default")
            self.assertNotIn("MEGA_CEDAR__ENFORCEMENT", compose_gen.dl08_feature_env(state_local))
            self.assertEqual(compose_gen.dl08_feature_env(state_local), compose_gen.dl08_feature_env(fresh_local))

            schema.apply_value(state_local, "access.scope", "external", "tui", environ=schema_env)
            schema.derive_values(state_local, environ=schema_env)
            self.assertEqual(state_local["values"]["cedar.enforcement"], "enforce")
            self.assertEqual(state_local["value_states"]["cedar.enforcement"], "auto")

            # 2) megaui/external -> storage-only resets auto cedar.enforcement to off without spurious conflict.
            fresh_storage = schema.load_state(
                cli_values={"deployment.mode": "storage-only", "access.scope": "external"},
                environ=schema_env,
            )
            state_storage = schema.load_state(
                cli_values={"deployment.mode": "megaui", "access.scope": "external"},
                environ=schema_env,
            )
            schema.apply_value(state_storage, "deployment.mode", "storage-only", "tui", environ=schema_env)
            schema.derive_values(state_storage, environ=schema_env)
            self.assertEqual(state_storage["values"]["cedar.enforcement"], "off")
            self.assertEqual(state_storage["value_states"]["cedar.enforcement"], "auto")
            self.assertEqual(state_storage["provenance"]["cedar.enforcement"], "default")
            self.assertEqual(state_storage["values"]["monorepo.push_policy"], "trunk")
            self.assertEqual(compose_gen.dl08_feature_env(state_storage), compose_gen.dl08_feature_env(fresh_storage))

            # 3) Explicit cedar.enforcement=enforce survives transition back to local.
            explicit_state = schema.load_state(
                cli_values={
                    "deployment.mode": "megaui",
                    "access.scope": "external",
                    "cedar.enforcement": "enforce",
                },
                environ=schema_env,
            )
            schema.apply_value(explicit_state, "access.scope", "local", "tui", environ=schema_env)
            schema.derive_values(explicit_state, environ=schema_env)
            self.assertEqual(explicit_state["values"]["cedar.enforcement"], "enforce")
            self.assertEqual(explicit_state["value_states"]["cedar.enforcement"], "explicit")
            self.assertEqual(compose_gen.dl08_feature_env(explicit_state)["MEGA_CEDAR__ENFORCEMENT"], "enforce")

            # 4) state_json + cli_ops=[("unset", "traces.scope")] + DL_ACCESS=local resets auto cedar.enforcement.
            state_json = Path(tmp) / "prior-state.json"
            state_json.write_text(
                json.dumps({"deployment.mode": "megaui", "access.scope": "external"}),
                encoding="utf-8",
            )
            derived = compose_gen.state_from_env(
                {"HOME": tmp, "DL_ACCESS": "local"},
                cli_ops=[("unset", "traces.scope")],
                state_json=str(state_json),
            )
            self.assertEqual(derived["values"]["cedar.enforcement"], "off")
            self.assertEqual(derived["value_states"]["cedar.enforcement"], "auto")
            self.assertEqual(derived["provenance"]["cedar.enforcement"], "default")
            self.assertEqual(compose_gen.dl08_feature_env(derived), compose_gen.dl08_feature_env(fresh_local))

    def test_dl08_dlwb_prepare_override_surfaces_cedar_guard_diagnostic_on_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            auth_dir = deploy_dir / "secrets" / "mega2"
            auth_dir.mkdir(parents=True, mode=0o700)
            bad_compose = root / "bad-storage-compose.yml"
            bad_compose.write_text(
                "services:\n"
                "  mega2:\n"
                "    environment:\n"
                '      MEGA_CEDAR__ENFORCEMENT: "shadow"\n'
                '      MEGA_MONOREPO__PUSH_POLICY: "trunk"\n'
                '      MEGA_GIT__PUSH_AUTH: "none"\n',
                encoding="utf-8",
            )
            body = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'run_builder() { echo "unchanged"; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            proc = subprocess.run(
                ["bash", "-c", body, "bash", str(DEPLOY), str(deploy_dir), str(auth_dir), str(bad_compose), str(root)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("requires review", proc.stderr)
            self.assertIn("Could not render the ports and images override", proc.stderr)

    def test_dl08_config_null_scope_unset_preserved_across_dlwb_state_and_omission_adopts_concurrent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_uuid = "11111111-2222-4333-8444-555555555555"

            # 1) Config-layer {"traces.scope": null} clears saved scope while preserving UUID.
            clear_root = root / "config-null"
            clear_root.mkdir()
            env_c, deploy_c = _isolated_env(clear_root)
            seed_script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe '
                '--set traces.enabled=true --set traces.scope=team-alpha '
                f'--set traces.server_id={fixed_uuid} && '
                'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json"'
            )
            seed_proc = subprocess.run(
                ["bash", "-c", seed_script, "bash", str(DEPLOY), str(deploy_c)],
                env=env_c,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(seed_proc.returncode, 0, seed_proc.stdout + seed_proc.stderr)

            null_cfg = clear_root / "clear-scope.json"
            null_cfg.write_text(json.dumps({"traces.scope": None}), encoding="utf-8")
            doc_out = clear_root / "post-dlwb-state.json"
            ovr_out = clear_root / "post-dlwb-override.yml"
            clear_script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe --config "$3" && '
                'dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json" && '
                'dl06_run_compose_gen prepare-state "$TMP_DIR/dlwb-state.json" "$5" --no-probe --images-only && '
                'cp "$TMP_DIR/dlwb-state.json" "$4"'
            )
            clear_proc = subprocess.run(
                ["bash", "-c", clear_script, "bash", str(DEPLOY), str(deploy_c), str(null_cfg), str(doc_out), str(ovr_out)],
                env=env_c,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(clear_proc.returncode, 0, clear_proc.stdout + clear_proc.stderr)

            saved_after = json.loads((deploy_c / "deploy-state.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_after["values"]["traces.enabled"], True)
            self.assertEqual(saved_after["values"]["traces.server_id"], fixed_uuid)
            self.assertNotIn("traces.scope", saved_after["values"])

            dlwb_after = json.loads(doc_out.read_text(encoding="utf-8"))
            self.assertEqual(dlwb_after["values"]["traces.enabled"], True)
            self.assertEqual(dlwb_after["values"]["traces.server_id"], fixed_uuid)
            self.assertIsNone(dlwb_after["values"]["traces.scope"])
            self.assertEqual(dlwb_after["value_states"]["traces.scope"], "unset")
            self.assertEqual(dlwb_after["provenance"]["traces.scope"], "config")

            ovr_text = ovr_out.read_text(encoding="utf-8")
            self.assertIn('MEGA_TRACES__ENABLED: "true"', ovr_text)
            self.assertIn(f'MEGA_TRACES__SERVER_ID: "{fixed_uuid}"', ovr_text)
            self.assertNotIn("MEGA_TRACES__SCOPE", ovr_text)

            # 2) Omission control: omitting traces.scope from config still adopts a concurrent saved scope update.
            omit_root = root / "config-omit"
            omit_root.mkdir()
            env_o, deploy_o = _isolated_env(omit_root)
            seed_omit = subprocess.run(
                ["bash", "-c", seed_script.replace("--set traces.scope=team-alpha ", ""), "bash", str(DEPLOY), str(deploy_o)],
                env=env_o,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(seed_omit.returncode, 0, seed_omit.stdout + seed_omit.stderr)

            omit_cfg = omit_root / "omit-scope.json"
            omit_cfg.write_text(json.dumps({"deployment.mode": "megaui"}), encoding="utf-8")
            omit_doc = omit_root / "omit-dlwb-state.json"
            omit_ovr = omit_root / "omit-dlwb-override.yml"
            prep_only = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dlwb_prepare_override --from-apply-stack --no-probe --config "$3" && '
                'cp "$TMP_DIR/dlwb-state.json" "$4"'
            )
            prep_proc = subprocess.run(
                ["bash", "-c", prep_only, "bash", str(DEPLOY), str(deploy_o), str(omit_cfg), str(omit_doc)],
                env=env_o,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(prep_proc.returncode, 0, prep_proc.stdout + prep_proc.stderr)

            state_o_path = deploy_o / "deploy-state.json"
            state_o = json.loads(state_o_path.read_text(encoding="utf-8"))
            state_o["values"]["traces.scope"] = "concurrent-scope"
            state_o_path.write_text(json.dumps(state_o) + "\n", encoding="utf-8")

            commit_and_prep = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'DEPLOY_DIR="$2"; STATE_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; '
                'PLATFORM=linux; MODE=megaui; ACCESS=local; '
                'dl06_run_compose_gen commit-traces-identity "$3" && '
                'dl06_run_compose_gen prepare-state "$3" "$4" --no-probe --images-only'
            )
            commit_proc = subprocess.run(
                ["bash", "-c", commit_and_prep, "bash", str(DEPLOY), str(deploy_o), str(omit_doc), str(omit_ovr)],
                env=env_o,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(commit_proc.returncode, 0, commit_proc.stdout + commit_proc.stderr)

            saved_omit = json.loads(state_o_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_omit["values"]["traces.scope"], "concurrent-scope")
            self.assertEqual(saved_omit["values"]["traces.server_id"], fixed_uuid)
            dlwb_omit = json.loads(omit_doc.read_text(encoding="utf-8"))
            self.assertEqual(dlwb_omit["values"]["traces.scope"], "concurrent-scope")
            self.assertIn('MEGA_TRACES__SCOPE: "concurrent-scope"', omit_ovr.read_text(encoding="utf-8"))

    def test_dl08_wrapped_cli_main_catches_non_oserror_deferred_unset_with_neutral_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            deploy_dir.mkdir(parents=True, mode=0o700)
            (deploy_dir / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"ports.postgres": 25433}}) + "\n",
                encoding="utf-8",
            )

            def _boom_saver(*_args, **_kwargs):
                raise RuntimeError("synthetic saver failure")

            out = _Stream()
            err = _Stream()
            rc = app.cli_main(
                ["--unset", "ports.postgres"],
                environ=env,
                stdout=out,
                stderr=err,
                state_saver=_boom_saver,
            )
            self.assertEqual(rc, 2, out.text + err.text)
            self.assertNotIn("Traceback", out.text + err.text)
            err_doc = json.loads(err.text)
            self.assertEqual(err_doc["error"]["code"], "OPERATION_FAILED")
            self.assertNotIn("Traces", err_doc["error"]["message"])

    def test_dl08_base_only_guard_defers_pairing_and_allows_custom_mega_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            prep_script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; '
                'load_rendered_config() { echo "REACHED_LOAD_RENDERED_CONFIG"; exit 0; }; '
                'HOST_OS=linux; prepare_deployment "$2"'
            )
            merged_script = 'set -euo pipefail; source "$1"; dl08_cedar_install_guard "$2" "" "$3" && echo GUARD_OK'

            # 1) Base compose with shadow + omitted push_policy passes --base-only (prepare_deployment),
            #    then merged guard accepts review override and rejects trunk override.
            shadow_no_policy = root / "base-shadow-no-policy.yml"
            shadow_no_policy.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n      MEGA_CEDAR__ENFORCEMENT: \"shadow\"\n",
                encoding="utf-8",
            )
            prep_shadow = subprocess.run(
                ["bash", "-c", prep_script, "bash", str(DEPLOY), str(shadow_no_policy)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(prep_shadow.returncode, 0, prep_shadow.stdout + prep_shadow.stderr)
            self.assertIn("REACHED_LOAD_RENDERED_CONFIG", prep_shadow.stdout)

            ovr_review = root / "ovr-review.yml"
            ovr_review.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: \"review\"\n",
                encoding="utf-8",
            )
            merged_review = subprocess.run(
                ["bash", "-c", merged_script, "bash", str(DEPLOY), str(shadow_no_policy), str(ovr_review)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(merged_review.returncode, 0, merged_review.stdout + merged_review.stderr)
            self.assertIn("GUARD_OK", merged_review.stdout)

            ovr_trunk = root / "ovr-trunk.yml"
            ovr_trunk.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_MONOREPO__PUSH_POLICY: \"trunk\"\n",
                encoding="utf-8",
            )
            merged_trunk = subprocess.run(
                ["bash", "-c", merged_script, "bash", str(DEPLOY), str(shadow_no_policy), str(ovr_trunk)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(merged_trunk.returncode, 0)
            self.assertIn("requires review", merged_trunk.stdout + merged_trunk.stderr)

            # 1b) Codex P2 regression: base compose with active Cedar + trunk is repairable
            #     by an override supplying review, so --base-only defers and merged check accepts
            #     review override while still rejecting a final shadow/enforce + trunk combination.
            for mode in ("shadow", "enforce"):
                with self.subTest(repairable_base_mode=mode):
                    repairable_trunk = root / f"base-{mode}-trunk.yml"
                    repairable_trunk.write_text(
                        "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                        "      MEGA_CONFIG: /etc/mega2/config-review.toml\n"
                        f"      MEGA_CEDAR__ENFORCEMENT: {mode}\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: trunk\n",
                        encoding="utf-8",
                    )
                    prep_rep = subprocess.run(
                        ["bash", "-c", prep_script, "bash", str(DEPLOY), str(repairable_trunk)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(prep_rep.returncode, 0, prep_rep.stdout + prep_rep.stderr)
                    self.assertIn("REACHED_LOAD_RENDERED_CONFIG", prep_rep.stdout)

                    merged_rep_ok = subprocess.run(
                        ["bash", "-c", merged_script, "bash", str(DEPLOY), str(repairable_trunk), str(ovr_review)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(merged_rep_ok.returncode, 0, merged_rep_ok.stdout + merged_rep_ok.stderr)
                    self.assertIn("GUARD_OK", merged_rep_ok.stdout)

                    merged_rep_bad = subprocess.run(
                        ["bash", "-c", 'set -euo pipefail; source "$1"; dl08_cedar_install_guard "$2" ""', "bash", str(DEPLOY), str(repairable_trunk)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(merged_rep_bad.returncode, 0)
                    self.assertIn("requires review", merged_rep_bad.stdout + merged_rep_bad.stderr)

            # 2) Base compose with review + MEGA_BASE_DIR (omitted MEGA_CONFIG / MEGA_GIT__PUSH_AUTH)
            #    passes --base-only, fails merged without override, passes merged with MEGA_CONFIG=/etc/mega2/config-review.toml.
            review_base_dir = root / "base-review-implicit.yml"
            review_base_dir.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                "      MEGA_BASE_DIR: /var/lib/mega2\n"
                "      MEGA_MONOREPO__PUSH_POLICY: \"review\"\n",
                encoding="utf-8",
            )
            prep_review = subprocess.run(
                ["bash", "-c", prep_script, "bash", str(DEPLOY), str(review_base_dir)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(prep_review.returncode, 0, prep_review.stdout + prep_review.stderr)
            self.assertIn("REACHED_LOAD_RENDERED_CONFIG", prep_review.stdout)

            merged_review_bad = subprocess.run(
                ["bash", "-c", 'set -euo pipefail; source "$1"; dl08_cedar_install_guard "$2" "" && echo GUARD_OK', "bash", str(DEPLOY), str(review_base_dir)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(merged_review_bad.returncode, 0)
            self.assertIn("push_auth", merged_review_bad.stdout + merged_review_bad.stderr)

            ovr_review_cfg = root / "ovr-review-config.yml"
            ovr_review_cfg.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_CONFIG: \"/etc/mega2/config-review.toml\"\n",
                encoding="utf-8",
            )
            merged_review_ok = subprocess.run(
                ["bash", "-c", merged_script, "bash", str(DEPLOY), str(review_base_dir), str(ovr_review_cfg)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(merged_review_ok.returncode, 0, merged_review_ok.stdout + merged_review_ok.stderr)
            self.assertIn("GUARD_OK", merged_review_ok.stdout)

            # 3) Custom non-default MEGA_CONFIG TOML with trunk + omitted MEGA_GIT__PUSH_AUTH passes --base-only,
            #    while image default / empty MEGA_CONFIG without MEGA_BASE_DIR still fails strictly.
            ovr_token = root / "ovr-push-auth-token.yml"
            ovr_token.write_text(
                "services:\n  mega2:\n    environment:\n      MEGA_GIT__PUSH_AUTH: \"token\"\n",
                encoding="utf-8",
            )
            custom_cfg_trunk = root / "base-custom-cfg-trunk.yml"
            custom_cfg_trunk.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: \"trunk\"\n",
                encoding="utf-8",
            )
            prep_custom = subprocess.run(
                ["bash", "-c", prep_script, "bash", str(DEPLOY), str(custom_cfg_trunk)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(prep_custom.returncode, 0, prep_custom.stdout + prep_custom.stderr)
            self.assertIn("REACHED_LOAD_RENDERED_CONFIG", prep_custom.stdout)

            merged_custom_ok = subprocess.run(
                ["bash", "-c", merged_script, "bash", str(DEPLOY), str(custom_cfg_trunk), str(ovr_token)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(merged_custom_ok.returncode, 0, merged_custom_ok.stdout + merged_custom_ok.stderr)
            self.assertIn("GUARD_OK", merged_custom_ok.stdout)

            for bad_name, cfg_line in (
                ("image_default_review_toml", "      MEGA_CONFIG: /etc/mega2/config-review.toml\n"),
                ("empty_mega_config", "      MEGA_CONFIG: \"\"\n"),
            ):
                with self.subTest(bad_name=bad_name):
                    bad_trunk = root / f"bad-{bad_name}.yml"
                    bad_trunk.write_text(
                        "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                        f"{cfg_line}"
                        "      MEGA_MONOREPO__PUSH_POLICY: \"trunk\"\n",
                        encoding="utf-8",
                    )
                    bad_prep = subprocess.run(
                        ["bash", "-c", prep_script, "bash", str(DEPLOY), str(bad_trunk)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(bad_prep.returncode, 0)
                    self.assertIn("MEGA_GIT__PUSH_AUTH", bad_prep.stdout + bad_prep.stderr)
                    self.assertNotIn("REACHED_LOAD_RENDERED_CONFIG", bad_prep.stdout + bad_prep.stderr)

            # 4) Codex P2 regression: ambient DL08_GUARD_BASE_ONLY=1 must be ignored by merged and final guard checks.
            ambient_env = {**env, "DL08_GUARD_BASE_ONLY": "1"}
            merged_ambient_trunk = subprocess.run(
                ["bash", "-c", merged_script, "bash", str(DEPLOY), str(shadow_no_policy), str(ovr_trunk)],
                env=ambient_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(merged_ambient_trunk.returncode, 0)
            self.assertIn("requires review", merged_ambient_trunk.stdout + merged_ambient_trunk.stderr)

            final_shadow_trunk = root / "final-shadow-trunk.json"
            final_shadow_trunk.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CEDAR__ENFORCEMENT": "shadow",
                                    "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            state_megaui_local = root / "state-megaui-local.json"
            state_megaui_local.write_text(
                json.dumps(
                    {
                        "values": {
                            "deployment.mode": "megaui",
                            "access.scope": "local",
                            "database.mode": "local",
                        }
                    }
                ),
                encoding="utf-8",
            )
            final_ambient_trunk = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; dl08_cedar_install_guard "$2" "$3" && echo GUARD_OK',
                    "bash",
                    str(DEPLOY),
                    str(final_shadow_trunk),
                    str(state_megaui_local),
                ],
                env=ambient_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(final_ambient_trunk.returncode, 0)
            self.assertIn("requires review", final_ambient_trunk.stdout + final_ambient_trunk.stderr)

            # 5) Claude P2-1 polish: --base-only with storage-only push_auth=none + trunk + shadow reports needs_review, not push_policy=review.
            storage_shadow_trunk = root / "base-storage-shadow-trunk.yml"
            storage_shadow_trunk.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                "      MEGA_CEDAR__ENFORCEMENT: \"shadow\"\n"
                "      MEGA_MONOREPO__PUSH_POLICY: \"trunk\"\n"
                "      MEGA_GIT__PUSH_AUTH: \"none\"\n",
                encoding="utf-8",
            )
            base_only_storage_shadow = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; dl08_cedar_install_guard --base-only "$2"',
                    "bash",
                    str(DEPLOY),
                    str(storage_shadow_trunk),
                ],
                env={**env, "MEGA2_DEPLOY_LANG": "en"},
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(base_only_storage_shadow.returncode, 0)
            self.assertIn("requires review", base_only_storage_shadow.stdout + base_only_storage_shadow.stderr)
            self.assertNotIn("push_policy=review", base_only_storage_shadow.stdout + base_only_storage_shadow.stderr)

    def test_dl08_cedar_install_guard_fails_closed_on_decoder_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _ = _isolated_env(root)
            bad_compose = root / "bad-cedar.json"
            bad_compose.write_text(
                json.dumps({"services": {"mega2": {"environment": {"MEGA_CEDAR__ENFORCEMENT": "invalid"}}}}),
                encoding="utf-8",
            )
            ok_compose = root / "ok-cedar.json"
            ok_compose.write_text(
                json.dumps({"services": {"mega2": {"environment": {"MEGA_CEDAR__ENFORCEMENT": "off"}}}}),
                encoding="utf-8",
            )
            for label, target_file, stub_body in (
                (
                    "bad_compose_decoder_rc1",
                    bad_compose,
                    'if [[ "$*" == *"-I -B -c"* && "$*" == *"d=json.loads(sys.argv[1])"* ]]; then return 1; fi',
                ),
                (
                    "ok_compose_decoder_rc1",
                    ok_compose,
                    'if [[ "$*" == *"-I -B -c"* && "$*" == *"d=json.loads(sys.argv[1])"* ]]; then return 1; fi',
                ),
                (
                    "ok_compose_decoder_empty_rc0",
                    ok_compose,
                    'if [[ "$*" == *"-I -B -c"* && "$*" == *"d=json.loads(sys.argv[1])"* ]]; then printf "\\n"; return 0; fi',
                ),
            ):
                with self.subTest(case=label):
                    script = (
                        'set -euo pipefail; source "$1"; '
                        'MODE=megaui; ACCESS=local; '
                        f'python3() {{ {stub_body}; command python3 "$@"; }}; '
                        'if ( dl08_cedar_install_guard "$2" ); then echo accepted; fi'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(target_file)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotIn("accepted", proc.stdout, proc.stdout + proc.stderr)
                    self.assertTrue(proc.stderr.strip(), proc.stdout + proc.stderr)

            ok_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; MODE=megaui; ACCESS=local; if ( dl08_cedar_install_guard "$2" ); then echo accepted; fi',
                    "bash",
                    str(DEPLOY),
                    str(ok_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            self.assertEqual(ok_proc.stdout.strip(), "accepted")

    def test_dl08_unset_deploy_dir_preserves_selected_target_and_mismatch_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home_dir = root / "home"
            def_dir = home_dir / ".mega2"
            env_dir = root / "env-deploy"
            def_dir.mkdir(parents=True, mode=0o700)
            env_dir.mkdir(parents=True, mode=0o700)

            env, _ = _isolated_env(root)
            env["HOME"] = str(home_dir)
            env.pop("MEGA2_DEPLOY_DIR", None)

            st_def = schema._blank_state()
            schema.apply_value(st_def, "ui.lang", "en", "tui", environ={})
            schema.save_state(st_def, def_dir / config_loader.DEFAULT_STATE_FILENAME, environ={})
            def_before = (def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes()

            st_env = schema._blank_state()
            schema.apply_value(st_env, "deployment.deploy_dir", str(env_dir), "tui", environ={})
            schema.apply_value(st_env, "ui.lang", "en", "tui", environ={})
            schema.save_state(st_env, env_dir / config_loader.DEFAULT_STATE_FILENAME, environ={})

            # 1) Unrelated unset (--unset deployment.deploy_dir --unset ui.lang) under MEGA2_DEPLOY_DIR
            #    must edit env_dir and leave HOME/.mega2 untouched.
            unset_proc = subprocess.run(
                ["bash", str(DEPLOY), "--unset", "deployment.deploy_dir", "--unset", "ui.lang"],
                env={**env, "MEGA2_DEPLOY_DIR": str(env_dir)},
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(unset_proc.returncode, 0, unset_proc.stdout + unset_proc.stderr)
            self.assertEqual((def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), def_before)
            self.assertEqual(schema.read_saved_values(env_dir / config_loader.DEFAULT_STATE_FILENAME), {})

            # 2) Mixed edit (--unset deployment.deploy_dir --set traces.enabled=true) under MEGA2_DEPLOY_DIR
            #    preserves pre-unset env_dir as transaction target and leaves HOME/.mega2 untouched.
            st_env2 = schema._blank_state()
            schema.apply_value(st_env2, "deployment.deploy_dir", str(env_dir), "tui", environ={})
            schema.save_state(st_env2, env_dir / config_loader.DEFAULT_STATE_FILENAME, environ={})
            mixed_proc = subprocess.run(
                ["bash", str(DEPLOY), "--unset", "deployment.deploy_dir", "--set", "traces.enabled=true"],
                env={**env, "MEGA2_DEPLOY_DIR": str(env_dir)},
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(mixed_proc.returncode, 0, mixed_proc.stdout + mixed_proc.stderr)
            self.assertEqual((def_dir / config_loader.DEFAULT_STATE_FILENAME).read_bytes(), def_before)
            mixed_vals = schema.read_saved_values(env_dir / config_loader.DEFAULT_STATE_FILENAME)
            self.assertNotIn("deployment.deploy_dir", mixed_vals)
            self.assertIs(mixed_vals["traces.enabled"], True)
            self.assertTrue(UUID(mixed_vals["traces.server_id"]).int)

            # 3) Mismatch protection for Traces edits remains enforced when resolved_deploy_dir disagrees.
            with self.assertRaises(schema.ConfigError) as mm_exc:
                schema._dl08_commit_cli_traces(
                    app,
                    ["--set", f"deployment.deploy_dir={env_dir}", "--set", "traces.enabled=true"],
                    env,
                    resolved_deploy_dir=str(def_dir),
                )
            self.assertEqual(mm_exc.exception.code, "OPERATION_FAILED")

    def test_dl08_save_state_on_underived_traces_enabled_persists_generated_server_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deploy-state.json"
            st = schema._blank_state()
            schema.apply_value(st, "traces.enabled", True, "tui", environ={})
            schema.save_state(st, path, environ={})
            saved = schema.read_saved_values(path, environ={})
            self.assertIs(saved["traces.enabled"], True)
            self.assertTrue(UUID(saved["traces.server_id"]).int)

            # Repeated direct save_state after scope edit preserves the first saved server_id.
            first = saved["traces.server_id"]
            schema.apply_value(st, "traces.scope", "east", "tui", environ={})
            schema.save_state(st, path, environ={})
            again = schema.read_saved_values(path, environ={})
            self.assertEqual(again["traces.scope"], "east")
            self.assertEqual(again["traces.server_id"], first)

            # Second independent caller without supplied ID preserves the first saved UUID,
            # while intentional explicit replacement updates it.
            second_caller = schema.load_state(cli_values={"traces.enabled": True}, environ={})
            self.assertEqual(second_caller["provenance"]["traces.server_id"], "generated")
            self.assertNotEqual(second_caller["values"]["traces.server_id"], first)
            schema.apply_value(second_caller, "traces.scope", "west", "tui", environ={})
            schema.save_state(second_caller, path, environ={})
            after_second = schema.read_saved_values(path, environ={})
            self.assertEqual(after_second["traces.scope"], "west")
            self.assertEqual(after_second["traces.server_id"], first)
            self.assertEqual(second_caller["values"]["traces.server_id"], first)

            # Concurrent direct first save_state race across two independent callers converges on one UUID.
            for mode_name, derive_callers in (("underived", False), ("derived-generated", True)):
                with self.subTest(mode=mode_name):
                    race_path = Path(tmp) / f"race-{mode_name}" / "deploy-state.json"
                    callers = []
                    for scope_name in ("alpha", "beta"):
                        cst = schema._blank_state()
                        schema.apply_value(cst, "traces.enabled", True, "tui", environ={})
                        schema.apply_value(cst, "traces.scope", scope_name, "tui", environ={})
                        if derive_callers:
                            schema.derive_values(cst, environ={})
                        callers.append(cst)
                    barrier = threading.Barrier(2)
                    errors = []

                    def _worker(caller_st):
                        try:
                            barrier.wait(timeout=10)
                            schema.save_state(caller_st, race_path, environ={})
                        except BaseException as exc:
                            errors.append(exc)

                    threads = [threading.Thread(target=_worker, args=(cst,)) for cst in callers]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join(timeout=15)
                    self.assertEqual(errors, [])
                    race_saved = schema.read_saved_values(race_path, environ={})
                    winner = race_saved["traces.server_id"]
                    self.assertTrue(UUID(winner).int)
                    self.assertEqual(callers[0]["values"]["traces.server_id"], winner)
                    self.assertEqual(callers[1]["values"]["traces.server_id"], winner)

            # Intentional explicit replacement still takes effect.
            explicit_uuid = "99999999-8888-4777-8666-555555555555"
            rep_st = schema._blank_state()
            schema.apply_value(rep_st, "traces.enabled", True, "tui", environ={})
            schema.apply_value(rep_st, "traces.server_id", explicit_uuid, "tui", environ={})
            schema.save_state(rep_st, path, environ={})
            self.assertEqual(schema.read_saved_values(path, environ={})["traces.server_id"], explicit_uuid)

    def test_dl08_guard_state_rejects_explicit_empty_server_id_directly(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                st_empty = schema._blank_state()
                schema.apply_value(st_empty, "traces.enabled", enabled, "cli", environ={})
                st_empty["values"][schema.TRACES_SERVER_ID] = ""
                st_empty["value_states"][schema.TRACES_SERVER_ID] = "explicit-empty"
                with self.assertRaises(schema.ConfigError) as ctx_empty:
                    schema.derive_values(st_empty, environ={})
                self.assertEqual(ctx_empty.exception.code, "TRACES_SERVER_ID_REQUIRED")
                self.assertEqual(ctx_empty.exception.key, schema.TRACES_SERVER_ID)

                st_prov = schema._blank_state()
                schema.apply_value(st_prov, "traces.enabled", enabled, "cli", environ={})
                st_prov["values"][schema.TRACES_SERVER_ID] = None
                st_prov["provenance"][schema.TRACES_SERVER_ID] = "cli"
                with self.assertRaises(schema.ConfigError) as ctx_prov:
                    schema.derive_values(st_prov, environ={})
                self.assertEqual(ctx_prov.exception.code, "TRACES_SERVER_ID_REQUIRED")
                self.assertEqual(ctx_prov.exception.key, schema.TRACES_SERVER_ID)

    def test_dl08_external_install_clears_saved_traces_before_topology_save(self):
        from deploy_local.py import secrets_mgr

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            adm_file = root / "admin.dsn"
            adm_file.write_text("postgres://control:pw@pg.invalid:5432/postgres?sslmode=require\n", encoding="utf-8")
            adm_file.chmod(0o600)
            mega2_file = root / "mega2.dsn"
            mega2_file.write_text("postgres://mega2:pw@pg.invalid:5432/mega2?sslmode=require\n", encoding="utf-8")
            mega2_file.chmod(0o600)
            megaui_file = root / "megaui.dsn"
            megaui_file.write_text("postgres://web:pw@pg.invalid:5432/web?sslmode=require\n", encoding="utf-8")
            megaui_file.chmod(0o600)
            compose_f = root / "megaui-compose.json"
            model = {
                "services": {
                    "postgres": {"image": "postgres:18"},
                    "redis": {"image": "redis:8"},
                    "rustfs": {"image": "rustfs:1", "environment": {"RUSTFS_ACCESS_KEY": "ak", "RUSTFS_SECRET_KEY": "sk"}},
                    "rustfs-init": {"image": "rustfs:1"},
                    "mega2": {"image": "mega2:1", "environment": {"MEGA_DATABASE__DB_URL": "postgres://mega2:pw@postgres:5432/mega2"}},
                    "website-db-init": {"command": ["/bin/sh", "-ec", "echo init"]},
                    "megaui-collab": {"image": "collab:1"},
                    "megaui-next": {"image": "megaui:1", "environment": {"NEXT_PUBLIC_DUMMY": "1"}},
                },
                "volumes": {"mega2-postgres": {}, "mega2-data": {}},
            }
            compose_f.write_text(json.dumps(model), encoding="utf-8")

            # 1) Seed traces.enabled=true + generated traces.server_id.
            out1, err1 = _Stream(), _Stream()
            rc1 = app.cli_main(["--set", "traces.enabled=true"], environ=env, stdout=out1, stderr=err1)
            self.assertEqual(rc1, 0, out1.text + err1.text)
            state_file = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            seeded = schema.read_saved_values(state_file, environ=env)
            saved_uuid = seeded[schema.TRACES_SERVER_ID]
            self.assertIs(seeded[schema.TRACES_ENABLED], True)
            self.assertTrue(UUID(saved_uuid).int)

            verified_stub = {
                "mode": "megaui",
                "prebuilt": True,
                "web_exists": True,
                "absent_dbs": [],
                "urls": {
                    "mega2": "postgres://mega2:pw@pg.invalid:5432/mega2?sslmode=require",
                    "megaui": "postgres://web:pw@pg.invalid:5432/web?sslmode=require",
                    "migrator": "postgres://mig:pw@pg.invalid:5432/web?sslmode=require",
                    "db_init_admin": "postgres://control:pw@pg.invalid:5432/postgres?sslmode=require",
                },
                "roles": {"migrator": "mig", "db_init_admin": "control"},
                "business": {"mega2": ("pg.invalid", "5432", "mega2"), "megaui": ("pg.invalid", "5432", "web")},
            }
            call_log = []
            orig_guard = schema._dl08_guard_state
            orig_save = schema.save_state
            orig_persist = secrets_mgr._persist_external_topology_state
            orig_quiet = secrets_mgr.quiet
            orig_sub_run = secrets_mgr.subprocess.run

            def traced_guard(st, **kwargs):
                call_log.append(("validate", st["values"].get("database.mode"), st["values"].get(schema.TRACES_ENABLED)))
                return orig_guard(st, **kwargs)

            def traced_persist(st, **kwargs):
                call_log.append(("topology_save", st["values"].get("database.mode"), st["values"].get(schema.TRACES_ENABLED)))
                return orig_persist(st, **kwargs)

            def traced_save(st, path, **kwargs):
                call_log.append(("save_state", st["values"].get("database.mode"), st["values"].get(schema.TRACES_ENABLED)))
                return orig_save(st, path, **kwargs)

            def fake_quiet(cmd, payload="", env=None):
                if cmd[:2] == ["docker", "compose"] and "--format" in cmd:
                    return json.dumps(model)
                return ""

            def fake_sub_run(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == "docker" and cmd[1] == "compose":
                    if "up" in cmd:
                        call_log.append(("compose_up",))
                    return subprocess.CompletedProcess(cmd, 0, b"", b"")
                return orig_sub_run(cmd, *args, **kwargs)

            ext_args = [
                "--non-interactive",
                "--mode",
                "megaui",
                "--set",
                "database.mode=external",
                "--set",
                "database.external_prebuilt=true",
                "--set",
                f"compose.file={compose_f}",
                "--secret-file",
                f"database.external_admin_url={adm_file}",
                "--secret-file",
                f"database.external_mega2_url={mega2_file}",
                "--secret-file",
                f"database.external_megaui_url={megaui_file}",
                "--set",
                "traces.enabled=false",
            ]
            with mock.patch.object(schema, "_dl08_guard_state", side_effect=traced_guard), \
                    mock.patch.object(schema, "save_state", side_effect=traced_save), \
                    mock.patch.object(secrets_mgr, "_persist_external_topology_state", side_effect=traced_persist), \
                    mock.patch.object(secrets_mgr, "resolve_legacy_default_project", return_value=None), \
                    mock.patch.object(secrets_mgr, "_verify_external_with_migrator", return_value=verified_stub), \
                    mock.patch.object(secrets_mgr, "inspect_model_storage", return_value=False), \
                    mock.patch.object(secrets_mgr, "_validate_external_volume_ownership", return_value=None), \
                    mock.patch.object(secrets_mgr, "_excluded_external_container_ids", return_value=[]), \
                    mock.patch.object(secrets_mgr, "quiet", side_effect=fake_quiet), \
                    mock.patch.object(secrets_mgr.subprocess, "run", side_effect=fake_sub_run):
                out2, err2 = _Stream(), _Stream()
                rc2 = app.cli_main(ext_args, environ=env, stdout=out2, stderr=err2)
            self.assertEqual(rc2, 0, out2.text + err2.text)
            self.assertNotIn("UNSUPPORTED_EXTERNAL_OVERRIDE", out2.text + err2.text)

            compose_idx = next(i for i, item in enumerate(call_log) if item == ("compose_up",))
            topo_idx = next(i for i, item in enumerate(call_log) if item[0] == "topology_save")
            save_idx = next(i for i, item in enumerate(call_log) if item[0] == "save_state")
            self.assertTrue(any(item[0] == "validate" for item in call_log[:compose_idx]))
            self.assertLess(compose_idx, topo_idx)
            self.assertLess(topo_idx, save_idx)

            final_doc = json.loads(state_file.read_text(encoding="utf-8"))
            final_vals = final_doc["values"]
            self.assertEqual(final_vals["database.mode"], "external")
            self.assertIs(final_vals[schema.TRACES_ENABLED], False)
            self.assertEqual(final_vals[schema.TRACES_SERVER_ID], saved_uuid)

            # 2) Verify custom state_saver path also sees traces.enabled=False and preserved server_id.
            spy_root = root / "spy-case"
            spy_root.mkdir()
            spy_env, spy_deploy = _isolated_env(spy_root)
            spy_adm = spy_root / "admin.dsn"
            spy_adm.write_text("postgres://control:pw@pg.invalid:5432/postgres?sslmode=require\n", encoding="utf-8")
            spy_adm.chmod(0o600)
            self.assertEqual(app.cli_main(["--set", "traces.enabled=true"], environ=spy_env, stdout=_Stream(), stderr=_Stream()), 0)
            spy_saved_id = schema.read_saved_values(spy_deploy / config_loader.DEFAULT_STATE_FILENAME, environ=spy_env)[schema.TRACES_SERVER_ID]
            seen_states = []

            def _spy_saver(persist_st, target_path, *args, **kwargs):
                seen_states.append((dict(persist_st["values"]), str(target_path)))
                return orig_save(persist_st, target_path, *args, **kwargs)

            with mock.patch.object(secrets_mgr, "resolve_legacy_default_project", return_value=None), \
                    mock.patch.object(secrets_mgr, "_verify_external_with_migrator", return_value=verified_stub), \
                    mock.patch.object(secrets_mgr, "inspect_model_storage", return_value=False), \
                    mock.patch.object(secrets_mgr, "_validate_external_volume_ownership", return_value=None), \
                    mock.patch.object(secrets_mgr, "_excluded_external_container_ids", return_value=[]), \
                    mock.patch.object(secrets_mgr, "quiet", side_effect=fake_quiet), \
                    mock.patch.object(secrets_mgr.subprocess, "run", side_effect=fake_sub_run):
                spy_out, spy_err = _Stream(), _Stream()
                rc_spy = app.cli_main(ext_args, environ=spy_env, stdout=spy_out, stderr=spy_err, state_saver=_spy_saver)
            self.assertEqual(rc_spy, 0, spy_out.text + spy_err.text)
            self.assertEqual(len(seen_states), 1)
            self.assertIs(seen_states[0][0][schema.TRACES_ENABLED], False)
            self.assertEqual(seen_states[0][0][schema.TRACES_SERVER_ID], spy_saved_id)

            # 3) Incompatible saved transition (saved cedar.enforcement=enforce overridden via --set instead of --unset)
            #    must be rejected BEFORE Compose starts.
            bad_root = root / "bad-transition"
            bad_root.mkdir()
            bad_env, bad_deploy = _isolated_env(bad_root)
            bad_deploy.mkdir(parents=True, mode=0o700)
            (bad_deploy / config_loader.DEFAULT_STATE_FILENAME).write_text(
                json.dumps({"schema_version": 1, "values": {schema.CEDAR_ENFORCEMENT: "enforce"}}) + "\n",
                encoding="utf-8",
            )
            bad_adm = bad_root / "admin.dsn"
            bad_adm.write_text("postgres://control:pw@pg.invalid:5432/postgres?sslmode=require\n", encoding="utf-8")
            bad_adm.chmod(0o600)
            call_log.clear()
            with mock.patch.object(secrets_mgr, "resolve_legacy_default_project", return_value=None), \
                    mock.patch.object(secrets_mgr, "_verify_external_with_migrator", return_value=verified_stub), \
                    mock.patch.object(secrets_mgr, "inspect_model_storage", return_value=False), \
                    mock.patch.object(secrets_mgr, "_validate_external_volume_ownership", return_value=None), \
                    mock.patch.object(secrets_mgr, "_excluded_external_container_ids", return_value=[]), \
                    mock.patch.object(secrets_mgr, "quiet", side_effect=fake_quiet), \
                    mock.patch.object(secrets_mgr.subprocess, "run", side_effect=fake_sub_run):
                bad_out, bad_err = _Stream(), _Stream()
                rc_bad = app.cli_main(
                    [
                        "--non-interactive",
                        "--mode",
                        "megaui",
                        "--set",
                        "database.mode=external",
                        "--set",
                        "database.external_prebuilt=true",
                        "--set",
                        f"compose.file={compose_f}",
                        "--secret-file",
                        f"database.external_admin_url={bad_adm}",
                        "--secret-file",
                        f"database.external_mega2_url={mega2_file}",
                        "--secret-file",
                        f"database.external_megaui_url={megaui_file}",
                        "--set",
                        "cedar.enforcement=off",
                    ],
                    environ=bad_env,
                    stdout=bad_out,
                    stderr=bad_err,
                )
            self.assertEqual(rc_bad, 2, bad_out.text + bad_err.text)
            self.assertEqual(json.loads(bad_err.text)["error"]["code"], "UNSUPPORTED_EXTERNAL_OVERRIDE")
            self.assertNotIn(("compose_up",), call_log)

    def test_dl08_compensation_survives_repeated_dir_fsync_and_failed_state_revert(self):
        fixed_uuid = "66666666-7777-4888-8999-aaaaaaaaaaaa"
        prior_bytes = json.dumps({"schema_version": 1, "values": {"traces.enabled": False, "traces.server_id": fixed_uuid}}) + "\n"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) Two consecutive directory fsync failures after deploy-state.json replace (absent & existing):
            #    deploy-state.json is compensated FIRST and removed/restored, and .dl08-traces-gen is reverted too.
            for case_name, has_prior in (("two-fsync-absent", False), ("two-fsync-existing", True)):
                with self.subTest(case=case_name):
                    case_root = root / case_name
                    case_root.mkdir()
                    env, deploy_dir = _isolated_env(case_root)
                    deploy_dir.mkdir(parents=True, mode=0o700)
                    state_path = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
                    if has_prior:
                        state_path.write_text(prior_bytes, encoding="utf-8")
                    seed_file = case_root / "dlwb-state.json"
                    seed_env = dict(env)
                    seed_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"], ["set", "traces.scope=two-fsync"]])
                    seed_proc = subprocess.run(
                        ["bash", "-c", 'source "$1"; dl06_run_compose_gen state-from-env "$2"', "bash", str(DEPLOY), str(seed_file)],
                        env=seed_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(seed_proc.returncode, 0, seed_proc.stderr)
                    driver = (
                        "import os, stat, sys\n"
                        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                        "from deploy_local.py import compose_gen\n"
                        "orig_fsync = os.fsync\n"
                        "orig_replace = os.replace\n"
                        "state = {'replaced': False, 'fail_left': 2}\n"
                        "def wrapped_replace(src, dst):\n"
                        "    res = orig_replace(src, dst)\n"
                        "    if str(dst).endswith('deploy-state.json'):\n"
                        "        state['replaced'] = True\n"
                        "    return res\n"
                        "def wrapped_fsync(fd):\n"
                        "    if state['replaced'] and state['fail_left'] > 0 and stat.S_ISDIR(os.fstat(fd).st_mode):\n"
                        "        state['fail_left'] -= 1\n"
                        "        raise OSError('simulated repeated dir fsync failure')\n"
                        "    return orig_fsync(fd)\n"
                        "os.replace = wrapped_replace\n"
                        "os.fsync = wrapped_fsync\n"
                        f"compose_gen._cli(['commit-traces-identity', {str(seed_file)!r}])\n"
                    )
                    proc = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", driver],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("simulated repeated dir fsync failure", proc.stderr)
                    if has_prior:
                        self.assertEqual(state_path.read_text(encoding="utf-8"), prior_bytes)
                    else:
                        self.assertFalse(state_path.exists())
                    self.assertFalse((deploy_dir / ".dl08-traces-gen").exists())

            # 2) When deploy-state.json compensation itself fails (leaving failed commit on disk),
            #    .dl08-traces-gen and recovery_out stay intact so dl08-state-restore sees live_gen == post_gen and restores/unlinks.
            for case_name, has_prior in (("failed-revert-absent", False), ("failed-revert-existing", True)):
                with self.subTest(case=case_name):
                    case_root = root / case_name
                    case_root.mkdir()
                    env, deploy_dir = _isolated_env(case_root)
                    deploy_dir.mkdir(parents=True, mode=0o700)
                    state_path = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
                    if has_prior:
                        state_path.write_text(prior_bytes, encoding="utf-8")
                    seed_file = case_root / "dlwb-state.json"
                    backup_file = case_root / "backup.json"
                    recovery_file = case_root / "recovery.json"
                    seed_env = dict(env)
                    seed_env["DL_SET_OPS_JSON"] = json.dumps([["set", "traces.enabled=true"], ["set", "traces.scope=fail-revert"]])
                    seed_proc = subprocess.run(
                        ["bash", "-c", 'source "$1"; dl06_run_compose_gen state-from-env "$2"', "bash", str(DEPLOY), str(seed_file)],
                        env=seed_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(seed_proc.returncode, 0, seed_proc.stderr)
                    driver = (
                        "import os, sys\n"
                        f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                        "from deploy_local.py import compose_gen\n"
                        "orig_replace = os.replace\n"
                        "orig_unlink = os.unlink\n"
                        "state = {'committed': False}\n"
                        "def wrapped_replace(src, dst):\n"
                        "    if state['committed'] and str(dst).endswith('deploy-state.json'):\n"
                        "        raise OSError('simulated state restore replace failure')\n"
                        "    res = orig_replace(src, dst)\n"
                        "    if str(dst).endswith('deploy-state.json'):\n"
                        "        state['committed'] = True\n"
                        "    return res\n"
                        "def wrapped_unlink(path, *args, **kwargs):\n"
                        "    if state['committed'] and str(path).endswith('deploy-state.json'):\n"
                        "        raise OSError('simulated state unlink failure')\n"
                        "    return orig_unlink(path, *args, **kwargs)\n"
                        "os.replace = wrapped_replace\n"
                        "os.unlink = wrapped_unlink\n"
                        "orig_rewrite = compose_gen.write_generated\n"
                        "def fail_rewrite(dest, content, mode=0o600):\n"
                        "    if str(dest).endswith('dlwb-state.json'):\n"
                        "        raise RuntimeError('post-replace abort')\n"
                        "    return orig_rewrite(dest, content, mode=mode)\n"
                        "compose_gen.write_generated = fail_rewrite\n"
                        "compose_gen._cli([\n"
                        f"    'commit-traces-identity', {str(seed_file)!r},\n"
                        f"    '--backup-out', {str(backup_file)!r},\n"
                        f"    '--recovery-out', {str(recovery_file)!r},\n"
                        "])\n"
                    )
                    proc = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", driver],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("post-replace abort", proc.stderr)
                    self.assertTrue(state_path.exists())
                    self.assertEqual(schema.read_saved_values(state_path, environ=env).get(schema.TRACES_SCOPE), "fail-revert")
                    self.assertTrue(recovery_file.exists())
                    self.assertTrue((deploy_dir / ".dl08-traces-gen").exists())
                    rec = json.loads(recovery_file.read_text(encoding="utf-8"))
                    self.assertEqual(int((deploy_dir / ".dl08-traces-gen").read_text(encoding="utf-8").strip()), int(rec["post_gen"]))

                    restore_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; dl06_run_compose_gen dl08-state-restore "$2" "$3" "$4" "$5" "$6" "$7"',
                            "bash",
                            str(DEPLOY),
                            rec["state_path"],
                            "1" if rec["post_exists"] else "0",
                            rec["post_sha256"],
                            "1" if rec["pre_exists"] else "0",
                            rec["backup_path"],
                            str(rec["post_gen"]),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(restore_proc.returncode, 0, restore_proc.stderr)
                    if has_prior:
                        self.assertEqual(state_path.read_text(encoding="utf-8"), prior_bytes)
                    else:
                        self.assertFalse(state_path.exists())

    def test_dl08_state_from_env_state_json_roundtrip_preserves_explicit_traces_and_concurrent_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            deploy_dir.mkdir(parents=True, mode=0o700)
            doc_a = root / "state-a.json"
            doc_b = root / "state-b.json"

            # 1) Codex exact 3-step reproduction:
            #    state-from-env "$A" --set traces.enabled=true --set traces.scope=team
            #    -> state-from-env "$B" --state-json "$A"
            #    -> commit-traces-identity "$B"
            step123 = (
                'set -euo pipefail; source "$1"; '
                'dl06_run_compose_gen state-from-env "$2" --set traces.enabled=true --set traces.scope=team; '
                'dl06_run_compose_gen state-from-env "$3" --state-json "$2"; '
                'dl06_run_compose_gen commit-traces-identity "$3"'
            )
            env_cli = dict(env, DL_DEPLOY_DIR_CLI=str(deploy_dir))
            proc = subprocess.run(
                ["bash", "-c", step123, "bash", str(DEPLOY), str(doc_a), str(doc_b)],
                env=env_cli,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            state_path = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            self.assertTrue(state_path.exists())
            saved = schema.read_saved_values(state_path, environ=env_cli)
            self.assertIs(saved[schema.TRACES_ENABLED], True)
            self.assertEqual(saved[schema.TRACES_SCOPE], "team")
            self.assertTrue(UUID(saved[schema.TRACES_SERVER_ID]).int)

            # 2) Later --unset on $B merges per key without dropping traces.enabled=true from $A.
            unset_root = root / "merge-unset"
            unset_root.mkdir()
            u_env, u_deploy = _isolated_env(unset_root)
            u_deploy.mkdir(parents=True, mode=0o700)
            u_env_cli = dict(u_env, DL_DEPLOY_DIR_CLI=str(u_deploy))
            doc_u_a = unset_root / "ua.json"
            doc_u_b = unset_root / "ub.json"
            step_unset = (
                'set -euo pipefail; source "$1"; '
                'dl06_run_compose_gen state-from-env "$2" --set traces.enabled=true --set traces.scope=team; '
                'dl06_run_compose_gen state-from-env "$3" --state-json "$2" --unset traces.scope; '
                'dl06_run_compose_gen commit-traces-identity "$3"'
            )
            u_proc = subprocess.run(
                ["bash", "-c", step_unset, "bash", str(DEPLOY), str(doc_u_a), str(doc_u_b)],
                env=u_env_cli,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(u_proc.returncode, 0, u_proc.stdout + u_proc.stderr)
            u_saved = schema.read_saved_values(u_deploy / config_loader.DEFAULT_STATE_FILENAME, environ=u_env_cli)
            self.assertIs(u_saved[schema.TRACES_ENABLED], True)
            self.assertNotIn(schema.TRACES_SCOPE, u_saved)
            self.assertTrue(UUID(u_saved[schema.TRACES_SERVER_ID]).int)

            # 3) Genuinely inherited ('saved') values remain 'saved' across state-json so concurrent winner wins.
            conc_root = root / "concurrent-inherited"
            conc_root.mkdir()
            c_env, c_deploy = _isolated_env(conc_root)
            c_deploy.mkdir(parents=True, mode=0o700)
            c_env_cli = dict(c_env, DL_DEPLOY_DIR_CLI=str(c_deploy))
            c_state = c_deploy / config_loader.DEFAULT_STATE_FILENAME
            fixed_id = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
            c_state.write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": True, "traces.server_id": fixed_id}}) + "\n",
                encoding="utf-8",
            )
            doc_c_a = conc_root / "ca.json"
            doc_c_b = conc_root / "cb.json"
            prep_c = (
                'set -euo pipefail; source "$1"; '
                'dl06_run_compose_gen state-from-env "$2"; '
                'dl06_run_compose_gen state-from-env "$3" --state-json "$2"'
            )
            c_prep = subprocess.run(
                ["bash", "-c", prep_c, "bash", str(DEPLOY), str(doc_c_a), str(doc_c_b)],
                env=c_env_cli,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(c_prep.returncode, 0, c_prep.stdout + c_prep.stderr)
            # Concurrent writer disables traces before commit-traces-identity "$B".
            c_state.write_text(
                json.dumps({"schema_version": 1, "values": {"traces.enabled": False, "traces.server_id": fixed_id}}) + "\n",
                encoding="utf-8",
            )
            c_commit = subprocess.run(
                ["bash", "-c", 'set -euo pipefail; source "$1"; dl06_run_compose_gen commit-traces-identity "$2"', "bash", str(DEPLOY), str(doc_c_b)],
                env=c_env_cli,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(c_commit.returncode, 0, c_commit.stdout + c_commit.stderr)
            c_saved = schema.read_saved_values(c_state, environ=c_env_cli)
            self.assertIs(c_saved[schema.TRACES_ENABLED], False)
            self.assertEqual(c_saved[schema.TRACES_SERVER_ID], fixed_id)

            # 4) Codex P2 exact 5-step regression: --state-json round trip preserves carried unset on traces.server_id
            #    when provenance is 'generated', so commit-traces-identity "$B" persists $A's replacement UUID.
            rot_root = root / "roundtrip-unset-server-id"
            rot_root.mkdir()
            r_env, r_deploy = _isolated_env(rot_root)
            r_deploy.mkdir(parents=True, mode=0o700)
            r_env_cli = dict(r_env, DL_DEPLOY_DIR_CLI=str(r_deploy), MEGA2_DEPLOY_DIR=str(r_deploy))
            doc_r_a = rot_root / "ra.json"
            doc_r_b = rot_root / "rb.json"
            orig_uuid = "11111111-2222-4333-8444-555555555555"
            steps_1_to_4 = (
                'set -euo pipefail; source "$1"; '
                f'dl06_run_compose_gen state-from-env "$2" --set traces.enabled=true --set traces.server_id={orig_uuid}; '
                'dl06_run_compose_gen commit-traces-identity "$2"; '
                'dl06_run_compose_gen state-from-env "$2" --unset traces.server_id; '
                'dl06_run_compose_gen state-from-env "$3" --state-json "$2"'
            )
            r_prep = subprocess.run(
                ["bash", "-c", steps_1_to_4, "bash", str(DEPLOY), str(doc_r_a), str(doc_r_b)],
                env=r_env_cli,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r_prep.returncode, 0, r_prep.stdout + r_prep.stderr)
            doc_a_obj = json.loads(doc_r_a.read_text(encoding="utf-8"))
            doc_b_obj = json.loads(doc_r_b.read_text(encoding="utf-8"))
            replacement_uuid = doc_a_obj["values"][schema.TRACES_SERVER_ID]
            self.assertTrue(UUID(replacement_uuid).int)
            self.assertNotEqual(replacement_uuid, orig_uuid)
            self.assertEqual(doc_a_obj["provenance"][schema.TRACES_SERVER_ID], "generated")
            self.assertEqual(doc_a_obj["traces_ops"][schema.TRACES_SERVER_ID], "unset")
            self.assertEqual(doc_b_obj["values"][schema.TRACES_SERVER_ID], replacement_uuid)
            self.assertEqual(doc_b_obj["provenance"][schema.TRACES_SERVER_ID], "generated")
            self.assertEqual(doc_b_obj["traces_ops"][schema.TRACES_SERVER_ID], "unset")

            r_commit = subprocess.run(
                ["bash", "-c", 'set -euo pipefail; source "$1"; dl06_run_compose_gen commit-traces-identity "$2"', "bash", str(DEPLOY), str(doc_r_b)],
                env=r_env_cli,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r_commit.returncode, 0, r_commit.stdout + r_commit.stderr)
            r_saved = schema.read_saved_values(r_deploy / config_loader.DEFAULT_STATE_FILENAME, environ=r_env_cli)
            self.assertIs(r_saved[schema.TRACES_ENABLED], True)
            self.assertEqual(r_saved[schema.TRACES_SERVER_ID], replacement_uuid)
            self.assertNotEqual(r_saved[schema.TRACES_SERVER_ID], orig_uuid)

            # A genuinely new explicit config input in step 4 supersedes the carried unset.
            cfg_override = rot_root / "override.json"
            explicit_cfg_uuid = "33333333-4444-4555-8666-777777777777"
            cfg_override.write_text(
                json.dumps({"traces": {"server_id": explicit_cfg_uuid}}) + "\n",
                encoding="utf-8",
            )
            doc_r_c = rot_root / "rc.json"
            r_cfg = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; dl06_run_compose_gen state-from-env "$2" --state-json "$3" --config "$4"; dl06_run_compose_gen commit-traces-identity "$2"',
                    "bash",
                    str(DEPLOY),
                    str(doc_r_c),
                    str(doc_r_a),
                    str(cfg_override),
                ],
                env=r_env_cli,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(r_cfg.returncode, 0, r_cfg.stdout + r_cfg.stderr)
            self.assertEqual(json.loads(doc_r_c.read_text(encoding="utf-8"))["traces_ops"][schema.TRACES_SERVER_ID], "set")
            self.assertEqual(
                schema.read_saved_values(r_deploy / config_loader.DEFAULT_STATE_FILENAME, environ=r_env_cli)[schema.TRACES_SERVER_ID],
                explicit_cfg_uuid,
            )

            # Policy file symlink refusal says "policy file" rather than "state".
            sym_policy = rot_root / "policy-link.cedar"
            real_policy = rot_root / "real-policy.cedar"
            real_policy.write_text("permit(principal, action, resource);\n", encoding="utf-8")
            sym_policy.symlink_to(real_policy)
            with self.assertRaises(schema.ConfigError) as sym_exc:
                schema.load_state(
                    cli_values={"cedar.enforcement": "shadow", "cedar.policy_path": str(sym_policy)},
                    environ=r_env_cli,
                )
            self.assertEqual(sym_exc.exception.code, "UNSAFE_PATH")
            self.assertEqual(sym_exc.exception.key, "cedar.policy_path")
            self.assertIn("policy file", str(sym_exc.exception))

            sym_parent = rot_root / "policy-dir-link"
            real_dir = rot_root / "real-policy-dir"
            real_dir.mkdir()
            (real_dir / "nested.cedar").write_text("permit(principal, action, resource);\n", encoding="utf-8")
            sym_parent.symlink_to(real_dir)
            with self.assertRaises(schema.ConfigError) as sym_dir_exc:
                schema.load_state(
                    cli_values={"cedar.enforcement": "shadow", "cedar.policy_path": str(sym_parent / "nested.cedar")},
                    environ=r_env_cli,
                )
            self.assertEqual(sym_dir_exc.exception.code, "UNSAFE_PATH")
            self.assertEqual(sym_dir_exc.exception.key, "cedar.policy_path")
            self.assertIn("policy file", str(sym_dir_exc.exception))

    def test_dl08_explicit_stock_config_without_base_dir_enforces_push_auth_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _ = _isolated_env(root)
            env.pop("DL08_GUARD_BASE_ONLY", None)
            state_json = root / "state.json"
            state_json.write_text(
                json.dumps(
                    {
                        "values": {
                            "deployment.mode": "megaui",
                            "access.scope": "local",
                            "database.mode": "local",
                        }
                    }
                ),
                encoding="utf-8",
            )
            guard_cmd = 'set -euo pipefail; source "$1"; MODE=megaui; ACCESS=local; dl08_cedar_install_guard "$2" "$3" && echo GUARD_OK'

            # 1) Explicit stock /etc/mega2/config.toml without MEGA_BASE_DIR + review fails in BOTH final.json and YAML.
            bad_json = root / "final-stock-review.json"
            bad_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/config.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                    "MEGA_CEDAR__ENFORCEMENT": "shadow",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            bad_yaml = root / "compose-stock-review.yml"
            bad_yaml.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/config.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                "      MEGA_CEDAR__ENFORCEMENT: shadow\n",
                encoding="utf-8",
            )
            for label, target in (("final_json", bad_json), ("yaml", bad_yaml)):
                with self.subTest(format=label):
                    proc = subprocess.run(
                        ["bash", "-c", guard_cmd, "bash", str(DEPLOY), str(target), str(state_json)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("push_auth", proc.stdout + proc.stderr)

            # 2) Non-stock MEGA_CONFIG with review or stock /etc/mega2/config.toml with trunk passes in BOTH JSON and YAML.
            ok_custom_json = root / "final-custom-review.json"
            ok_custom_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/custom.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                    "MEGA_CEDAR__ENFORCEMENT": "shadow",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            ok_stock_trunk_json = root / "final-stock-trunk.json"
            ok_stock_trunk_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/config.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            ok_custom_yaml = root / "compose-custom-review.yml"
            ok_custom_yaml.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: review\n"
                "      MEGA_CEDAR__ENFORCEMENT: shadow\n",
                encoding="utf-8",
            )
            ok_stock_trunk_yaml = root / "compose-stock-trunk.yml"
            ok_stock_trunk_yaml.write_text(
                "services:\n  mega2:\n    network_mode: host\n    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/config.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n",
                encoding="utf-8",
            )
            for label, target in (
                ("custom_mega_config_json", ok_custom_json),
                ("stock_trunk_json", ok_stock_trunk_json),
                ("custom_mega_config_yaml", ok_custom_yaml),
                ("stock_trunk_yaml", ok_stock_trunk_yaml),
            ):
                with self.subTest(ok_case=label):
                    proc = subprocess.run(
                        ["bash", "-c", guard_cmd, "bash", str(DEPLOY), str(target), str(state_json)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("GUARD_OK", proc.stdout)

    def test_dl08_unset_traces_server_id_routes_through_compensating_commit_and_noop_semantics(self):
        schema._dl08_install_app_hooks()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) Absent-key / absent-state no-op: no deploy_dir, deploy-state.json, .lock, or .dl08-traces-gen created.
            absent_root = root / "absent"
            absent_root.mkdir()
            absent_env, absent_deploy = _isolated_env(absent_root)
            out_abs = _Stream()
            err_abs = _Stream()
            rc_abs = app.cli_main(["--unset", "traces.server_id"], environ=absent_env, stdout=out_abs, stderr=err_abs)
            self.assertEqual(rc_abs, 0, err_abs.text)
            self.assertFalse(absent_deploy.exists())

            # Existing state without any traces.* keys remains byte-for-byte untouched and writes no .dl08-traces-gen.
            non_trace_root = root / "non-trace"
            non_trace_root.mkdir()
            nt_env, nt_deploy = _isolated_env(non_trace_root)
            nt_deploy.mkdir(parents=True, mode=0o700)
            nt_state = nt_deploy / "deploy-state.json"
            nt_state.write_text(json.dumps({"schema_version": 1, "values": {"ports.postgres": 25433}}) + "\n", encoding="utf-8")
            nt_before = nt_state.read_bytes()
            rc_nt = app.cli_main(["--unset", "traces.server_id"], environ=nt_env, stdout=_Stream(), stderr=_Stream())
            self.assertEqual(rc_nt, 0)
            self.assertEqual(nt_state.read_bytes(), nt_before)
            self.assertFalse((nt_deploy / ".dl08-traces-gen").exists())

            # Non-Traces unset stays in remaining_unsets, while Traces unset is consumed by _dl08_commit_cli_traces.
            committed_nt, rem_nt = schema._dl08_commit_cli_traces(
                app,
                ["--unset", "ports.postgres"],
                nt_env,
                deferred_unsets=[(nt_state, ("ports.postgres",), nt_env, None)],
            )
            self.assertFalse(committed_nt)
            self.assertEqual(rem_nt, [(nt_state, ("ports.postgres",), nt_env, None)])

            # 2) Failed unset-only rotation rolls back on dir fsync OSError (first dir fsync AND post-replace state dir fsync).
            for fail_on_dir_call in (1, 2):
                with self.subTest(fail_on_dir_call=fail_on_dir_call):
                    case_root = root / f"fsync-fail-{fail_on_dir_call}"
                    case_root.mkdir()
                    env, deploy_dir = _isolated_env(case_root)
                    rc_seed = app.cli_main(["--set", "traces.enabled=true"], environ=env, stdout=_Stream(), stderr=_Stream())
                    self.assertEqual(rc_seed, 0)
                    state_path = deploy_dir / "deploy-state.json"
                    before_bytes = state_path.read_bytes()
                    before_uuid = json.loads(before_bytes.decode("utf-8"))["values"]["traces.server_id"]
                    before_gen = (deploy_dir / ".dl08-traces-gen").read_bytes()

                    real_fsync = schema.os.fsync
                    dir_calls = {"count": 0}

                    def _fail_dir_fsync(fd):
                        if stat.S_ISDIR(os.stat(fd).st_mode):
                            dir_calls["count"] += 1
                            if dir_calls["count"] == fail_on_dir_call:
                                raise OSError(5, "simulated directory fsync failure")
                        return real_fsync(fd)

                    out_fail = _Stream()
                    err_fail = _Stream()
                    with mock.patch.object(schema.os, "fsync", side_effect=_fail_dir_fsync):
                        rc_fail = app.cli_main(["--unset", "traces.server_id"], environ=env, stdout=out_fail, stderr=err_fail)
                    self.assertEqual(rc_fail, 2, out_fail.text + err_fail.text)
                    self.assertEqual(json.loads(err_fail.text)["error"]["code"], "OPERATION_FAILED")
                    self.assertEqual(state_path.read_bytes(), before_bytes)
                    self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["values"]["traces.server_id"], before_uuid)
                    self.assertEqual((deploy_dir / ".dl08-traces-gen").read_bytes(), before_gen)

            # 3) Successful unset-only rotation persists a NEW distinct non-nil UUID under lock.
            rot_root = root / "rotate-ok"
            rot_root.mkdir()
            rot_env, rot_deploy = _isolated_env(rot_root)
            self.assertEqual(app.cli_main(["--set", "traces.enabled=true"], environ=rot_env, stdout=_Stream(), stderr=_Stream()), 0)
            rot_state = rot_deploy / "deploy-state.json"
            old_uuid = json.loads(rot_state.read_text(encoding="utf-8"))["values"]["traces.server_id"]
            out_rot = _Stream()
            err_rot = _Stream()
            rc_rot = app.cli_main(["--unset", "traces.server_id"], environ=rot_env, stdout=out_rot, stderr=err_rot)
            self.assertEqual(rc_rot, 0, err_rot.text)
            new_uuid = json.loads(rot_state.read_text(encoding="utf-8"))["values"]["traces.server_id"]
            self.assertTrue(UUID(new_uuid).int)
            self.assertNotEqual(new_uuid, old_uuid)

    def test_dl08_wrapped_hooks_signature_parity(self):
        schema._dl08_install_app_hooks()
        pairs = (
            ("app.cli_main", app.cli_main, Path(app.__file__), "cli_main"),
            ("app.main", app.main, Path(app.__file__), "main"),
            ("config_loader.load_state", config_loader.load_state, Path(config_loader.__file__), "load_state"),
            ("config_loader.unset_saved_values", config_loader.unset_saved_values, Path(config_loader.__file__), "unset_saved_values"),
        )
        for label, wrapper, src_path, fn_name in pairs:
            with self.subTest(hook=label):
                self.assertTrue(getattr(wrapper, "_dl08_wrapped", False))
                orig = getattr(wrapper, "_dl08_orig", None)
                self.assertIsNotNone(orig)
                self.assertEqual(
                    inspect.signature(wrapper, follow_wrapped=False),
                    inspect.signature(orig, follow_wrapped=False),
                )
                tree = ast.parse(src_path.read_text(encoding="utf-8"))
                fn_node = next(
                    node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == fn_name
                )
                sig = inspect.signature(wrapper, follow_wrapped=False)
                ast_pos_names = [a.arg for a in fn_node.args.args]
                ast_kwonly_names = [a.arg for a in fn_node.args.kwonlyargs]
                live_pos = [
                    p.name for p in sig.parameters.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                ]
                live_kwonly = [
                    p.name for p in sig.parameters.values()
                    if p.kind == inspect.Parameter.KEYWORD_ONLY
                ]
                self.assertEqual(live_pos, ast_pos_names)
                self.assertEqual(live_kwonly, ast_kwonly_names)

    def test_dl08_reconciled_inherited_removal_allows_second_save_concurrent_reenable(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deploy-state.json"
            schema.save_state(schema.load_state(environ={}, cli_values={"traces.enabled": True}), p, environ={})
            a = schema.load_state(saved_path=p, environ={}, cli_values={"traces.scope": "east"})
            config_loader.unset_saved_values(p, ["traces.enabled"], environ={})
            schema.save_state(a, p, environ={})
            self.assertNotIn("traces.enabled", a.get("_dl08_explicit_resets") or set())
            b = schema.load_state(saved_path=p, environ={}, cli_values={"traces.enabled": True})
            schema.save_state(b, p, environ={})
            self.assertIs(schema.read_saved_values(p, environ={})["traces.enabled"], True)
            schema.apply_value(a, "traces.scope", "west", "cli", environ={})
            schema.save_state(a, p, environ={})
            saved_after = schema.read_saved_values(p, environ={})
            self.assertIs(saved_after.get("traces.enabled"), True)
            self.assertEqual(saved_after.get("traces.scope"), "west")

            # Explicit user reset still records in _dl08_explicit_resets and wins over disk.
            explicit_reset_state = schema.load_state(saved_path=p, environ={})
            schema.reset_value(explicit_reset_state, "traces.enabled")
            self.assertIn("traces.enabled", explicit_reset_state.get("_dl08_explicit_resets") or set())
            schema.save_state(explicit_reset_state, p, environ={})
            self.assertNotIn("traces.enabled", schema.read_saved_values(p, environ={}))

            # Analogous traces.server_id preservation across inherited disk-removal reconciliation + concurrent re-enable.
            p_id = Path(tmp) / "id-reconcile" / "deploy-state.json"
            old_id = "11111111-1111-4111-8111-111111111111"
            new_id = "22222222-2222-4222-8222-222222222222"
            schema.save_state(
                schema.load_state(environ={}, cli_values={"traces.enabled": False, "traces.server_id": old_id}),
                p_id,
                environ={},
            )
            a_id = schema.load_state(saved_path=p_id, environ={}, cli_values={"traces.scope": "east"})
            config_loader.unset_saved_values(p_id, ["traces.server_id"], environ={})
            schema.save_state(a_id, p_id, environ={})
            self.assertNotIn("traces.server_id", a_id.get("_dl08_explicit_resets") or set())
            b_id = schema.load_state(
                saved_path=p_id,
                environ={},
                cli_values={"traces.enabled": True, "traces.server_id": new_id},
            )
            schema.save_state(b_id, p_id, environ={})
            self.assertEqual(schema.read_saved_values(p_id, environ={})["traces.server_id"], new_id)
            schema.apply_value(a_id, "traces.scope", "west", "cli", environ={})
            schema.save_state(a_id, p_id, environ={})
            saved_id_after = schema.read_saved_values(p_id, environ={})
            self.assertEqual(saved_id_after.get("traces.server_id"), new_id)
            self.assertIs(saved_id_after.get("traces.enabled"), True)
            self.assertEqual(saved_id_after.get("traces.scope"), "west")

    def test_dl08_guard_fails_closed_on_invalid_or_missing_explicit_state_and_vanishing_prepared_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            legacy_target = root / "legacy-readable.cedar"
            legacy_target.write_text("permit(principal, action, resource);", encoding="utf-8")
            final_json = root / "final.json"
            final_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CEDAR__ENFORCEMENT": "shadow",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                    "MEGA_CEDAR__POLICY_PATH": str(legacy_target),
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            st_file = root / "st.json"
            script = 'source "$1"; MODE=megaui; ACCESS=local; dl08_cedar_install_guard "$2" "$3"'

            # 1) Invalid JSON, non-dict JSON, and unreadable explicit state must fail closed (no fallback).
            st_file.write_text('{"values":', encoding="utf-8")
            bad_json = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(final_json), str(st_file)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(bad_json.returncode, 0)
            self.assertIn(str(st_file), bad_json.stdout + bad_json.stderr)

            st_file.write_text("[]", encoding="utf-8")
            bad_nondict = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(final_json), str(st_file)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(bad_nondict.returncode, 0)
            self.assertIn(str(st_file), bad_nondict.stdout + bad_nondict.stderr)

            if os.geteuid() != 0:
                st_file.write_text('{"values":{}}', encoding="utf-8")
                os.chmod(st_file, 0o000)
                try:
                    bad_perm = subprocess.run(
                        ["bash", "-c", script, "bash", str(DEPLOY), str(final_json), str(st_file)],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(bad_perm.returncode, 0)
                    self.assertIn(str(st_file), bad_perm.stdout + bad_perm.stderr)
                finally:
                    os.chmod(st_file, 0o600)

            # 2) Missing explicit state fails closed with no fallback state, and does NOT fall through when fallback exists.
            st_file.unlink()
            missing_no_fb = subprocess.run(
                ["bash", "-c", script, "bash", str(DEPLOY), str(final_json), str(st_file)],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(missing_no_fb.returncode, 0)
            self.assertIn(str(st_file), missing_no_fb.stdout + missing_no_fb.stderr)

            fb_tmp = root / "fb-tmp"
            fb_tmp.mkdir()
            (fb_tmp / "dlwb-state.json").write_text('{"values":{"deployment.mode":"megaui"}}', encoding="utf-8")
            missing_with_fb = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$4"; STATE_DIR="$5"; MODE=megaui; ACCESS=local; dl08_cedar_install_guard "$2" "$3"',
                    "bash",
                    str(DEPLOY),
                    str(final_json),
                    str(st_file),
                    str(fb_tmp),
                    str(deploy_dir),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(missing_with_fb.returncode, 0)
            self.assertIn(str(st_file), missing_with_fb.stdout + missing_with_fb.stderr)

            # 3) Intentional --base-only check omitting state still succeeds.
            base_only_ok = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; dl08_cedar_install_guard --base-only "$2" && echo BASE_ONLY_OK',
                    "bash",
                    str(DEPLOY),
                    str(ROOT / "linux-megaui-compose.yml"),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(base_only_ok.returncode, 0, base_only_ok.stdout + base_only_ok.stderr)
            self.assertIn("BASE_ONLY_OK", base_only_ok.stdout)

            # 4) apply_stack fails closed if prepared dlwb-state.json vanishes before commit-traces-identity.
            deploy_dir.mkdir(parents=True, exist_ok=True)
            auth_dir = deploy_dir / "secrets" / "mega2"
            auth_dir.mkdir(parents=True, mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            (fake_bin / "docker").write_text(
                "#!/usr/bin/env bash\n"
                "if [[ \"$*\" == *\"--format json\"* ]]; then\n"
                "  echo '{\"services\":{\"mega2\":{\"image\":\"genedna/mega2:latest\",\"environment\":{\"MEGA_MONOREPO__PUSH_POLICY\":\"review\",\"MEGA_CEDAR__ENFORCEMENT\":\"off\"}}}}'\n"
                "  exit 0\n"
                "fi\n"
                "if [[ \"$*\" == *\"compose\"* && \"$*\" == *\"up\"* ]]; then\n"
                "  echo \"DOCKER_UP_CALLED\" >&2\n"
                "  exit 99\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            (fake_bin / "docker").chmod(0o700)
            vanish_env = {**env, "PATH": f"{fake_bin}:{env['PATH']}"}
            vanish_script = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$2/secrets/mega2"; GATEWAY_DIR="$2/secrets/mega2"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$3"; COMPOSE_DIR="$4"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=megaui; ACCESS=local; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP=""; DOMAIN=""; '
                'PORT_MEGA2=18000; PORT_WEB=7001; PORT_COLLAB=7002; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'dlwb_prepare_override() { '
                '  printf "services:\\n  mega2:\\n    environment:\\n      MEGA_MONOREPO__PUSH_POLICY: review\\n" >"$TMP_DIR/dlwb-override.yml"; '
                '  DLWB_OVERRIDE_FILE="$TMP_DIR/dlwb-override.yml"; DLWB_OVERRIDE_IMAGES_ONLY=1; '
                '  printf \'%s\\n\' \'{"values":{"deployment.mode":"megaui","access.scope":"local","monorepo.push_policy":"review","traces.enabled":true,"images.pull_policy":"never"}}\' >"$TMP_DIR/dlwb-state.json"; '
                '  DLWB_STATE_FILE="$TMP_DIR/dlwb-state.json"; '
                '}; '
                'dl07_backup_publication() { rm -f "$TMP_DIR/dlwb-state.json"; }; '
                'dl07_arm_rollback_traps() { :; }; '
                'dl07_restore_publication() { :; }; '
                'dl06_stamp_scope_labels() { DL06_LABELS_FILE="$TMP_DIR/dl06-labels.yml"; printf "services: {}\\n" >"$DL06_LABELS_FILE"; }; '
                'dl06_verify_final_labels() { :; }; '
                'dl06_orb_dns_probe() { :; }; '
                'dl_credentials() { return 0; }; '
                'run_builder() { echo "unchanged"; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack'
            )
            vanish_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    vanish_script,
                    "bash",
                    str(DEPLOY),
                    str(deploy_dir),
                    str(ROOT / "linux-megaui-compose.yml"),
                    str(ROOT),
                ],
                env=vanish_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(vanish_proc.returncode, 0)
            self.assertNotIn("DOCKER_UP_CALLED", vanish_proc.stderr)
            self.assertIn("Prepared Traces/Cedar state file is missing", vanish_proc.stdout + vanish_proc.stderr)

    def test_dl08_explicit_reset_underived_save_rotates_once_and_reuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deploy-state.json"
            schema.save_state(schema.load_state(cli_values={"traces.enabled": True}, environ={}), p, environ={})
            first_id = schema.read_saved_values(p, environ={})["traces.server_id"]

            a = schema.load_state(saved_path=p, environ={})
            schema.reset_value(a, "traces.server_id")
            schema.save_state(a, p, environ={})
            rotated = schema.read_saved_values(p, environ={})["traces.server_id"]

            self.assertTrue(UUID(rotated).int)
            self.assertNotEqual(rotated, first_id)
            self.assertEqual(a["values"]["traces.server_id"], rotated)
            self.assertEqual(a["value_states"]["traces.server_id"], "explicit")
            self.assertEqual(a["provenance"]["traces.server_id"], "generated")
            self.assertNotIn("traces.server_id", a.get("_dl08_explicit_resets") or set())

            schema.apply_value(a, "traces.scope", "east", "tui", environ={})
            schema.save_state(a, p, environ={})
            saved_after = schema.read_saved_values(p, environ={})
            self.assertEqual(saved_after["traces.server_id"], rotated)
            self.assertEqual(saved_after["traces.scope"], "east")
            self.assertEqual(a["values"]["traces.server_id"], rotated)

    def test_dl08_explicit_reset_derived_save_rotates_once_and_reuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deploy-state.json"
            schema.save_state(schema.load_state(cli_values={"traces.enabled": True}, environ={}), p, environ={})
            first_id = schema.read_saved_values(p, environ={})["traces.server_id"]

            a = schema.load_state(saved_path=p, environ={})
            schema.reset_value(a, "traces.server_id")
            schema.derive_values(a, environ={})
            derived_id = a["values"]["traces.server_id"]
            self.assertTrue(UUID(derived_id).int)
            self.assertNotEqual(derived_id, first_id)
            self.assertEqual(a["provenance"]["traces.server_id"], "generated")

            schema.save_state(a, p, environ={})
            self.assertEqual(schema.read_saved_values(p, environ={})["traces.server_id"], derived_id)
            self.assertNotIn("traces.server_id", a.get("_dl08_explicit_resets") or set())

            schema.apply_value(a, "traces.scope", "west", "tui", environ={})
            schema.save_state(a, p, environ={})
            saved_after = schema.read_saved_values(p, environ={})
            self.assertEqual(saved_after["traces.server_id"], derived_id)
            self.assertEqual(saved_after["traces.scope"], "west")
            self.assertEqual(a["values"]["traces.server_id"], derived_id)

    def test_dl08_explicit_reset_committed_then_intervening_rotation_preserved_on_scope_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            for derive_before_save in (False, True):
                with self.subTest(derive_before_save=derive_before_save):
                    p = Path(tmp) / f"derive-{derive_before_save}" / "deploy-state.json"
                    schema.save_state(
                        schema.load_state(cli_values={"traces.enabled": True}, environ={}),
                        p,
                        environ={},
                    )
                    first_id = schema.read_saved_values(p, environ={})["traces.server_id"]

                    a = schema.load_state(saved_path=p, environ={})
                    schema.reset_value(a, "traces.server_id")
                    if derive_before_save:
                        schema.derive_values(a, environ={})
                    schema.save_state(a, p, environ={})
                    a_rotated = schema.read_saved_values(p, environ={})["traces.server_id"]
                    self.assertNotEqual(a_rotated, first_id)
                    self.assertNotIn("traces.server_id", a.get("_dl08_explicit_resets") or set())

                    b = schema.load_state(saved_path=p, environ={})
                    schema.reset_value(b, "traces.server_id")
                    schema.save_state(b, p, environ={})
                    b_rotated = schema.read_saved_values(p, environ={})["traces.server_id"]
                    self.assertTrue(UUID(b_rotated).int)
                    self.assertNotEqual(b_rotated, a_rotated)

                    schema.apply_value(a, "traces.scope", "central", "tui", environ={})
                    schema.save_state(a, p, environ={})
                    final_saved = schema.read_saved_values(p, environ={})
                    self.assertEqual(final_saved["traces.server_id"], b_rotated)
                    self.assertEqual(final_saved["traces.scope"], "central")
                    self.assertEqual(a["values"]["traces.server_id"], b_rotated)
                    self.assertEqual(a["provenance"]["traces.server_id"], "saved")

    def test_dl08_failed_save_preserves_pending_explicit_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deploy-state.json"
            schema.save_state(schema.load_state(cli_values={"traces.enabled": True}, environ={}), p, environ={})
            first_id = schema.read_saved_values(p, environ={})["traces.server_id"]

            a = schema.load_state(saved_path=p, environ={})
            schema.reset_value(a, "traces.server_id")
            self.assertIn("traces.server_id", a.get("_dl08_explicit_resets") or set())

            with mock.patch.object(schema, "_dl08_atomic_write_bytes", side_effect=OSError("simulated write failure")):
                with self.assertRaises(OSError):
                    schema.save_state(a, p, environ={})

            self.assertIn("traces.server_id", a.get("_dl08_explicit_resets") or set())
            self.assertIsNone(a["values"]["traces.server_id"])
            self.assertEqual(a["provenance"]["traces.server_id"], "default")
            self.assertEqual(schema.read_saved_values(p, environ={})["traces.server_id"], first_id)

            schema.save_state(a, p, environ={})
            rotated = schema.read_saved_values(p, environ={})["traces.server_id"]
            self.assertTrue(UUID(rotated).int)
            self.assertNotEqual(rotated, first_id)
            self.assertNotIn("traces.server_id", a.get("_dl08_explicit_resets") or set())
            self.assertEqual(a["values"]["traces.server_id"], rotated)
            self.assertEqual(a["provenance"]["traces.server_id"], "generated")

    def test_dl08_concurrent_scope_edit_with_underived_reset_syncs_caller_and_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deploy-state.json"
            schema.save_state(schema.load_state(environ={}, cli_values={"traces.enabled": True}), p, environ={})
            initial_id = schema.read_saved_values(p, environ={})["traces.server_id"]

            a = schema.load_state(saved_path=p, environ={})
            schema.reset_value(a, "traces.server_id")
            b = schema.load_state(saved_path=p, environ={}, cli_values={"traces.scope": "east"})
            schema.save_state(b, p, environ={})

            with mock.patch.object(schema, "_dl08_atomic_write_bytes", side_effect=OSError("simulated write failure")):
                with self.assertRaises(OSError):
                    schema.save_state(a, p, environ={})
            self.assertIsNone(a["values"]["traces.server_id"])
            self.assertEqual(a["provenance"]["traces.server_id"], "default")
            self.assertIn("traces.server_id", a.get("_dl08_explicit_resets") or set())
            self.assertIsNone(a["values"]["traces.scope"])

            schema.save_state(a, p, environ={})
            disk = schema.read_saved_values(p, environ={})
            self.assertEqual(disk["traces.scope"], "east")
            self.assertTrue(UUID(disk["traces.server_id"]).int)
            self.assertNotEqual(disk["traces.server_id"], initial_id)
            self.assertEqual(a["values"]["traces.server_id"], disk["traces.server_id"])
            self.assertEqual(a["values"]["traces.scope"], "east")
            self.assertEqual(a["provenance"]["traces.server_id"], "generated")
            self.assertNotIn("traces.server_id", a.get("_dl08_explicit_resets") or set())

            reloaded = schema.load_state(saved_path=p, environ={})
            self.assertEqual(_render(a), _render(reloaded))
            env_a = compose_gen.build_model(a)["services"]["mega2"]["environment"]
            env_disk = compose_gen.build_model(reloaded)["services"]["mega2"]["environment"]
            self.assertEqual(env_a, env_disk)
            self.assertEqual(env_a["MEGA_TRACES__SERVER_ID"], disk["traces.server_id"])
            self.assertEqual(env_a["MEGA_TRACES__SCOPE"], "east")

    def test_dl08_stale_snapshot_reenable_after_unset_generates_fresh_id_and_preserves_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "deploy-state.json"
            old = "11111111-1111-4111-8111-111111111111"
            seed = schema.load_state(environ={}, cli_values={"traces.enabled": False, "traces.server_id": old})
            schema.save_state(seed, p, environ={})
            a = schema.load_state(saved_path=p, environ={}, cli_values={"traces.enabled": True})
            config_loader.unset_saved_values(p, ["traces.server_id"], environ={})
            self.assertNotIn("traces.server_id", schema.read_saved_values(p, environ={}))

            schema.save_state(a, p, environ={})
            disk = schema.read_saved_values(p, environ={})
            self.assertTrue(UUID(disk["traces.server_id"]).int)
            self.assertNotEqual(disk["traces.server_id"], old)
            self.assertEqual(a["values"]["traces.server_id"], disk["traces.server_id"])
            self.assertEqual(a["provenance"]["traces.server_id"], "generated")

            explicit_id = "33333333-3333-4333-8333-333333333333"
            p_exp = Path(tmp) / "explicit" / "deploy-state.json"
            seed_exp = schema.load_state(environ={}, cli_values={"traces.enabled": False, "traces.server_id": old})
            schema.save_state(seed_exp, p_exp, environ={})
            b = schema.load_state(
                saved_path=p_exp,
                environ={},
                cli_values={"traces.enabled": True, "traces.server_id": explicit_id},
            )
            config_loader.unset_saved_values(p_exp, ["traces.server_id"], environ={})
            self.assertNotIn("traces.server_id", schema.read_saved_values(p_exp, environ={}))

            schema.save_state(b, p_exp, environ={})
            disk_exp = schema.read_saved_values(p_exp, environ={})
            self.assertEqual(disk_exp["traces.server_id"], explicit_id)
            self.assertEqual(b["values"]["traces.server_id"], explicit_id)
            self.assertEqual(b["provenance"]["traces.server_id"], "cli")

            # Reusing a caller state whose generated identity was already committed must
            # generate a fresh UUID after unset rather than resurrecting the removed ID.
            p_gen = Path(tmp) / "reused-generated" / "deploy-state.json"
            a_gen = schema.load_state(environ={}, cli_values={"traces.enabled": True})
            schema.save_state(a_gen, p_gen, environ={})
            old_gen = a_gen["values"]["traces.server_id"]
            self.assertEqual(a_gen["provenance"]["traces.server_id"], "generated")
            config_loader.unset_saved_values(p_gen, ["traces.enabled", "traces.server_id"], environ={})
            self.assertNotIn("traces.server_id", schema.read_saved_values(p_gen, environ={}))
            schema.apply_value(a_gen, "traces.enabled", True, "cli", environ={})
            schema.save_state(a_gen, p_gen, environ={})
            disk_gen = schema.read_saved_values(p_gen, environ={})
            self.assertTrue(UUID(disk_gen["traces.server_id"]).int)
            self.assertNotEqual(disk_gen["traces.server_id"], old_gen)
            self.assertEqual(a_gen["values"]["traces.server_id"], disk_gen["traces.server_id"])
            self.assertEqual(a_gen["provenance"]["traces.server_id"], "generated")

            # A genuinely pending (never-committed) generated rotation preserves its candidate
            # even if the on-disk ID was removed before the rotation committed.
            p_pend = Path(tmp) / "pending-rotation" / "deploy-state.json"
            seed_pend = schema.load_state(environ={}, cli_values={"traces.enabled": True})
            schema.save_state(seed_pend, p_pend, environ={})
            c_pend = schema.load_state(saved_path=p_pend, environ={})
            schema.reset_value(c_pend, "traces.server_id")
            schema.derive_values(c_pend, environ={})
            pending_id = c_pend["values"]["traces.server_id"]
            self.assertEqual(c_pend["provenance"]["traces.server_id"], "generated")
            config_loader.unset_saved_values(p_pend, ["traces.server_id"], environ={})
            schema.save_state(c_pend, p_pend, environ={})
            self.assertEqual(schema.read_saved_values(p_pend, environ={})["traces.server_id"], pending_id)
            self.assertEqual(c_pend["values"]["traces.server_id"], pending_id)
            self.assertEqual(c_pend["provenance"]["traces.server_id"], "generated")

    def test_dl08_nested_locked_and_ordinary_save_reuse_valid_server_id_while_explicit_unsets_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) Nested save inside locked_saved_state reuses valid on-disk server_id (Codex P2-1 repro).
            p_nested = root / "nested" / "deploy-state.json"
            schema.save_state(schema.load_state(cli_values={"traces.enabled": True}, environ={}), p_nested, environ={})
            original_nested = schema.read_saved_values(p_nested, environ={})["traces.server_id"]
            incoming_nested = schema._blank_state()
            schema.apply_mapping(incoming_nested, {"traces.enabled": True, "traces.scope": "east"}, "saved", environ={})
            with schema.locked_saved_state(p_nested, environ={}):
                schema.save_state(incoming_nested, p_nested, environ={})
            saved_nested = schema.read_saved_values(p_nested, environ={})
            self.assertEqual(saved_nested["traces.server_id"], original_nested)
            self.assertIs(saved_nested["traces.enabled"], True)

            # 2) Ordinary unlocked save with the identical incoming mapping reuses valid on-disk server_id.
            p_ordinary = root / "ordinary" / "deploy-state.json"
            schema.save_state(schema.load_state(cli_values={"traces.enabled": True}, environ={}), p_ordinary, environ={})
            original_ordinary = schema.read_saved_values(p_ordinary, environ={})["traces.server_id"]
            incoming_ordinary = schema._blank_state()
            schema.apply_mapping(incoming_ordinary, {"traces.enabled": True, "traces.scope": "east"}, "saved", environ={})
            schema.save_state(incoming_ordinary, p_ordinary, environ={})
            saved_ordinary = schema.read_saved_values(p_ordinary, environ={})
            self.assertEqual(saved_ordinary["traces.server_id"], original_ordinary)
            self.assertIs(saved_ordinary["traces.enabled"], True)

            # 3) Explicit unsets via unset_saved_values and deferred cli_main unsets keep working per key.
            schema.save_state(
                schema.load_state(cli_values={"traces.enabled": True, "traces.scope": "east"}, environ={}),
                p_nested,
                environ={},
            )
            stable_id = schema.read_saved_values(p_nested, environ={})["traces.server_id"]
            self.assertTrue(config_loader.unset_saved_values(p_nested, ["traces.scope"], environ={}))
            after_scope_unset = schema.read_saved_values(p_nested, environ={})
            self.assertNotIn("traces.scope", after_scope_unset)
            self.assertEqual(after_scope_unset["traces.server_id"], stable_id)

            # Deferred non-trace unset via app.cli_main preserves traces.server_id.
            cli_dir = root / "cli-defer"
            cli_dir.mkdir()
            cli_env = {"MEGA2_DEPLOY_DIR": str(cli_dir), "HOME": str(root)}
            cli_state_path = cli_dir / config_loader.DEFAULT_STATE_FILENAME
            schema.save_state(
                schema.load_state(
                    cli_values={"traces.enabled": True, "ports.postgres": 15433},
                    environ=cli_env,
                ),
                cli_state_path,
                environ=cli_env,
            )
            cli_id = schema.read_saved_values(cli_state_path, environ=cli_env)["traces.server_id"]
            rc_defer = app.cli_main(["--unset", "ports.postgres"], environ=cli_env, stdout=_Stream(), stderr=_Stream())
            self.assertEqual(rc_defer, 0)
            after_defer = schema.read_saved_values(cli_state_path, environ=cli_env)
            self.assertNotIn("ports.postgres", after_defer)
            self.assertEqual(after_defer["traces.server_id"], cli_id)

            # Explicit unset of traces.server_id while disabled removes it; while enabled rotates it.
            schema.save_state(
                schema.load_state(
                    cli_values={"traces.enabled": False, "traces.server_id": cli_id},
                    environ=cli_env,
                ),
                cli_state_path,
                environ=cli_env,
            )
            self.assertTrue(config_loader.unset_saved_values(cli_state_path, ["traces.server_id"], environ=cli_env))
            self.assertNotIn("traces.server_id", schema.read_saved_values(cli_state_path, environ=cli_env))

    def test_dl08_sigterm_before_replace_recovery_preserves_later_writer_generation(self):
        import signal

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def _write_seed(deploy_dir, seed_path, scope_val):
                env = dict(os.environ)
                env["MEGA2_DEPLOY_DIR"] = str(deploy_dir)
                env["HOME"] = str(root)
                st = compose_gen.state_from_env(
                    env,
                    cli_ops=[("set", "traces.enabled=true"), ("set", f"traces.scope={scope_val}")],
                )
                seed_doc = {
                    "values": st["values"],
                    "value_states": st["value_states"],
                    "provenance": st["provenance"],
                    "traces_ops": st.get("_dl08_trace_ops") or {},
                }
                seed_path.write_text(json.dumps(seed_doc, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
                return env

            driver_sigterm = root / "driver_sigterm.py"
            driver_sigterm.write_text(
                "import os, pathlib, signal, sys\n"
                f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                "from deploy_local.py import compose_gen, options_schema\n"
                "orig_write = options_schema._dl08_atomic_write_bytes\n"
                "def wrapped_write(target_path, payload, mode=0o600, *, on_replaced=None):\n"
                "    if pathlib.Path(target_path).name == 'deploy-state.json':\n"
                "        os.kill(os.getpid(), signal.SIGTERM)\n"
                "    return orig_write(target_path, payload, mode=mode, on_replaced=on_replaced)\n"
                "options_schema._dl08_atomic_write_bytes = wrapped_write\n"
                "raise SystemExit(compose_gen._cli(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            restore_cmd = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'TUI_LOG="$TMP_DIR/tui.log"; '
                'DL08_STATE_ROLLBACK_ARMED=1; DL08_STATE_META_COMMITTED=0; '
                'DL08_STATE_RECOVERY_FILE="$2"; '
                'dl08_restore_saved_state'
            )

            # 1) Generation-only bump by a later writer after interrupted first enable preserves gen=2.
            deploy_gen_only = root / "later-gen-only"
            deploy_gen_only.mkdir(mode=0o700)
            seed_a = root / "seed-a.json"
            bak_a = root / "bak-a.bak"
            rec_a = root / "rec-a.json"
            env_a = _write_seed(deploy_gen_only, seed_a, "beta")
            proc_kill = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(driver_sigterm),
                    "commit-traces-identity",
                    str(seed_a),
                    "--backup-out",
                    str(bak_a),
                    "--recovery-out",
                    str(rec_a),
                ],
                env=env_a,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_kill.returncode, -signal.SIGTERM, proc_kill.stdout + proc_kill.stderr)
            state_a = deploy_gen_only / "deploy-state.json"
            gen_a = deploy_gen_only / ".dl08-traces-gen"
            self.assertFalse(state_a.exists())
            self.assertTrue(gen_a.exists())
            self.assertEqual(gen_a.read_text(encoding="utf-8").strip(), "1")

            # Simulate a later writer advancing .dl08-traces-gen to 2 before recovery runs.
            rec_doc = json.loads(rec_a.read_text(encoding="utf-8"))
            self.assertFalse(rec_doc["pre_exists"])
            self.assertFalse(rec_doc["pre_gen_exists"])
            self.assertEqual(rec_doc["pre_gen"], 0)
            gen_a.write_text("2\n", encoding="utf-8")

            proc_res = subprocess.run(
                ["bash", "-c", restore_cmd, "bash", str(DEPLOY), str(rec_a)],
                env=env_a,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_res.returncode, 0, proc_res.stdout + proc_res.stderr)
            self.assertFalse(state_a.exists())
            self.assertTrue(gen_a.exists())
            self.assertEqual(gen_a.read_text(encoding="utf-8").strip(), "2")

            # 2) Later writer committing state + generation after interrupted first enable preserves both.
            deploy_commit_later = root / "later-full-commit"
            deploy_commit_later.mkdir(mode=0o700)
            seed_b = root / "seed-b.json"
            bak_b = root / "bak-b.bak"
            rec_b = root / "rec-b.json"
            env_b = _write_seed(deploy_commit_later, seed_b, "beta")
            proc_kill_b = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(driver_sigterm),
                    "commit-traces-identity",
                    str(seed_b),
                    "--backup-out",
                    str(bak_b),
                    "--recovery-out",
                    str(rec_b),
                ],
                env=env_b,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_kill_b.returncode, -signal.SIGTERM, proc_kill_b.stdout + proc_kill_b.stderr)
            later_cli = subprocess.run(
                ["bash", str(DEPLOY), "--set", "traces.enabled=true", "--set", "traces.scope=winner"],
                env=env_b,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(later_cli.returncode, 0, later_cli.stdout + later_cli.stderr)
            proc_res_b = subprocess.run(
                ["bash", "-c", restore_cmd, "bash", str(DEPLOY), str(rec_b)],
                env=env_b,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_res_b.returncode, 0, proc_res_b.stdout + proc_res_b.stderr)
            state_b = deploy_commit_later / "deploy-state.json"
            gen_b = deploy_commit_later / ".dl08-traces-gen"
            self.assertTrue(state_b.is_file())
            self.assertEqual(schema.read_saved_values(state_b, environ=env_b)["traces.scope"], "winner")
            self.assertEqual(gen_b.read_text(encoding="utf-8").strip(), "2")

            # 3) Interrupted first enable with a pre-existing .dl08-traces-gen restores its prior generation.
            deploy_prior_gen = root / "prior-gen-absent-state"
            deploy_prior_gen.mkdir(mode=0o700)
            gen_c = deploy_prior_gen / ".dl08-traces-gen"
            gen_c.write_text("3\n", encoding="utf-8")
            os.chmod(gen_c, 0o600)
            seed_c = root / "seed-c.json"
            bak_c = root / "bak-c.bak"
            rec_c = root / "rec-c.json"
            env_c = _write_seed(deploy_prior_gen, seed_c, "gamma")
            proc_kill_c = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(driver_sigterm),
                    "commit-traces-identity",
                    str(seed_c),
                    "--backup-out",
                    str(bak_c),
                    "--recovery-out",
                    str(rec_c),
                ],
                env=env_c,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_kill_c.returncode, -signal.SIGTERM, proc_kill_c.stdout + proc_kill_c.stderr)
            self.assertFalse((deploy_prior_gen / "deploy-state.json").exists())
            self.assertEqual(gen_c.read_text(encoding="utf-8").strip(), "4")
            proc_res_c = subprocess.run(
                ["bash", "-c", restore_cmd, "bash", str(DEPLOY), str(rec_c)],
                env=env_c,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_res_c.returncode, 0, proc_res_c.stdout + proc_res_c.stderr)
            self.assertFalse((deploy_prior_gen / "deploy-state.json").exists())
            self.assertEqual(gen_c.read_text(encoding="utf-8").strip(), "3")

    def test_dl08_two_phase_recovery_preserves_identical_later_writer(self):
        import signal

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixed_id = "11111111-1111-4111-8111-111111111111"

            def _write_identical_seed(deploy_dir, seed_path):
                env = dict(os.environ)
                env["MEGA2_DEPLOY_DIR"] = str(deploy_dir)
                env["HOME"] = str(root)
                st = compose_gen.state_from_env(
                    env,
                    cli_ops=[
                        ("set", "traces.enabled=true"),
                        ("set", f"traces.server_id={fixed_id}"),
                        ("set", "traces.scope=beta"),
                    ],
                )
                seed_doc = {
                    "values": st["values"],
                    "value_states": st["value_states"],
                    "provenance": st["provenance"],
                    "traces_ops": st.get("_dl08_trace_ops") or {},
                }
                seed_path.write_text(json.dumps(seed_doc, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
                return env

            driver_phase_kill = root / "driver_phase_kill.py"
            driver_phase_kill.write_text(
                "import json, os, pathlib, signal, sys\n"
                f"sys.path.insert(0, {str(ROOT / 'scripts')!r})\n"
                "from deploy_local.py import compose_gen, options_schema\n"
                "kill_point = os.environ['DL08_TEST_KILL_POINT']\n"
                "orig_write_gen = options_schema._dl08_write_traces_gen\n"
                "orig_write_bytes = options_schema._dl08_atomic_write_bytes\n"
                "def wrapped_write_gen(saved_path, gen_val, environ=None, *, on_replaced=None):\n"
                "    if kill_point == 'before-gen-write':\n"
                "        os.kill(os.getpid(), signal.SIGTERM)\n"
                "    return orig_write_gen(saved_path, gen_val, environ=environ, on_replaced=on_replaced)\n"
                "def wrapped_write_bytes(target_path, payload, mode=0o600, *, on_replaced=None):\n"
                "    name = pathlib.Path(target_path).name\n"
                "    if kill_point == 'after-gen-write' and name.startswith('rec-'):\n"
                "        doc = json.loads(payload.decode('utf-8'))\n"
                "        if doc.get('phase') == 'commit':\n"
                "            os.kill(os.getpid(), signal.SIGTERM)\n"
                "    if kill_point == 'before-replace' and name == 'deploy-state.json':\n"
                "        os.kill(os.getpid(), signal.SIGTERM)\n"
                "    return orig_write_bytes(target_path, payload, mode=mode, on_replaced=on_replaced)\n"
                "options_schema._dl08_write_traces_gen = wrapped_write_gen\n"
                "options_schema._dl08_atomic_write_bytes = wrapped_write_bytes\n"
                "raise SystemExit(compose_gen._cli(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            restore_cmd = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                'TUI_LOG="$TMP_DIR/tui.log"; '
                'DL08_STATE_ROLLBACK_ARMED=1; DL08_STATE_META_COMMITTED=0; '
                'DL08_STATE_RECOVERY_FILE="$2"; '
                'dl08_restore_saved_state'
            )

            for kill_point, expected_phase, gen_written_by_a, expected_gen_after_b in (
                ("before-gen-write", "gen_only", False, "1"),
                ("after-gen-write", "gen_only", True, "2"),
                ("before-replace", "commit", True, "2"),
            ):
                with self.subTest(kill_point=kill_point):
                    deploy_dir = root / f"deploy-{kill_point}"
                    deploy_dir.mkdir(mode=0o700)
                    seed_a = root / f"seed-a-{kill_point}.json"
                    seed_b = root / f"seed-b-{kill_point}.json"
                    bak_a = root / f"bak-a-{kill_point}.bak"
                    rec_a = root / f"rec-a-{kill_point}.json"
                    env_a = _write_identical_seed(deploy_dir, seed_a)
                    _write_identical_seed(deploy_dir, seed_b)

                    proc_kill = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(driver_phase_kill),
                            "commit-traces-identity",
                            str(seed_a),
                            "--backup-out",
                            str(bak_a),
                            "--recovery-out",
                            str(rec_a),
                        ],
                        env={**env_a, "DL08_TEST_KILL_POINT": kill_point},
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_kill.returncode, -signal.SIGTERM, proc_kill.stdout + proc_kill.stderr)

                    state_path = deploy_dir / "deploy-state.json"
                    gen_path = deploy_dir / ".dl08-traces-gen"
                    self.assertFalse(state_path.exists())
                    self.assertEqual(gen_path.exists(), gen_written_by_a)
                    rec_doc = json.loads(rec_a.read_text(encoding="utf-8"))
                    self.assertEqual(rec_doc["phase"], expected_phase)

                    # Unmodified writer B commits the exact same server_id/scope under lock.
                    with mock.patch.dict(os.environ, env_a, clear=True):
                        rc_b = compose_gen._cli(["commit-traces-identity", str(seed_b)])
                    self.assertEqual(rc_b, 0)
                    self.assertTrue(state_path.is_file())
                    self.assertEqual(gen_path.read_text(encoding="utf-8").strip(), expected_gen_after_b)
                    bytes_b = state_path.read_bytes()

                    # A's recovery runs afterward and MUST preserve B's deploy-state.json and .dl08-traces-gen.
                    proc_res = subprocess.run(
                        ["bash", "-c", restore_cmd, "bash", str(DEPLOY), str(rec_a)],
                        env=env_a,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_res.returncode, 0, proc_res.stdout + proc_res.stderr)
                    self.assertTrue(state_path.is_file())
                    self.assertEqual(state_path.read_bytes(), bytes_b)
                    self.assertTrue(gen_path.is_file())
                    self.assertEqual(gen_path.read_text(encoding="utf-8").strip(), expected_gen_after_b)
                    saved_vals = schema.read_saved_values(state_path, environ=env_a)
                    self.assertEqual(saved_vals[schema.TRACES_SERVER_ID], fixed_id)
                    self.assertEqual(saved_vals[schema.TRACES_SCOPE], "beta")

            # Also verify gen_only recovery still cleans up .dl08-traces-gen when no later writer B ran.
            solo_dir = root / "deploy-solo-after-gen"
            solo_dir.mkdir(mode=0o700)
            seed_solo = root / "seed-solo.json"
            bak_solo = root / "bak-solo.bak"
            rec_solo = root / "rec-solo.json"
            env_solo = _write_identical_seed(solo_dir, seed_solo)
            proc_solo_kill = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(driver_phase_kill),
                    "commit-traces-identity",
                    str(seed_solo),
                    "--backup-out",
                    str(bak_solo),
                    "--recovery-out",
                    str(rec_solo),
                ],
                env={**env_solo, "DL08_TEST_KILL_POINT": "after-gen-write"},
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_solo_kill.returncode, -signal.SIGTERM, proc_solo_kill.stdout + proc_solo_kill.stderr)
            self.assertTrue((solo_dir / ".dl08-traces-gen").is_file())
            proc_solo_res = subprocess.run(
                ["bash", "-c", restore_cmd, "bash", str(DEPLOY), str(rec_solo)],
                env=env_solo,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc_solo_res.returncode, 0, proc_solo_res.stdout + proc_solo_res.stderr)
            self.assertFalse((solo_dir / "deploy-state.json").exists())
            self.assertFalse((solo_dir / ".dl08-traces-gen").exists())

            # Removing the last Traces key leaves .dl08-traces-gen active so subsequent
            # trace-free saves advance it and dl08-state-restore cannot resurrect "old".
            no_traces_dir = root / "trace-free-after-unset"
            no_traces_dir.mkdir(mode=0o700)
            p_nt = no_traces_dir / "deploy-state.json"
            bak_nt = root / "bak-nt.bak"
            meta_nt = root / "meta-nt.json"
            schema.save_state(schema.load_state(environ={}, cli_values={"traces.scope": "old"}), p_nt, environ={})
            st_nt = schema.load_state(saved_path=p_nt, environ={})
            schema.reset_value(st_nt, "traces.scope")
            schema.dl08_persist_traces_identity(
                st_nt,
                saved_path=p_nt,
                environ={},
                cli_ops=[("unset", "traces.scope")],
                backup_out=bak_nt,
                meta_out=meta_nt,
            )
            m_nt = json.loads(meta_nt.read_text(encoding="utf-8"))
            for opts in ({"deployment.mode": "megaui"}, {}):
                schema.save_state(schema.load_state(environ={}, cli_values=opts), p_nt, environ={})
            self.assertEqual(schema.read_saved_values(p_nt, environ={}), {})
            self.assertEqual((no_traces_dir / ".dl08-traces-gen").read_text(encoding="utf-8").strip(), "4")
            self.assertEqual(
                compose_gen._cli([
                    "dl08-state-restore",
                    str(p_nt),
                    "1",
                    m_nt["post_sha256"],
                    "1",
                    str(bak_nt),
                    str(m_nt["post_gen"]),
                    m_nt["pre_sha256"],
                    "1",
                    str(m_nt["pre_gen"]),
                    "commit",
                ]),
                0,
            )
            self.assertNotIn("traces.scope", schema.read_saved_values(p_nt, environ={}))
            self.assertEqual((no_traces_dir / ".dl08-traces-gen").read_text(encoding="utf-8").strip(), "4")

            # Deployments without an existing .dl08-traces-gen and without Traces keys still create no sidecar.
            never_traces_dir = root / "never-traces"
            never_traces_dir.mkdir(mode=0o700)
            p_never = never_traces_dir / "deploy-state.json"
            schema.save_state(schema.load_state(environ={}, cli_values={"deployment.mode": "megaui"}), p_never, environ={})
            self.assertFalse((never_traces_dir / ".dl08-traces-gen").exists())

    def test_dl08_state_restore_rejects_corrupt_mismatched_or_symlink_backup(self):
        from contextlib import redirect_stderr
        import hashlib
        import io

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            deploy_dir.mkdir(parents=True, mode=0o700)
            state_path = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
            state_a = schema.load_state(
                cli_values={"traces.enabled": True, "traces.scope": "alpha"},
                environ=env,
            )
            schema.save_state(state_a, state_path, environ=env)
            bytes_a = state_path.read_bytes()

            seed_file = root / "dlwb-state.json"
            bak_file = root / "dl08-pre-state.bak"
            meta_file = root / "dl08-state-meta.json"
            rec_file = root / "dl08-state-recovery.json"

            st_b = compose_gen.state_from_env(
                env,
                cli_ops=[("set", "traces.enabled=true"), ("set", "traces.scope=beta")],
            )
            seed_doc = {
                "values": st_b["values"],
                "value_states": st_b["value_states"],
                "provenance": st_b["provenance"],
                "traces_ops": st_b.get("_dl08_trace_ops") or {},
                "prior_saved_observed": bool(st_b.get("_dl08_prior_saved")),
            }
            seed_file.write_text(json.dumps(seed_doc, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")

            with mock.patch.dict(os.environ, env, clear=True):
                commit_rc = compose_gen._cli(
                    [
                        "commit-traces-identity",
                        str(seed_file),
                        "--backup-out",
                        str(bak_file),
                        "--meta-out",
                        str(meta_file),
                        "--recovery-out",
                        str(rec_file),
                    ]
                )
            self.assertEqual(commit_rc, 0)

            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            rec_bytes = rec_file.read_bytes()
            gen_path = deploy_dir / ".dl08-traces-gen"
            bytes_b = state_path.read_bytes()
            gen_bytes = gen_path.read_bytes()
            self.assertEqual(hashlib.sha256(bytes_a).hexdigest(), meta["pre_sha256"])
            self.assertEqual(hashlib.sha256(bytes_b).hexdigest(), meta["post_sha256"])
            self.assertEqual(schema.read_saved_values(state_path, environ=env)["traces.scope"], "beta")

            def _restore_args(bak_arg, pre_sha_arg):
                return [
                    "dl08-state-restore",
                    meta["path"],
                    "1" if meta["post_exists"] else "0",
                    meta["post_sha256"],
                    "1" if meta["pre_exists"] else "0",
                    str(bak_arg),
                    str(meta["post_gen"]),
                    pre_sha_arg,
                    "1" if meta["pre_gen_exists"] else "0",
                    str(meta["pre_gen"]),
                ]

            def _run_restore_cli(restore_args):
                err_buf = io.StringIO()
                with mock.patch.dict(os.environ, env, clear=True), redirect_stderr(err_buf):
                    rc = compose_gen._cli(restore_args)
                return rc, err_buf.getvalue()

            def _run_restore_subproc(restore_args):
                return subprocess.run(
                    [
                        "bash",
                        "-c",
                        'source "$1"; shift; dl06_run_compose_gen "$@"',
                        "bash",
                        str(DEPLOY),
                        *restore_args,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )

            # (a) 0-byte truncated backup: must fail non-zero and leave B, .dl08-traces-gen, and recovery intact.
            bak_file.write_bytes(b"")
            rc_empty, err_empty = _run_restore_cli(_restore_args(bak_file, meta["pre_sha256"]))
            self.assertNotEqual(rc_empty, 0)
            self.assertEqual(json.loads(err_empty)["error"]["code"], "INVALID_SAVED_STATE")
            self.assertEqual(state_path.read_bytes(), bytes_b)
            self.assertEqual(gen_path.read_bytes(), gen_bytes)
            self.assertEqual(rec_file.read_bytes(), rec_bytes)
            self.assertEqual(bak_file.read_bytes(), b"")

            proc_empty = _run_restore_subproc(_restore_args(bak_file, meta["pre_sha256"]))
            self.assertNotEqual(proc_empty.returncode, 0)
            self.assertEqual(json.loads(proc_empty.stderr)["error"]["code"], "INVALID_SAVED_STATE")
            self.assertEqual(state_path.read_bytes(), bytes_b)
            self.assertEqual(gen_path.read_bytes(), gen_bytes)
            self.assertEqual(rec_file.read_bytes(), rec_bytes)

            # (b) Mismatched-content backup: must fail non-zero and leave B, .dl08-traces-gen, and recovery intact.
            mismatched_bytes = (
                json.dumps({"schema_version": 1, "values": {"traces.enabled": False}}) + "\n"
            ).encode("utf-8")
            bak_file.write_bytes(mismatched_bytes)
            rc_mismatch, err_mismatch = _run_restore_cli(_restore_args(bak_file, meta["pre_sha256"]))
            self.assertNotEqual(rc_mismatch, 0)
            self.assertEqual(json.loads(err_mismatch)["error"]["code"], "INVALID_SAVED_STATE")
            self.assertEqual(state_path.read_bytes(), bytes_b)
            self.assertEqual(gen_path.read_bytes(), gen_bytes)
            self.assertEqual(rec_file.read_bytes(), rec_bytes)
            self.assertEqual(bak_file.read_bytes(), mismatched_bytes)

            # (c) Symlink backup (even pointing at exact valid A bytes): must fail non-zero and leave B intact.
            valid_copy = root / "valid-copy.bak"
            valid_copy.write_bytes(bytes_a)
            symlink_bak = root / "symlink.bak"
            symlink_bak.symlink_to(valid_copy)
            rc_symlink, err_symlink = _run_restore_cli(_restore_args(symlink_bak, meta["pre_sha256"]))
            self.assertNotEqual(rc_symlink, 0)
            self.assertEqual(json.loads(err_symlink)["error"]["code"], "UNSAFE_PATH")
            self.assertEqual(state_path.read_bytes(), bytes_b)
            self.assertEqual(gen_path.read_bytes(), gen_bytes)
            self.assertEqual(rec_file.read_bytes(), rec_bytes)

            # (d) Missing/empty pre_sha256 in the 10-arg wizard path: must also refuse to replace B.
            bak_file.write_bytes(bytes_a)
            rc_empty_sha, err_empty_sha = _run_restore_cli(_restore_args(bak_file, ""))
            self.assertNotEqual(rc_empty_sha, 0)
            self.assertEqual(json.loads(err_empty_sha)["error"]["code"], "INVALID_SAVED_STATE")
            self.assertEqual(state_path.read_bytes(), bytes_b)
            self.assertEqual(gen_path.read_bytes(), gen_bytes)
            self.assertEqual(rec_file.read_bytes(), rec_bytes)

            # Valid regular backup + matching pre_sha256 restores exact state A.
            rc_ok, err_ok = _run_restore_cli(_restore_args(bak_file, meta["pre_sha256"]))
            self.assertEqual(rc_ok, 0, err_ok)
            self.assertEqual(state_path.read_bytes(), bytes_a)

    def test_dl08_cli_main_pre_parse_config_error_formats_json_without_mutation(self):
        cases = (
            ("dry_run_invalid", ["--dry-run", "--set", "deployment.dry_run=invalid"]),
            ("regenerate_invalid", ["--regenerate-secrets", "--set", "deployment.regenerate_secrets=invalid"]),
        )
        for name, argv in cases:
            with self.subTest(case=name):
                out_empty = _Stream()
                err_empty = _Stream()
                rc_empty = app.cli_main(argv, environ={}, stdout=out_empty, stderr=err_empty)
                self.assertEqual(rc_empty, 2)
                self.assertEqual(out_empty.text, "")
                err_doc = json.loads(err_empty.text)
                self.assertEqual(err_doc["error"]["code"], "INVALID_VALUE")

                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    env, deploy_dir = _isolated_env(root)
                    out = _Stream()
                    err = _Stream()
                    rc = app.cli_main(argv, environ=env, stdout=out, stderr=err)
                    self.assertEqual(rc, 2)
                    self.assertEqual(out.text, "")
                    self.assertEqual(json.loads(err.text)["error"]["code"], "INVALID_VALUE")
                    self.assertFalse(deploy_dir.exists())

                    deploy_dir.mkdir(parents=True, mode=0o700)
                    state_path = deploy_dir / config_loader.DEFAULT_STATE_FILENAME
                    schema.save_state(
                        schema.load_state(cli_values={"traces.enabled": True, "traces.scope": "keep"}, environ=env),
                        state_path,
                        environ=env,
                    )
                    gen_path = deploy_dir / ".dl08-traces-gen"
                    before_state = state_path.read_bytes()
                    before_gen = gen_path.read_bytes() if gen_path.exists() else None
                    out2 = _Stream()
                    err2 = _Stream()
                    rc2 = app.cli_main(argv, environ=env, stdout=out2, stderr=err2)
                    self.assertEqual(rc2, 2)
                    self.assertEqual(out2.text, "")
                    self.assertEqual(json.loads(err2.text)["error"]["code"], "INVALID_VALUE")
                    self.assertEqual(state_path.read_bytes(), before_state)
                    self.assertEqual(gen_path.read_bytes() if gen_path.exists() else None, before_gen)

    def test_dl08_config_loader_first_call_wrapped_without_prior_app_import(self):
        scripts_dir = str(ROOT / "scripts")
        import_cases = (
            (
                "module_import",
                "from deploy_local.py import config_loader as loader",
                "loader.load_state",
                "loader.unset_saved_values",
            ),
            (
                "from_import",
                "from deploy_local.py.config_loader import load_state, unset_saved_values",
                "load_state",
                "unset_saved_values",
            ),
            (
                "schema_then_module_import",
                "from deploy_local.py import options_schema\nfrom deploy_local.py import config_loader as loader",
                "loader.load_state",
                "loader.unset_saved_values",
            ),
            (
                "schema_then_from_import",
                "from deploy_local.py import options_schema\nfrom deploy_local.py.config_loader import load_state, unset_saved_values",
                "load_state",
                "unset_saved_values",
            ),
        )
        for label, import_stmt, load_ref, unset_ref in import_cases:
            with self.subTest(import_pattern=label):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    missing_policy = root / "absent.cedar"
                    sub_env = {
                        k: v
                        for k, v in os.environ.items()
                        if k not in ("PYTHONPATH", "MEGA2_DEPLOY_DIR")
                    }
                    sub_env["HOME"] = tmp
                    sub_env["TMPDIR"] = tmp
                    sub_env["PYTHONDONTWRITEBYTECODE"] = "1"

                    load_snippet = (
                        f"import sys\nsys.path.insert(0, {scripts_dir!r})\n"
                        f"{import_stmt}\n"
                        "assert 'deploy_local.py.app' not in sys.modules, 'app must not be pre-imported'\n"
                        f"assert getattr({load_ref}, '_dl08_wrapped', False), 'load_state not wrapped on import'\n"
                        "ops = [\n"
                        "    ('cli_flag', ('deployment.non_interactive', True)),\n"
                        "    ('set', 'cedar.enforcement=off'),\n"
                        f"    ('set', 'cedar.policy_path={missing_policy}'),\n"
                        "    ('set', 'deployment.non_interactive=false'),\n"
                        "]\n"
                        "try:\n"
                        f"    {load_ref}(environ={{'HOME': {tmp!r}}}, cli_ops=ops)\n"
                        "except Exception as exc:\n"
                        "    assert getattr(exc, 'code', None) == 'CEDAR_POLICY_FILE_MISSING', f'unexpected {exc!r}'\n"
                        "else:\n"
                        "    raise AssertionError('expected CEDAR_POLICY_FILE_MISSING on first call')\n"
                    )
                    proc_load = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", load_snippet],
                        env=sub_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_load.returncode, 0, proc_load.stdout + proc_load.stderr)

                    state_dir = root / "state-home"
                    state_dir.mkdir(mode=0o700)
                    state_path = state_dir / "deploy-state.json"
                    state_path.write_text(
                        json.dumps(
                            {
                                "schema_version": 1,
                                "values": {
                                    "traces.enabled": True,
                                    "traces.server_id": "11111111-1111-4111-8111-111111111111",
                                },
                            }
                        )
                        + "\n",
                        encoding="utf-8",
                    )
                    unset_snippet = (
                        f"import json, sys\nsys.path.insert(0, {scripts_dir!r})\n"
                        "from pathlib import Path\n"
                        f"{import_stmt}\n"
                        "assert 'deploy_local.py.app' not in sys.modules, 'app must not be pre-imported'\n"
                        f"assert getattr({unset_ref}, '_dl08_wrapped', False), 'unset_saved_values not wrapped on import'\n"
                        f"target = Path({str(state_path)!r})\n"
                        f"changed = {unset_ref}(target, ['traces.enabled'], environ={{'HOME': {str(state_dir)!r}}})\n"
                        "assert changed is True, f'expected True, got {changed!r}'\n"
                        "saved = json.loads(target.read_text(encoding='utf-8'))['values']\n"
                        "assert 'traces.enabled' not in saved, f'traces.enabled restored: {saved!r}'\n"
                        "assert saved.get('traces.server_id') == '11111111-1111-4111-8111-111111111111', saved\n"
                    )
                    proc_unset = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", unset_snippet],
                        env=sub_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_unset.returncode, 0, proc_unset.stdout + proc_unset.stderr)

    def test_dl08_exported_schema_and_runtime_server_id_parity(self):
        def _validate_node(value, node, path="$"):
            errors = []
            expected_type = node.get("type")
            allowed = expected_type if isinstance(expected_type, list) else ([expected_type] if expected_type else [])
            if allowed:
                type_ok = False
                for kind in allowed:
                    if kind == "null" and value is None:
                        type_ok = True
                    elif kind == "boolean" and isinstance(value, bool):
                        type_ok = True
                    elif kind == "integer" and isinstance(value, int) and not isinstance(value, bool):
                        type_ok = True
                    elif kind == "string" and isinstance(value, str):
                        type_ok = True
                    elif kind == "array" and isinstance(value, list):
                        type_ok = True
                    elif kind == "object" and isinstance(value, dict):
                        type_ok = True
                if not type_ok:
                    errors.append(f"{path}: expected {expected_type!r}, got {type(value).__name__}")
                    return errors
            if "enum" in node and value not in node["enum"]:
                errors.append(f"{path}: {value!r} not in enum {node['enum']!r}")
            if isinstance(value, int) and not isinstance(value, bool):
                if "minimum" in node and value < node["minimum"]:
                    errors.append(f"{path}: {value} < {node['minimum']}")
                if "maximum" in node and value > node["maximum"]:
                    errors.append(f"{path}: {value} > {node['maximum']}")
            if isinstance(value, dict):
                for req_key in node.get("required", ()):
                    if req_key not in value:
                        errors.append(f"{path}: missing required key {req_key}")
                props = node.get("properties", {})
                addl = node.get("additionalProperties", True)
                for k, v in value.items():
                    if k in props:
                        errors.extend(_validate_node(v, props[k], f"{path}.{k}"))
                    elif addl is False:
                        errors.append(f"{path}: unexpected property {k}")
            return errors

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _deploy_dir = _isolated_env(root)
            proc_defaults = subprocess.run(
                ["bash", str(DEPLOY), "config", "defaults"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(proc_defaults.returncode, 0, proc_defaults.stderr)
            exported = json.loads(proc_defaults.stdout)
            traces_schema = exported["properties"]["traces"]
            self.assertNotIn("server_id", traces_schema.get("required", ()))
            server_id_schema = traces_schema["properties"]["server_id"]
            self.assertEqual(server_id_schema["type"], "string")
            self.assertNotIn("default", server_id_schema)

            for idx, (label, payload, expected_ok, expected_code) in enumerate(
                (
                    ("omitted_empty", {}, True, None),
                    ("omitted_disabled", {"traces": {"enabled": False}}, True, None),
                    ("omitted_enabled", {"traces": {"enabled": True}}, True, None),
                    (
                        "valid_uuid",
                        {"traces": {"server_id": "11111111-1111-4111-8111-111111111111"}},
                        True,
                        None,
                    ),
                    ("explicit_null_only", {"traces": {"server_id": None}}, False, "TRACES_SERVER_ID_REQUIRED"),
                    (
                        "explicit_null_disabled",
                        {"traces": {"enabled": False, "server_id": None}},
                        False,
                        "TRACES_SERVER_ID_REQUIRED",
                    ),
                    (
                        "explicit_null_enabled",
                        {"traces": {"enabled": True, "server_id": None}},
                        False,
                        "TRACES_SERVER_ID_REQUIRED",
                    ),
                )
            ):
                with self.subTest(case=label):
                    schema_errors = _validate_node(payload, exported)
                    cfg_path = root / f"cfg-{idx}.json"
                    cfg_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
                    proc_cfg = subprocess.run(
                        ["bash", str(DEPLOY), "--config", str(cfg_path), "--print-config"],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                    if expected_ok:
                        self.assertEqual(schema_errors, [])
                        self.assertEqual(proc_cfg.returncode, 0, proc_cfg.stderr)
                    else:
                        self.assertTrue(schema_errors, f"expected schema error for {payload!r}")
                        self.assertEqual(proc_cfg.returncode, 2, proc_cfg.stdout + proc_cfg.stderr)
                        self.assertEqual(json.loads(proc_cfg.stderr)["error"]["code"], expected_code)

    def test_dl08_cli_ops_iterator_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, _deploy_dir = _isolated_env(root)
            error_cases = (
                (
                    "invalid_server_id",
                    [("set", "traces.server_id=bad")],
                    "INVALID_TRACES_SERVER_ID",
                ),
                (
                    "empty_server_id",
                    [("set", "traces.server_id=")],
                    "TRACES_SERVER_ID_REQUIRED",
                ),
                (
                    "missing_cedar_policy_non_interactive",
                    [
                        ("set", "cedar.policy_path=/dev/null/missing.cedar"),
                        ("cli_flag", ("deployment.non_interactive", True)),
                    ],
                    "CEDAR_POLICY_FILE_MISSING",
                ),
            )
            for label, ops, expected_code in error_cases:
                with self.subTest(case=label):
                    with self.assertRaises(schema.ConfigError) as list_ctx:
                        config_loader.load_state(environ=env, cli_ops=list(ops))
                    with self.assertRaises(schema.ConfigError) as iter_ctx:
                        config_loader.load_state(environ=env, cli_ops=iter(ops))
                    self.assertEqual(list_ctx.exception.code, expected_code)
                    self.assertEqual(iter_ctx.exception.code, expected_code)

            valid_ops = [
                ("set", "traces.enabled=true"),
                ("cli_flag", ("deployment.non_interactive", True)),
            ]
            state_list = config_loader.load_state(environ=env, cli_ops=list(valid_ops))
            state_iter = config_loader.load_state(environ=env, cli_ops=iter(valid_ops))

            self.assertEqual(
                {k: v for k, v in state_iter["values"].items() if k != "traces.server_id"},
                {k: v for k, v in state_list["values"].items() if k != "traces.server_id"},
            )
            self.assertTrue(state_iter["values"]["traces.enabled"])
            self.assertTrue(state_iter["values"]["deployment.non_interactive"])
            self.assertEqual(state_iter["provenance"], state_list["provenance"])
            self.assertEqual(state_iter["value_states"], state_list["value_states"])
            self.assertEqual(state_iter["provenance"]["traces.server_id"], "generated")
            self.assertEqual(state_iter["value_states"]["traces.server_id"], "explicit")
            for state_item in (state_list, state_iter):
                raw_id = state_item["values"]["traces.server_id"]
                parsed_id = UUID(raw_id)
                self.assertEqual(parsed_id.version, 4)
                self.assertTrue(parsed_id.int)
                self.assertEqual(raw_id, str(parsed_id))

            # Pending external traces context preparation must also preserve one-shot cli_ops iterators.
            ext_ops = [
                ("set", "database.mode=external"),
                ("set", "traces.enabled=false"),
                ("unset", "traces.scope"),
            ]
            ext_ctx_list = {}
            tok_list = schema._DL08_PENDING_EXTERNAL_TRACES_CTX.set(ext_ctx_list)
            try:
                ext_state_list = config_loader.load_state(
                    environ=env,
                    cli_ops=list(ext_ops),
                    require_external_secrets=False,
                )
            finally:
                schema._DL08_PENDING_EXTERNAL_TRACES_CTX.reset(tok_list)

            ext_ctx_iter = {}
            tok_iter = schema._DL08_PENDING_EXTERNAL_TRACES_CTX.set(ext_ctx_iter)
            try:
                ext_state_iter = config_loader.load_state(
                    environ=env,
                    cli_ops=iter(ext_ops),
                    require_external_secrets=False,
                )
            finally:
                schema._DL08_PENDING_EXTERNAL_TRACES_CTX.reset(tok_iter)

            self.assertEqual(ext_state_iter["values"], ext_state_list["values"])
            self.assertEqual(ext_state_iter["provenance"], ext_state_list["provenance"])
            self.assertEqual(ext_ctx_iter, ext_ctx_list)
            self.assertEqual(len(ext_ctx_iter), 1)
            entry = next(iter(ext_ctx_iter.values()))
            self.assertEqual(entry["set_values"], {"traces.enabled": False})
            self.assertEqual(entry["unset_keys"], ("traces.scope",))

    def test_dl08_unset_saved_values_iterator_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env, deploy_dir = _isolated_env(root)
            deploy_dir.mkdir(parents=True, mode=0o700)

            seed_values = {
                "schema_version": 1,
                "values": {
                    "traces.enabled": True,
                    "traces.server_id": "11111111-1111-4111-8111-111111111111",
                    "traces.scope": "east",
                },
            }

            list_path = deploy_dir / "state-list.json"
            iter_path = deploy_dir / "state-iter.json"
            list_path.write_text(json.dumps(seed_values) + "\n", encoding="utf-8")
            iter_path.write_text(json.dumps(seed_values) + "\n", encoding="utf-8")

            changed_list = config_loader.unset_saved_values(list_path, ["traces.enabled"], environ=env)
            changed_iter = config_loader.unset_saved_values(iter_path, iter(["traces.enabled"]), environ=env)
            self.assertTrue(changed_list)
            self.assertTrue(changed_iter)

            saved_list = schema.read_saved_values(list_path, environ=env)
            saved_iter = schema.read_saved_values(iter_path, environ=env)
            self.assertNotIn("traces.enabled", saved_list)
            self.assertNotIn("traces.enabled", saved_iter)
            self.assertEqual(saved_iter, saved_list)
            self.assertEqual(saved_iter["traces.server_id"], "11111111-1111-4111-8111-111111111111")

            # Deferred unset context must preserve iterator keys and match list behavior on flush.
            defer_list_path = deploy_dir / "defer-list.json"
            defer_iter_path = deploy_dir / "defer-iter.json"
            defer_list_path.write_text(json.dumps(seed_values) + "\n", encoding="utf-8")
            defer_iter_path.write_text(json.dumps(seed_values) + "\n", encoding="utf-8")

            deferred_list = []
            tok_list = schema._DL08_DEFER_UNSET_CTX.set(deferred_list)
            try:
                res_list = config_loader.unset_saved_values(defer_list_path, ["traces.enabled"], environ=env)
            finally:
                schema._DL08_DEFER_UNSET_CTX.reset(tok_list)

            deferred_iter = []
            tok_iter = schema._DL08_DEFER_UNSET_CTX.set(deferred_iter)
            try:
                res_iter = config_loader.unset_saved_values(defer_iter_path, iter(["traces.enabled"]), environ=env)
            finally:
                schema._DL08_DEFER_UNSET_CTX.reset(tok_iter)

            self.assertTrue(res_list)
            self.assertTrue(res_iter)
            self.assertEqual(len(deferred_list), 1)
            self.assertEqual(len(deferred_iter), 1)
            self.assertEqual(deferred_iter[0][1], ("traces.enabled",))
            self.assertEqual(deferred_iter[0][1:], deferred_list[0][1:])

            orig_unset = getattr(config_loader.unset_saved_values, "_dl08_orig", config_loader.unset_saved_values)
            for target_path, u_keys, u_env, u_stat in deferred_list + deferred_iter:
                flushed = schema._dl08_run_unset_with_ctx(
                    orig_unset,
                    target_path,
                    iter(u_keys),
                    environ=u_env,
                    stat_fn=u_stat,
                )
                self.assertTrue(flushed)

            self.assertNotIn("traces.enabled", schema.read_saved_values(defer_list_path, environ=env))
            self.assertNotIn("traces.enabled", schema.read_saved_values(defer_iter_path, environ=env))
            self.assertEqual(
                schema.read_saved_values(defer_iter_path, environ=env),
                schema.read_saved_values(defer_list_path, environ=env),
            )


class _Stream:
    def __init__(self):
        self.text = ""

    def write(self, data):
        self.text += data

    def flush(self):
        return None


if __name__ == "__main__":
    unittest.main()
