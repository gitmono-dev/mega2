"""DL-44: typed OCI, artifact and Git write-policy switches."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import compose_gen
from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema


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


def _load_override_mega2_env(text):
    """Parse services.mega2.environment from rendered dlwb-override.yml text."""
    lines = text.splitlines()
    in_services = False
    in_mega2 = False
    in_env = False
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
            continue
        if in_services and indent == 2 and stripped.endswith(":"):
            in_mega2 = stripped == "mega2:"
            in_env = False
            continue
        if in_mega2 and indent == 4:
            in_env = stripped == "environment:"
            continue
        if in_mega2 and indent == 4 and stripped != "environment:":
            in_env = False
            continue
        if in_env and indent >= 6 and ":" in stripped:
            key, val = stripped.split(":", 1)
            val = val.strip()
            if val.startswith('"') and val.endswith('"'):
                try:
                    val = json.loads(val)
                except ValueError:
                    val = val[1:-1]
            elif val.startswith("'") and val.endswith("'"):
                val = val[1:-1]
            elif val in ("null", "~", ""):
                val = None
            env[key.strip()] = val
    return env


def _merge_compose_mega2_env(*layers):
    """Merge Compose mega2 environment layers, treating None/null as unset."""
    merged = {}
    for layer in layers:
        for key, val in layer.items():
            if val is None:
                merged.pop(key, None)
            else:
                merged[key] = val
    return merged


class OciGitFlagTests(unittest.TestCase):
    def test_dl44_switches_are_registered_with_strong_types(self):
        for key, kind, default in (
            ("oci.enabled", "boolean", True),
            ("oci.accept_user_tokens", "boolean", False),
            ("artifacts.enabled", "boolean", True),
            ("git.push_auth", "enum", None),
            ("git.anonymous_access", "boolean", True),
        ):
            with self.subTest(key=key):
                self.assertIn(key, schema.OPTIONS)
                self.assertEqual(schema.OPTIONS[key]["type"], kind)
                self.assertEqual(schema.OPTIONS[key]["default"], default)
        self.assertEqual(schema.OPTIONS["git.push_auth"]["choices"], ["token", "none"])
        self.assertEqual(schema.coerce_value("oci.accept_user_tokens", "yes"), True)
        self.assertEqual(schema.coerce_value("git.push_auth", "none"), "none")
        for key, bad in (
            ("oci.enabled", "maybe"),
            ("oci.accept_user_tokens", 2),
            ("artifacts.enabled", "sometimes"),
            ("git.push_auth", "ssh"),
            ("git.anonymous_access", "nope"),
        ):
            with self.subTest(key=key, bad=bad):
                with self.assertRaises(schema.ConfigError) as caught:
                    schema.coerce_value(key, bad)
                self.assertEqual(caught.exception.code, "INVALID_VALUE")

        # Codex R61 P2: exported oci.accept_user_tokens description must match docs/deployment*.md.
        expected_desc = (
            "Enable storage-only OCI user-token management routes (/api/v1/user/token) "
            "when oci.enabled=true and oauth.website_api_base_url is non-empty; "
            "does not change /v2 access_token acceptance."
        )
        schema_doc = schema.json_schema()
        self.assertEqual(schema_doc["options"]["oci.accept_user_tokens"]["description"], expected_desc)
        self.assertEqual(
            schema_doc["properties"]["oci"]["properties"]["accept_user_tokens"]["description"],
            expected_desc,
        )
        with tempfile.TemporaryDirectory() as tmp:
            cli_env = dict(os.environ, TMPDIR=tmp, HOME=tmp, MEGA2_DEPLOY_LANG="en", NO_COLOR="1")
            defaults_proc = subprocess.run(
                ["bash", str(DEPLOY), "config", "defaults"],
                env=cli_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(defaults_proc.returncode, 0, defaults_proc.stdout + defaults_proc.stderr)
            defaults_doc = json.loads(defaults_proc.stdout)
            self.assertEqual(defaults_doc["options"]["oci.accept_user_tokens"]["description"], expected_desc)
            self.assertEqual(
                defaults_doc["properties"]["oci"]["properties"]["accept_user_tokens"]["description"],
                expected_desc,
            )

    def test_dl44_oci_size_units_and_bounds_convert_to_bytes(self):
        self.assertEqual(schema.coerce_value("oci.max_upload_chunk_bytes", "1G"), 1073741824)
        self.assertEqual(schema.coerce_value("oci.max_upload_chunk_bytes", "512M"), 512 * 1024 * 1024)
        self.assertEqual(schema.coerce_value("oci.max_upload_chunk_bytes", "64G"), 64 * 1024 ** 3)
        for out_of_bounds in ("65G", "1T", "512K", "0G"):
            with self.subTest(out_of_bounds=out_of_bounds):
                with self.assertRaises(schema.ConfigError) as caught:
                    schema.coerce_value("oci.max_upload_chunk_bytes", out_of_bounds)
                self.assertEqual(caught.exception.code, "INVALID_VALUE")
        state = schema.load_state(environ={"MEGA2_OCI_MAX_LAYER_SIZE": "1G"})
        self.assertEqual(state["values"]["oci.max_upload_chunk_bytes"], 1073741824)
        self.assertEqual(state["provenance"]["oci.max_upload_chunk_bytes"], "env")
        legacy = schema.load_state(cli_values={"oci.max_layer_size": "2G"})
        self.assertEqual(legacy["values"]["oci.max_upload_chunk_bytes"], 2 * 1024 ** 3)

    def test_dl44_validated_oci_and_git_values_by_morphology_and_merged_compose(self):
        # Default megaui (review morphology): derives git.push_auth=None and never injects MEGA_GIT__PUSH_AUTH.
        megaui_state = schema.load_state(
            cli_values={"oci.max_upload_chunk_bytes": "1G", "oci.accept_user_tokens": True}
        )
        self.assertIsNone(megaui_state["values"]["git.push_auth"])
        megaui_env = compose_gen.build_model(megaui_state)["services"]["mega2"]["environment"]
        self.assertEqual(megaui_env["MEGA_OCI__ENABLED"], "true")
        self.assertEqual(megaui_env["MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES"], "1073741824")
        self.assertEqual(megaui_env["MEGA_OCI__ACCEPT_USER_TOKENS"], "true")
        self.assertEqual(megaui_env["MEGA_GIT__ANONYMOUS_ACCESS"], "true")
        self.assertEqual(megaui_env["MEGA_ARTIFACTS__ENABLED"], "true")
        self.assertNotIn("MEGA_GIT__PUSH_AUTH", megaui_env)
        merged_megaui = _load_compose_mega2_env(ROOT / "linux-megaui-compose.yml")
        merged_megaui.update(megaui_env)
        self.assertEqual(merged_megaui["MEGA_MONOREPO__PUSH_POLICY"], "review")
        self.assertNotIn("MEGA_GIT__PUSH_AUTH", merged_megaui)

        # storage-only local default derives git.push_auth="none" and preserves root compose "none".
        sto_default = schema.load_state(cli_values={"deployment.mode": "storage-only"})
        self.assertEqual(sto_default["values"]["git.push_auth"], "none")
        sto_default_env = compose_gen.dl44_feature_env(sto_default)
        self.assertNotIn("MEGA_GIT__PUSH_AUTH", sto_default_env)
        merged_sto_default = _load_compose_mega2_env(ROOT / "linux-storage-only-compose.yml")
        merged_sto_default.update(sto_default_env)
        self.assertEqual(merged_sto_default["MEGA_MONOREPO__PUSH_POLICY"], "trunk")
        self.assertEqual(merged_sto_default["MEGA_GIT__PUSH_AUTH"], "none")

        # megaui with explicit trunk + explicit git.push_auth=none (and ssh.enabled=False)
        # injects MEGA_GIT__PUSH_AUTH="none" and MEGA_GIT__SSH_RECEIVE_PACK="false" into mega2 only.
        megaui_trunk_none = schema.load_state(
            cli_values={
                "deployment.mode": "megaui",
                "monorepo.push_policy": "trunk",
                "git.push_auth": "none",
                "ssh.enabled": False,
            }
        )
        model = compose_gen.build_model(megaui_trunk_none)
        self.assertEqual(model["services"]["mega2"]["environment"]["MEGA_GIT__PUSH_AUTH"], "none")
        self.assertEqual(model["services"]["mega2"]["environment"]["MEGA_GIT__SSH_RECEIVE_PACK"], "false")
        for service, body in model["services"].items():
            if service != "mega2":
                self.assertNotIn("MEGA_GIT__PUSH_AUTH", body.get("environment", {}))

        # Verify merged builder layer (which sets MEGA_GIT__SSH_RECEIVE_PACK="true" for megaui)
        # + DLWB layer (ssh.enabled=False, git.push_auth="none") resolves ssh_receive_pack="false".
        merged_builder_plus_dlwb = _merge_compose_mega2_env(
            _load_compose_mega2_env(ROOT / "linux-megaui-compose.yml"),
            {"MEGA_GIT__SSH_RECEIVE_PACK": "true"},
            _load_override_mega2_env(compose_gen.render_state(megaui_trunk_none)),
        )
        self.assertEqual(merged_builder_plus_dlwb["MEGA_MONOREPO__PUSH_POLICY"], "trunk")
        self.assertEqual(merged_builder_plus_dlwb["MEGA_GIT__PUSH_AUTH"], "none")
        self.assertEqual(merged_builder_plus_dlwb["MEGA_GIT__SSH_RECEIVE_PACK"], "false")

        # anon=False in megaui review mode must explicitly emit MEGA_GIT__ANONYMOUS_ACCESS="false".
        megaui_private = schema.load_state(
            cli_values={"deployment.mode": "megaui", "git.anonymous_access": False}
        )
        priv_env = compose_gen.dl44_feature_env(megaui_private)
        self.assertEqual(priv_env["MEGA_GIT__ANONYMOUS_ACCESS"], "false")
        self.assertNotIn("MEGA_GIT__PUSH_AUTH", priv_env)

        # storage-only + review is refused at the schema layer (aligned with DL-08).
        for root_name in ("linux-storage-only-compose.yml", "macos-orbstack-storage-only-compose.yml"):
            for anon in (True, False):
                with self.subTest(root_name=root_name, anon=anon):
                    with self.assertRaises(schema.ConfigError) as sto_rev_err:
                        schema.load_state(
                            cli_values={
                                "deployment.mode": "storage-only",
                                "monorepo.push_policy": "review",
                                "git.anonymous_access": anon,
                            }
                        )
                    self.assertEqual(sto_rev_err.exception.code, "CEDAR_POLICY_CONFLICT")

    def test_dl44_external_gateway_never_clobbered_in_compose_merge_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode, root_name, expected_push in (
                ("storage-only", "linux-storage-only-compose.yml", "token"),
                ("megaui", "linux-megaui-compose.yml", None),
            ):
                with self.subTest(mode=mode):
                    base_env = _load_compose_mega2_env(ROOT / root_name)
                    effective_doc = {
                        "services": {
                            "mega2": {
                                "ports": [{"published": 9000, "target": 8000}],
                                "environment": {
                                    **base_env,
                                    "MEGA_OAUTH__WEBSITE_API_BASE_URL": "http://megaui-next:7001",
                                },
                            },
                            "rustfs": {"ports": [{"published": 29000, "target": 9000}]},
                        }
                    }
                    if mode == "megaui":
                        effective_doc["services"]["megaui-next"] = {"ports": [{"published": 7001, "target": 7001}]}
                        effective_doc["services"]["megaui-collab"] = {"ports": [{"published": 7002, "target": 7002}]}
                    eff_path = root / f"{mode}-effective.json"
                    gw_path = root / f"{mode}-gateway.json"
                    gw_dir = root / f"{mode}-gw"
                    gw_dir.mkdir(mode=0o700)
                    eff_path.write_text(json.dumps(effective_doc), encoding="utf-8")
                    app.gateway_overlay(
                        str(eff_path),
                        str(gw_path),
                        str(gw_dir),
                        "192.0.2.10",
                        "mega2.example.test",
                        "8443",
                        "9443",
                        "10443",
                        "",
                    )
                    gw_doc = json.loads(gw_path.read_text(encoding="utf-8"))
                    gw_env = gw_doc["services"]["mega2"]["environment"]
                    self.assertEqual(gw_env["MEGA_GIT__ANONYMOUS_ACCESS"], "false")
                    if expected_push is not None:
                        self.assertEqual(gw_env["MEGA_GIT__PUSH_AUTH"], expected_push)
                        profiles = list(gw_dir.glob("gateway-*/config.gateway.toml"))
                        self.assertEqual(len(profiles), 1)
                        self.assertIn("[[git.push_tokens]]", profiles[0].read_text(encoding="utf-8"))
                    else:
                        self.assertNotIn("MEGA_GIT__PUSH_AUTH", gw_env)

                    state = schema.load_state(
                        cli_values={
                            "deployment.mode": mode,
                            "access.scope": "external",
                            "access.bind_ip": "192.0.2.10",
                            "access.domain": "mega2.example.test",
                        }
                    )
                    self.assertIs(state["values"]["git.anonymous_access"], False)
                    self.assertEqual(state["values"]["git.push_auth"], expected_push)
                    override_yaml = compose_gen.render_state(state)
                    dlwb_env = _load_override_mega2_env(override_yaml)
                    self.assertNotIn("MEGA_GIT__ANONYMOUS_ACCESS", dlwb_env)
                    self.assertNotIn("MEGA_GIT__PUSH_AUTH", dlwb_env)

                    # docker_compose() order: root compose -> gateway.json -> dlwb-override.yml
                    merged = _merge_compose_mega2_env(base_env, gw_env, dlwb_env)
                    self.assertEqual(merged["MEGA_GIT__ANONYMOUS_ACCESS"], "false")
                    if expected_push is not None:
                        self.assertEqual(merged["MEGA_GIT__PUSH_AUTH"], expected_push)
                    else:
                        self.assertNotIn("MEGA_GIT__PUSH_AUTH", merged)

            # storage-only + review under external gateway is refused with CEDAR_POLICY_CONFLICT (aligned with DL-08).
            for plat in ("linux", "macos"):
                with self.subTest(storage_review_external=plat):
                    with self.assertRaises(schema.ConfigError) as sto_ext_rev:
                        schema.load_state(
                            cli_values={
                                "deployment.mode": "storage-only",
                                "deployment.platform": plat,
                                "access.scope": "external",
                                "access.bind_ip": "192.0.2.10",
                                "access.domain": "mega2.example.test",
                                "monorepo.push_policy": "review",
                            }
                        )
                    self.assertEqual(sto_ext_rev.exception.code, "CEDAR_POLICY_CONFLICT")

            # Explicit incompatible requests under external scope must be refused before publication.
            for cli_vals, bad_key in (
                ({"deployment.mode": "storage-only", "access.scope": "external", "git.anonymous_access": True}, "git.anonymous_access"),
                ({"deployment.mode": "megaui", "access.scope": "external", "git.anonymous_access": True}, "git.anonymous_access"),
                ({"deployment.mode": "storage-only", "access.scope": "external", "git.push_auth": "none"}, "git.push_auth"),
                ({"deployment.mode": "megaui", "access.scope": "external", "git.push_auth": "none"}, "git.push_auth"),
            ):
                with self.subTest(cli_vals=cli_vals):
                    with self.assertRaises(schema.ConfigError) as caught:
                        schema.load_state(cli_values=cli_vals)
                    self.assertEqual(caught.exception.code, "GIT_PUSH_AUTH_CONFLICT")
                    self.assertEqual(caught.exception.key, bad_key)

    def test_dl44_disabled_oci_emits_explicit_false_and_overrides_root_compose(self):
        state = schema.load_state(cli_values={"deployment.mode": "storage-only", "oci.enabled": False})
        env = compose_gen.dl44_feature_env(state)
        self.assertEqual(env["MEGA_OCI__ENABLED"], "false")
        self.assertNotIn("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", env)
        self.assertNotIn("MEGA_OCI__ACCEPT_USER_TOKENS", env)
        self.assertNotIn("MEGA_GIT__PUSH_AUTH", env)
        for root_name in ("linux-storage-only-compose.yml", "linux-megaui-compose.yml"):
            merged = _load_compose_mega2_env(ROOT / root_name)
            merged.update(env)
            self.assertEqual(merged["MEGA_OCI__ENABLED"], "false")

    def test_dl44_state_from_env_preserves_wizard_oci_and_artifacts_choices(self):
        for enabled in ("false", "true"):
            with self.subTest(enabled=enabled):
                state = compose_gen.state_from_env(
                    {
                        "DL_MODE": "storage",
                        "DL_PLATFORM": "linux",
                        "DL_OCI_ENABLED": enabled,
                        "DL_ARTIFACTS_ENABLED": "false",
                        "DL_OCI_MAX_UPLOAD": "536870912",
                    }
                )
                self.assertEqual(state["values"]["deployment.mode"], "storage-only")
                self.assertIs(state["values"]["oci.enabled"], enabled == "true")
                self.assertIs(state["values"]["artifacts.enabled"], False)
                self.assertIs(state["values"]["features.artifacts_enabled"], False)
                env = compose_gen.dl44_feature_env(state)
                self.assertEqual(env["MEGA_ARTIFACTS__ENABLED"], "false")
                self.assertEqual(env["MEGA_OCI__ENABLED"], enabled)
                self.assertNotIn("MEGA_GIT__PUSH_AUTH", env)
                if enabled == "true":
                    self.assertEqual(env["MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES"], "536870912")
                else:
                    self.assertNotIn("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", env)

        # Codex P2: state_from_env forwards all non-empty DL_OCI_ENABLED/DL_ARTIFACTS_ENABLED spellings to schema coercion.
        with tempfile.TemporaryDirectory() as sfe_tmp:
            coerced = compose_gen.state_from_env(
                {
                    "HOME": sfe_tmp,
                    "DL_MODE": "storage",
                    "DL_OCI_ENABLED": "off",
                    "DL_ARTIFACTS_ENABLED": "0",
                }
            )
            coerced_env = compose_gen.dl44_feature_env(coerced)
            self.assertEqual(coerced_env["MEGA_OCI__ENABLED"], "false")
            self.assertEqual(coerced_env["MEGA_ARTIFACTS__ENABLED"], "false")
            for bad_var in ("DL_OCI_ENABLED", "DL_ARTIFACTS_ENABLED"):
                with self.subTest(invalid_bool_env=bad_var):
                    with self.assertRaises(schema.ConfigError) as bad_ctx:
                        compose_gen.state_from_env({"HOME": sfe_tmp, "DL_MODE": "storage", bad_var: "maybe"})
                    self.assertEqual(bad_ctx.exception.code, "INVALID_VALUE")

        # Wizard dlwb_prepare_override must forward explicit edits without letting untouched defaults clobber CLI --set.
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(
                os.environ,
                TMPDIR=tmp,
                HOME=tmp,
                DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
            )
            for stale in ("DL_MODE", "DL_PLATFORM", "DL_OCI_ENABLED", "DL_ARTIFACTS_ENABLED", "DL_OCI_MAX_UPLOAD"):
                env.pop(stale, None)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/state/secrets/sto"; DEPLOY_DIR="$2/state"; '
                    'OCI_ENABLED=false; ARTIFACTS_ENABLED=false; OCI_MAX_UPLOAD=536870912; '
                    'dlwb_prepare_override',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            override_text = (Path(tmp) / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__ENABLED: "false"', override_text)
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "false"', override_text)
            self.assertNotIn("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", override_text)
            self.assertNotIn("MEGA_GIT__PUSH_AUTH", override_text)

            # Untouched defaults (OCI_ENABLED=true, ARTIFACTS_ENABLED=true, OCI_MAX_UPLOAD=1073741824)
            # must NOT overwrite CLI --set values.
            untouched = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/u"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/state/secrets/sto"; DEPLOY_DIR="$2/state"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'dlwb_prepare_override --no-probe --set oci.max_upload_chunk_bytes=512M --set artifacts.enabled=false',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(untouched.returncode, 0, untouched.stderr)
            untouched_text = (Path(tmp) / "u" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "536870912"', untouched_text)
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "false"', untouched_text)

            # Explicit wizard edit back to 1073741824 via ask_oci_max_upload DOES win over CLI --set.
            edited = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/e"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/state/secrets/sto"; DEPLOY_DIR="$2/state"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=536870912; '
                    'prompt_default() { PROMPT_REPLY="1G"; }; '
                    'ask_oci_max_upload; '
                    'dlwb_prepare_override --no-probe --set oci.max_upload_chunk_bytes=512M',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(edited.returncode, 0, edited.stderr)
            edited_text = (Path(tmp) / "e" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "1073741824"', edited_text)

            # apply_stack resets builder env before dlwb_prepare_override --from-apply-stack:
            # untouched defaults must NOT clobber CLI --set even after reset_builder_env.
            reset_untouched = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/ru"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/state/secrets/sto"; DEPLOY_DIR="$2/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe --set oci.max_upload_chunk_bytes=512M --set artifacts.enabled=false',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(reset_untouched.returncode, 0, reset_untouched.stderr)
            ru_text = (Path(tmp) / "ru" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "536870912"', ru_text)
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "false"', ru_text)

            # Pre-existing caller DL_OCI_* must survive reset_builder_env in apply_stack mode.
            caller_env = dict(env, DL_OCI_MAX_UPLOAD="2G")
            reset_caller = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/rc"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/state/secrets/sto"; DEPLOY_DIR="$2/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe --set oci.max_upload_chunk_bytes=512M',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=caller_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(reset_caller.returncode, 0, reset_caller.stderr)
            rc_text = (Path(tmp) / "rc" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "2147483648"', rc_text)

            # Explicit wizard edits back to defaults (OCI_ENABLED=true, ARTIFACTS_ENABLED=true, OCI_MAX_UPLOAD=1G)
            # MUST survive reset_builder_env and win over CLI --set.
            reset_edited_defaults = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/red"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/state/secrets/sto"; DEPLOY_DIR="$2/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=false; ARTIFACTS_ENABLED=false; OCI_MAX_UPLOAD=536870912; '
                    'setup_menu() { MENU_CHOICE=1; }; '
                    'prompt_default() { PROMPT_REPLY="1G"; }; '
                    'choose_oci; choose_feature ARTIFACTS_ENABLED "Artifacts"; ask_oci_max_upload; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe '
                    '--set oci.enabled=false --set artifacts.enabled=false --set oci.max_upload_chunk_bytes=512M',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(reset_edited_defaults.returncode, 0, reset_edited_defaults.stderr)
            red_text = (Path(tmp) / "red" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__ENABLED: "true"', red_text)
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "true"', red_text)
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "1073741824"', red_text)

            # Codex P1: combined inherited DL_OCI_* env + explicit wizard edits -> explicit wizard edits win.
            inherited_overridden_enable = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/ioe"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/ioe/secrets/sto"; DEPLOY_DIR="$2/ioe/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=false; ARTIFACTS_ENABLED=false; OCI_MAX_UPLOAD=536870912; '
                    'setup_menu() { MENU_CHOICE=1; }; '
                    'prompt_default() { PROMPT_REPLY="1G"; }; '
                    'choose_oci; choose_feature ARTIFACTS_ENABLED "Artifacts"; ask_oci_max_upload; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=dict(env, DL_OCI_ENABLED="false", DL_ARTIFACTS_ENABLED="false", DL_OCI_MAX_UPLOAD="2G"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(inherited_overridden_enable.returncode, 0, inherited_overridden_enable.stderr)
            ioe_text = (Path(tmp) / "ioe" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__ENABLED: "true"', ioe_text)
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "true"', ioe_text)
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "1073741824"', ioe_text)

            inherited_overridden_disable = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/iod"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/iod/secrets/sto"; DEPLOY_DIR="$2/iod/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'setup_menu() { MENU_CHOICE=2; }; '
                    'choose_oci; choose_feature ARTIFACTS_ENABLED "Artifacts"; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=dict(env, DL_OCI_ENABLED="true", DL_ARTIFACTS_ENABLED="true"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(inherited_overridden_disable.returncode, 0, inherited_overridden_disable.stderr)
            iod_text = (Path(tmp) / "iod" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__ENABLED: "false"', iod_text)
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "false"', iod_text)
            self.assertNotIn("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", iod_text)

            # Claude P2-1: --set oci.enabled=false with untouched OCI_ENABLED=true (direct and after reset_builder_env).
            for label, cmd in (
                (
                    "direct",
                    'source "$1"; TMP_DIR="$2/oud"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/oud/secrets/sto"; DEPLOY_DIR="$2/oud/state"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'dlwb_prepare_override --no-probe --set oci.enabled=false',
                ),
                (
                    "reset",
                    'source "$1"; TMP_DIR="$2/our"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/our/secrets/sto"; DEPLOY_DIR="$2/our/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe --set oci.enabled=false',
                ),
            ):
                with self.subTest(untouched_oci=label):
                    proc_uo = subprocess.run(
                        ["bash", "-c", cmd, "bash", str(DEPLOY), tmp],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_uo.returncode, 0, proc_uo.stderr)
                    sub_dir = "oud" if label == "direct" else "our"
                    uo_text = (Path(tmp) / sub_dir / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn('MEGA_OCI__ENABLED: "false"', uo_text)

            # Claude P2-1: caller DL_OCI_ENABLED=false through reset_builder_env.
            caller_oci_disabled = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/rco"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/rco/secrets/sto"; DEPLOY_DIR="$2/rco/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=dict(env, DL_OCI_ENABLED="false"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(caller_oci_disabled.returncode, 0, caller_oci_disabled.stderr)
            rco_text = (Path(tmp) / "rco" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__ENABLED: "false"', rco_text)

            # Claude P2-2: caller DL_ARTIFACTS_ENABLED=false through reset_builder_env, plus MENU_CHOICE=3 overriding DL_OCI_ENABLED=false.
            caller_artifacts_disabled = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/rca"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/rca/secrets/sto"; DEPLOY_DIR="$2/rca/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=dict(env, DL_ARTIFACTS_ENABLED="false"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(caller_artifacts_disabled.returncode, 0, caller_artifacts_disabled.stderr)
            rca_text = (Path(tmp) / "rca" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "false"', rca_text)

            choice3_override = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2/mc3"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/mc3/secrets/sto"; DEPLOY_DIR="$2/mc3/state"; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'OCI_ENABLED=false; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=536870912; '
                    'setup_menu() { MENU_CHOICE=3; }; '
                    'prompt_default() { PROMPT_REPLY="1G"; }; '
                    'choose_oci; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=dict(env, DL_OCI_ENABLED="false", DL_OCI_MAX_UPLOAD="2G"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(choice3_override.returncode, 0, choice3_override.stderr)
            mc3_text = (Path(tmp) / "mc3" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__ENABLED: "true"', mc3_text)
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "1073741824"', mc3_text)

            # Claude P2-1: non-default DL44_WIZARD_SEEDED_{OCI_MAX_UPLOAD,OCI_ENABLED,ARTIFACTS_ENABLED}
            # must NOT override CLI --set on re-run.
            for seeded_label, setup_vars, cli_flag, expected_line in (
                (
                    "seeded_nondefault_max_upload",
                    "OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=536870912; DL44_WIZARD_SEEDED_OCI_MAX_UPLOAD=536870912;",
                    "--set oci.max_upload_chunk_bytes=2G",
                    'MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "2147483648"',
                ),
                (
                    "seeded_nondefault_oci_enabled",
                    "OCI_ENABLED=false; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; DL44_WIZARD_SEEDED_OCI_ENABLED=false;",
                    "--set oci.enabled=true",
                    'MEGA_OCI__ENABLED: "true"',
                ),
                (
                    "seeded_nondefault_artifacts_enabled",
                    "OCI_ENABLED=true; ARTIFACTS_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DL44_WIZARD_SEEDED_ARTIFACTS_ENABLED=false;",
                    "--set artifacts.enabled=true",
                    'MEGA_ARTIFACTS__ENABLED: "true"',
                ),
            ):
                with self.subTest(seeded_case=seeded_label):
                    proc_sd = subprocess.run(
                        [
                            "bash",
                            "-c",
                            f'source "$1"; TMP_DIR="$2/{seeded_label}"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                            f'AUTHORITY_ROOT="$2/{seeded_label}/secrets/sto"; DEPLOY_DIR="$2/{seeded_label}/state"; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                            f'{setup_vars} '
                            'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                            f'dlwb_prepare_override --from-apply-stack --no-probe {cli_flag}',
                            "bash",
                            str(DEPLOY),
                            tmp,
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_sd.returncode, 0, proc_sd.stdout + proc_sd.stderr)
                    sd_text = (Path(tmp) / seeded_label / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn(expected_line, sd_text)

            # Claude P2-1: MEGA2_OCI_MAX_LAYER_SIZE=512M preset + --set oci.max_upload_chunk_bytes=2G -> 2147483648.
            env_preset_vs_cli = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2/epc"; mkdir -p "$TMP_DIR"; make_py_runtime; '
                    'DEPLOY_DIR="$2/epc/state"; STATE_DIR="$2/epc/state"; PROJECT=sto; AUTHORITY_ROOT="$2/epc/secrets/sto"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; OCI_ENABLED=true; ARTIFACTS_ENABLED=true; '
                    'RECREATE=0; VOLUME_ACTION=create; IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                    'tui_task_start() { :; }; tui_task_end() { :; }; '
                    'resolve_compose_file() { :; }; platform_of_file() { PLATFORM=linux; }; '
                    'dl08_cedar_install_guard() { :; }; '
                    'load_rendered_config() { printf \x27{"services":{"mega2":{"environment":{}}}}\\n\x27 > "$TMP_DIR/config.json"; DL26_CACHED_BASE_COMPOSE_ID=$(dl26_base_compose_identity "$COMPOSE_FILE"); }; '
                    'dl06_resolve_scope() { :; }; dl06_adopt_legacy_default_project() { :; }; '
                    'inspect_existing_project() { :; }; '
                    'eval "$(declare -f run_py | sed \'1s/run_py/orig_run_py/\')"; '
                    'run_py() { if [[ "${1:-}" == "choices" ]]; then return 0; fi; orig_run_py "$@"; }; '
                    'apply_volume_env_overrides() { :; }; apply_test_account_and_ssh_env_overrides() { :; }; '
                    'dl26_seed_effective_images() { :; }; '
                    'prepare_deployment "$3"; '
                    'test "$OCI_MAX_UPLOAD" = "536870912"; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe --set oci.max_upload_chunk_bytes=2G',
                    "bash",
                    str(DEPLOY),
                    tmp,
                    str(ROOT / "linux-storage-only-compose.yml"),
                ],
                env=dict(env, MEGA2_OCI_MAX_LAYER_SIZE="512M"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(env_preset_vs_cli.returncode, 0, env_preset_vs_cli.stdout + env_preset_vs_cli.stderr)
            epc_text = (Path(tmp) / "epc" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "2147483648"', epc_text)

            # Codex R56 P1 & R57 P2 & Claude P2-1: dl26_seed_effective_images and pre-selection dl26_resolve_wizard_images
            # must preserve configured scope regardless of inherited DL_ACCESS before selection; once selected, ACCESS wins.
            for cfg_name, cfg_obj in (
                ("ext_token", {"access": {"scope": "external"}, "git": {"push_auth": "token", "anonymous_access": False}}),
                ("ext_anon_false", {"access": {"scope": "external"}, "git": {"anonymous_access": False}}),
            ):
                with self.subTest(seed_external=cfg_name):
                    cfg_path = Path(tmp) / f"{cfg_name}.json"
                    cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")
                    for inherited in (None, "local"):
                        seed_env = dict(env, MEGA2_CONFIG=str(cfg_path))
                        if inherited is not None:
                            seed_env["DL_ACCESS"] = inherited
                        else:
                            seed_env.pop("DL_ACCESS", None)
                        seed_ext = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'source "$1"; reset_runtime_state; dl_ensure_modules; '
                                'TMP_DIR="$2"; DEPLOY_DIR="$2/st"; MODE=storage; PLATFORM=linux; PROJECT=sto; ACCESS=local; DL44_ACCESS_SELECTED=0; '
                                'dl26_seed_effective_images "" && dl26_resolve_wizard_images',
                                "bash",
                                str(DEPLOY),
                                tmp,
                            ],
                            env=seed_env,
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(seed_ext.returncode, 0, seed_ext.stdout + seed_ext.stderr)

                    for inherited in (None, "external"):
                        sel_env = dict(env, MEGA2_CONFIG=str(cfg_path))
                        if inherited is not None:
                            sel_env["DL_ACCESS"] = inherited
                        else:
                            sel_env.pop("DL_ACCESS", None)
                        explicit_local = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'source "$1"; reset_runtime_state; dl_ensure_modules; '
                                'TMP_DIR="$2"; DEPLOY_DIR="$2/st"; MODE=storage; PLATFORM=linux; PROJECT=sto; ACCESS=local; DL44_ACCESS_SELECTED=0; '
                                'dl26_seed_effective_images "" && '
                                'setup_menu() { MENU_CHOICE=1; }; ask_access; '
                                'dl26_resolve_wizard_images',
                                "bash",
                                str(DEPLOY),
                                tmp,
                            ],
                            env=sel_env,
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(explicit_local.returncode, 2, explicit_local.stdout + explicit_local.stderr)
                        self.assertIn("GIT_PUSH_AUTH_CONFLICT", explicit_local.stderr)

            local_cfg_path = Path(tmp) / "local_none.json"
            local_cfg_path.write_text(json.dumps({"access": {"scope": "local"}, "git": {"push_auth": "none"}}), encoding="utf-8")
            for prior_access in ("local", "external"):
                for inherited_dl in ("local", "external"):
                    with self.subTest(prior_access=prior_access, inherited_dl=inherited_dl):
                        seed_local_cfg = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'source "$1"; reset_runtime_state; dl_ensure_modules; '
                                'TMP_DIR="$2"; DEPLOY_DIR="$2/st"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                                f'ACCESS={prior_access}; DL44_ACCESS_SELECTED=0; '
                                'dl26_seed_effective_images "" && dl26_resolve_wizard_images',
                                "bash",
                                str(DEPLOY),
                                tmp,
                            ],
                            env=dict(env, MEGA2_CONFIG=str(local_cfg_path), DL_ACCESS=inherited_dl),
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(seed_local_cfg.returncode, 0, seed_local_cfg.stdout + seed_local_cfg.stderr)

            # Without configured access.scope, prior gateway ACCESS=external still serves as fallback
            # BEFORE cross-field Git/OCI policy validation (Codex R59 P2-1).
            for unscoped_label, unscoped_obj in (
                ("unscoped_token", {"git": {"push_auth": "token"}}),
                ("unscoped_anon_false", {"git": {"anonymous_access": False}}),
            ):
                with self.subTest(unscoped_external=unscoped_label):
                    unscoped_cfg = Path(tmp) / f"{unscoped_label}.json"
                    unscoped_cfg.write_text(json.dumps(unscoped_obj), encoding="utf-8")
                    unscoped_env = dict(env, MEGA2_CONFIG=str(unscoped_cfg))
                    unscoped_env.pop("DL_ACCESS", None)
                    ok_seed_and_res = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2"; DEPLOY_DIR="$2/st"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                            'ACCESS=external; DL44_ACCESS_SELECTED=0; '
                            'dl26_seed_effective_images "" && dl26_resolve_wizard_images',
                            "bash",
                            str(DEPLOY),
                            tmp,
                        ],
                        env=unscoped_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(ok_seed_and_res.returncode, 0, ok_seed_and_res.stdout + ok_seed_and_res.stderr)

            unscoped_none_cfg = Path(tmp) / "unscoped_none.json"
            unscoped_none_cfg.write_text(json.dumps({"git": {"push_auth": "none"}}), encoding="utf-8")
            for fn_name in ('dl26_seed_effective_images ""', 'dl26_resolve_wizard_images'):
                with self.subTest(unscoped_none_fn=fn_name):
                    unscoped_none_env = dict(env, MEGA2_CONFIG=str(unscoped_none_cfg))
                    unscoped_none_env.pop("DL_ACCESS", None)
                    fallback_ext_conflict = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2"; DEPLOY_DIR="$2/st"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                            'ACCESS=external; DL44_ACCESS_SELECTED=0; '
                            f'{fn_name}',
                            "bash",
                            str(DEPLOY),
                            tmp,
                        ],
                        env=unscoped_none_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(fallback_ext_conflict.returncode, 2, fallback_ext_conflict.stdout + fallback_ext_conflict.stderr)
                    self.assertIn("GIT_PUSH_AUTH_CONFLICT", fallback_ext_conflict.stderr)

            explicit_ext_under_local_env = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/st"; MODE=storage; PLATFORM=linux; PROJECT=sto; ACCESS=local; DL44_ACCESS_SELECTED=0; '
                    'dl26_seed_effective_images "" && '
                    'ACCESS=external; DL44_ACCESS_SELECTED=1; '
                    'dl26_resolve_wizard_images',
                    "bash",
                    str(DEPLOY),
                    tmp,
                ],
                env=dict(env, MEGA2_CONFIG=str(local_cfg_path), DL_ACCESS="local"),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(explicit_ext_under_local_env.returncode, 2, explicit_ext_under_local_env.stdout + explicit_ext_under_local_env.stderr)
            self.assertIn("GIT_PUSH_AUTH_CONFLICT", explicit_ext_under_local_env.stderr)

            # Claude P2-5: choose_oci must seed OCI_MAX_UPLOAD from resolved config/state so option 1 shows & keeps 512 MiB.
            cfg_512 = Path(tmp) / "oci-512m.json"
            cfg_512.write_text(json.dumps({"oci": {"max_upload_chunk_bytes": "512M"}}), encoding="utf-8")
            choose_menu_out = Path(tmp) / "choose-oci-menu.txt"
            seeded_choose = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2/c512"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/c512/secrets/sto"; DEPLOY_DIR="$2/c512/state"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                    'dl26_seed_effective_images ""; '
                    'MENU_OUT_FILE="$3"; '
                    'setup_menu() { printf "%s\\n" "$3" > "$MENU_OUT_FILE"; MENU_CHOICE=1; }; '
                    'choose_oci; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    tmp,
                    str(choose_menu_out),
                ],
                env=dict(env, MEGA2_CONFIG=str(cfg_512)),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(seeded_choose.returncode, 0, seeded_choose.stdout + seeded_choose.stderr)
            self.assertIn("512 MiB", choose_menu_out.read_text(encoding="utf-8"))
            c512_override = (Path(tmp) / "c512" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "536870912"', c512_override)

            # Claude P2-2 & R63 P2-1: dl26_seed_effective_images seeds OCI_ENABLED=false & ARTIFACTS_ENABLED=false
            # from MEGA2_CONFIG and from CLI --set oci.enabled=false on fresh install.
            cfg_off = Path(tmp) / "flags-off.json"
            cfg_off.write_text(json.dumps({"oci": {"enabled": False}, "artifacts": {"enabled": False}}), encoding="utf-8")
            for off_label, extra_seed_env in (
                ("from_config", {"MEGA2_CONFIG": str(cfg_off)}),
                ("from_cli_set", {"DL_SET_OPS_JSON": json.dumps([["set", "oci.enabled=false"], ["set", "artifacts.enabled=false"]])}),
            ):
                with self.subTest(seed_off=off_label):
                    seeded_off = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2/offseed"; mkdir -p "$TMP_DIR"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                            'AUTHORITY_ROOT="$2/offseed/secrets/sto"; DEPLOY_DIR="$2/offseed/state"; '
                            'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; SSH_ENABLED=false; '
                            'dl26_seed_effective_images ""; '
                            'test "$OCI_ENABLED" = "false" && test "$ARTIFACTS_ENABLED" = "false"; '
                            'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe',
                            "bash",
                            str(DEPLOY),
                            tmp,
                        ],
                        env=dict(env, **extra_seed_env),
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(seeded_off.returncode, 0, seeded_off.stdout + seeded_off.stderr)
                    offseed_override = (Path(tmp) / "offseed" / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn('MEGA_OCI__ENABLED: "false"', offseed_override)
                    self.assertIn('MEGA_ARTIFACTS__ENABLED: "false"', offseed_override)

            # Claude R63 P2-1: external step-2 selection must set DL44_ACCESS_SELECTED=1 so
            # dl26_resolve_wizard_images switches to external even when saved/CLI scope is local.
            ext_step2_dir = Path(tmp) / "ext-step2"
            ext_step2_dir.mkdir(mode=0o700)
            ext_step2_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/st"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'ACCESS=local; DL44_ACCESS_SELECTED=0; SSH_ENABLED=false; '
                    'setup_menu() { '
                    '  if [[ "${1:-}" == *"Which devices"* || "${1:-}" == *"哪些设备"* ]]; then MENU_CHOICE=2; '
                    '  else MENU_CHOICE=1; fi; '
                    '}; '
                    'eval "$(declare -f run_py | sed \'1s/run_py/orig_run_py/\')"; '
                    'run_py() { '
                    '  case "${1:-}" in '
                    '    interface-ips) printf "192.0.2.10\\n" ;; '
                    '    validate-address) return 0 ;; '
                    '    *) orig_run_py "$@" ;; '
                    '  esac; '
                    '}; '
                    'command() { if [[ "${1:-}" == "-v" && "${2:-}" == "openssl" ]]; then return 0; fi; builtin command "$@"; }; '
                    'prompt_default() { PROMPT_REPLY="-"; }; '
                    'ask_yes() { return 1; }; '
                    'ui_note() { :; }; ui_warn() { :; }; '
                    'ask_access; '
                    'test "$ACCESS" = "external" && test "$DL44_ACCESS_SELECTED" = "1"; '
                    'dl26_resolve_wizard_images; '
                    'test -n "$DL26_RESOLVED_GATEWAY_IMAGE"',
                    "bash",
                    str(DEPLOY),
                    str(ext_step2_dir),
                ],
                env=dict(env, DL_SET_OPS_JSON=json.dumps([["set", "access.scope=local"]])),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ext_step2_proc.returncode, 0, ext_step2_proc.stdout + ext_step2_proc.stderr)

    def test_dl44_illegal_oci_unit_fails_closed_before_any_disk_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stdout = _Stream()
            stderr = _Stream()
            rc = app.cli_main(
                ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=1Q", "--print-config"],
                environ={"HOME": str(root), "MEGA2_DEPLOY_DIR": str(root / "deploy")},
                stdout=stdout,
                stderr=stderr,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(stderr.text)["error"]["code"], "INVALID_VALUE")
            self.assertEqual(stdout.text, "")
            self.assertFalse((root / "deploy").exists())
            self.assertEqual(sorted(p.name for p in root.iterdir()), [])
            with self.assertRaises(schema.ConfigError):
                config_loader.prevalidate_cli_ops(
                    [("set", "oci.max_upload_chunk_bytes=1Q")], environ={}, non_interactive=True
                )

            # Non---print-config mutating CLI invocations against an existing deploy-state.json
            # must preserve state byte-for-byte.
            deploy_dir = root / "mut-deploy"
            deploy_dir.mkdir()
            state_path = deploy_dir / "deploy-state.json"
            saved_state = schema.load_state(cli_values={"oci.max_upload_chunk_bytes": "512M"})
            schema.save_state(saved_state, state_path)
            lock_path = deploy_dir / "deploy-state.json.lock"
            if lock_path.exists():
                lock_path.unlink()
            before_bytes = state_path.read_bytes()
            bad_cfg = root / "bad-oci.json"
            bad_cfg.write_text(json.dumps({"oci": {"max_upload_chunk_bytes": "1Q"}}), encoding="utf-8")
            base_env = {"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)}
            for case_name, argv, extra_env in (
                ("set_canonical", ["--set", "oci.max_upload_chunk_bytes=1Q"], {}),
                ("set_legacy_alias", ["--set", "oci.max_layer_size=1Q"], {}),
                ("config_file", ["--config", str(bad_cfg)], {}),
                ("env_alias", ["--set", "artifacts.enabled=false"], {"MEGA2_OCI_MAX_LAYER_SIZE": "1Q"}),
            ):
                with self.subTest(mutating_case=case_name):
                    m_out = _Stream()
                    m_err = _Stream()
                    m_rc = app.cli_main(
                        argv,
                        environ={**base_env, **extra_env},
                        stdout=m_out,
                        stderr=m_err,
                    )
                    self.assertEqual(m_rc, 2)
                    self.assertEqual(json.loads(m_err.text)["error"]["code"], "INVALID_VALUE")
                    self.assertEqual(m_out.text, "")
                    self.assertEqual(state_path.read_bytes(), before_bytes)
                    self.assertEqual(sorted(p.name for p in deploy_dir.iterdir()), ["deploy-state.json"])

    def test_dl44_incompatible_push_auth_combination_raises_structured_alert(self):
        with self.assertRaises(schema.ConfigError) as caught:
            schema.load_state(
                cli_values={"deployment.mode": "storage-only", "git.push_auth": "none", "git.anonymous_access": False}
            )
        self.assertEqual(caught.exception.code, "GIT_PUSH_AUTH_CONFLICT")
        self.assertEqual(caught.exception.key, "git.push_auth")
        caught_msg = caught.exception.as_dict()["error"]["message"]
        self.assertIn("git.push_auth", caught_msg)
        self.assertIn("access.scope=external", caught_msg)
        self.assertIn("private Compose", caught_msg)

        # Effective push_auth=none in local storage-only + anonymous_access=false must also conflict.
        with self.assertRaises(schema.ConfigError) as eff_anon_conflict:
            schema.load_state(cli_values={"deployment.mode": "storage-only", "git.anonymous_access": False})
        self.assertEqual(eff_anon_conflict.exception.code, "GIT_PUSH_AUTH_CONFLICT")
        self.assertEqual(eff_anon_conflict.exception.key, "git.push_auth")
        eff_anon_msg = eff_anon_conflict.exception.as_dict()["error"]["message"]
        self.assertIn("access.scope=external", eff_anon_msg)
        self.assertIn("private Compose", eff_anon_msg)

        # Local trunk mode + explicit git.push_auth=token without provisioned [[git.push_tokens]] must conflict.
        for trunk_cli in (
            {"deployment.mode": "storage-only", "git.push_auth": "token"},
            {"deployment.mode": "megaui", "monorepo.push_policy": "trunk", "git.push_auth": "token"},
        ):
            with self.subTest(trunk_cli=trunk_cli):
                with self.assertRaises(schema.ConfigError) as local_token_conflict:
                    schema.load_state(cli_values=trunk_cli)
                self.assertEqual(local_token_conflict.exception.code, "GIT_PUSH_AUTH_CONFLICT")
                self.assertEqual(local_token_conflict.exception.key, "git.push_auth")
                tok_msg = local_token_conflict.exception.as_dict()["error"]["message"]
                self.assertIn("access.scope=external with deployment.mode=storage-only", tok_msg)
                self.assertIn("private Compose", tok_msg)
                self.assertIn("leave git.push_auth unset", tok_msg)

        # Review morphology (explicit or default megaui) + explicit git.push_auth must conflict.
        for review_cli in (
            {"git.push_auth": "token"},
            {"git.push_auth": "none"},
            {"git.push_auth": "token", "monorepo.push_policy": "review"},
            {"deployment.mode": "megaui", "git.push_auth": "none", "monorepo.push_policy": "review"},
        ):
            with self.subTest(review_cli=review_cli):
                with self.assertRaises(schema.ConfigError) as review_conflict:
                    schema.load_state(cli_values=review_cli)
                self.assertEqual(review_conflict.exception.code, "GIT_PUSH_AUTH_CONFLICT")
                self.assertEqual(review_conflict.exception.key, "git.push_auth")

        # megaui + trunk without explicit git.push_auth must conflict (no silent "none" fallback).
        for megaui_trunk_missing in (
            {"monorepo.push_policy": "trunk"},
            {"deployment.mode": "megaui", "monorepo.push_policy": "trunk"},
            {"deployment.mode": "megaui", "monorepo.push_policy": "trunk", "access.scope": "external"},
        ):
            with self.subTest(megaui_trunk_missing=megaui_trunk_missing):
                with self.assertRaises(schema.ConfigError) as missing_auth:
                    schema.load_state(cli_values=megaui_trunk_missing)
                self.assertEqual(missing_auth.exception.code, "GIT_PUSH_AUTH_CONFLICT")
                self.assertEqual(missing_auth.exception.key, "git.push_auth")

        # megaui + trunk + explicit git.push_auth with ssh.enabled=True or ssh.receive_pack=True must conflict.
        for ssh_conflict_cli in (
            {"deployment.mode": "megaui", "monorepo.push_policy": "trunk", "git.push_auth": "none", "ssh.enabled": True},
            {"deployment.mode": "megaui", "monorepo.push_policy": "trunk", "git.push_auth": "none", "ssh.receive_pack": True},
        ):
            with self.subTest(ssh_conflict_cli=ssh_conflict_cli):
                with self.assertRaises(schema.ConfigError) as ssh_conflict:
                    schema.load_state(cli_values=ssh_conflict_cli)
                self.assertEqual(ssh_conflict.exception.code, "GIT_PUSH_AUTH_CONFLICT")
                self.assertEqual(ssh_conflict.exception.key, "git.push_auth")

        self.assertEqual(
            schema.dl44_policy_conflicts({"git.push_auth": "token", "monorepo.push_policy": "review"}),
            ("GIT_PUSH_AUTH_CONFLICT", "git.push_auth"),
        )

        # Unrequested default git.push_auth must NOT break DL-08 Cedar review config.
        with tempfile.TemporaryDirectory() as tmp:
            policy = Path(tmp) / "team.cedar"
            policy.write_text("permit(principal, action, resource);", encoding="utf-8")
            review_cedar = schema.load_state(
                cli_values={
                    "monorepo.push_policy": "review",
                    "cedar.enforcement": "shadow",
                    "cedar.policy_path": str(policy),
                }
            )
            self.assertNotIn("MEGA_GIT__PUSH_AUTH", compose_gen.dl44_feature_env(review_cedar))

        with self.assertRaises(schema.ConfigError) as oci_conflict:
            schema.load_state(cli_values={"oci.enabled": False, "oci.accept_user_tokens": True})
        self.assertEqual(oci_conflict.exception.code, "OCI_FLAG_CONFLICT")

        for combo, expected_push in (
            ({"deployment.mode": "storage-only", "git.push_auth": "none"}, "none"),
            ({"deployment.mode": "storage-only", "git.push_auth": "none", "git.anonymous_access": True}, "none"),
            ({"deployment.mode": "megaui", "monorepo.push_policy": "trunk", "git.push_auth": "none", "ssh.enabled": False}, "none"),
            ({"deployment.mode": "storage-only", "access.scope": "external", "git.push_auth": "token", "git.anonymous_access": False}, "token"),
        ):
            with self.subTest(combo=combo):
                state = schema.load_state(cli_values=combo)
                self.assertEqual(state["values"]["git.push_auth"], expected_push)

    def test_dl44_artifacts_decision_is_always_resolved_and_reconciled(self):
        state = schema.load_state(environ={})
        self.assertIs(state["values"]["artifacts.enabled"], True)
        self.assertIs(state["values"]["features.artifacts_enabled"], True)
        off = schema.load_state(cli_values={"artifacts.enabled": False}, environ={})
        self.assertIs(off["values"]["artifacts.enabled"], False)
        self.assertIs(off["values"]["features.artifacts_enabled"], False)
        self.assertEqual(compose_gen.dl44_feature_env(off)["MEGA_ARTIFACTS__ENABLED"], "false")
        self.assertEqual(schema.persistent_state(off), {"artifacts.enabled": False})
        legacy_off = schema.load_state(cli_values={"features.artifacts_enabled": False}, environ={})
        self.assertIs(legacy_off["values"]["artifacts.enabled"], False)
        self.assertEqual(compose_gen.dl44_feature_env(legacy_off)["MEGA_ARTIFACTS__ENABLED"], "false")
        self.assertEqual(schema.persistent_state(legacy_off), {"artifacts.enabled": False})

        # Save -> reload -> --unset (on either spelling) -> render must reset cleanly to true.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for set_key in ("artifacts.enabled", "features.artifacts_enabled"):
                for unset_key in ("artifacts.enabled", "features.artifacts_enabled"):
                    with self.subTest(set_key=set_key, unset_key=unset_key):
                        sp = root / f"art-{set_key}-{unset_key}.json"
                        st = schema.load_state(cli_values={set_key: False}, environ={})
                        schema.save_state(st, sp, environ={})
                        saved_json = json.loads(sp.read_text(encoding="utf-8"))
                        self.assertEqual(saved_json["values"], {"artifacts.enabled": False})
                        reloaded = config_loader.load_state(saved_path=sp, unset_values=[unset_key], environ={})
                        self.assertIs(reloaded["values"]["artifacts.enabled"], True)
                        self.assertIs(reloaded["values"]["features.artifacts_enabled"], True)
                        self.assertEqual(compose_gen.dl44_feature_env(reloaded)["MEGA_ARTIFACTS__ENABLED"], "true")
                        # Verify persisted unset_saved_values also clears the saved override.
                        sp_cli = root / f"art-cli-{set_key}-{unset_key}.json"
                        schema.save_state(st, sp_cli)
                        config_loader.unset_saved_values(sp_cli, [unset_key], environ={})
                        after_cli_unset = config_loader.load_state(saved_path=sp_cli, environ={})
                        self.assertIs(after_cli_unset["values"]["artifacts.enabled"], True)
                        self.assertEqual(compose_gen.dl44_feature_env(after_cli_unset)["MEGA_ARTIFACTS__ENABLED"], "true")

    def test_dl44_apply_unset_access_scope_clears_auto_false_and_preserves_explicit_false(self):
        # Codex R59 P2-2: resetting external scope recomputes non-explicit git.anonymous_access
        # from local scope (True) for both storage-only and megaui, while preserving explicit False.
        st_sto = schema.load_state(
            cli_values={"deployment.mode": "storage-only", "access.scope": "external"},
            environ={},
        )
        self.assertEqual(st_sto["values"]["git.push_auth"], "token")
        self.assertIs(st_sto["values"]["git.anonymous_access"], False)
        config_loader.apply_unset(st_sto, "access.scope", environ={})
        self.assertEqual(st_sto["values"]["git.push_auth"], "none")
        self.assertIs(st_sto["values"]["git.anonymous_access"], True)

        st_ui = schema.load_state(
            cli_values={"deployment.mode": "megaui", "access.scope": "external"},
            environ={},
        )
        self.assertIs(st_ui["values"]["git.anonymous_access"], False)
        config_loader.apply_unset(st_ui, "access.scope", environ={})
        self.assertIs(st_ui["values"]["git.anonymous_access"], True)

        st_ui_explicit = schema.load_state(
            cli_values={"deployment.mode": "megaui", "access.scope": "external", "git.anonymous_access": False},
            environ={},
        )
        config_loader.apply_unset(st_ui_explicit, "access.scope", environ={})
        self.assertIs(st_ui_explicit["values"]["git.anonymous_access"], False)

        st_sto_explicit = schema.load_state(
            cli_values={"deployment.mode": "storage-only", "access.scope": "external", "git.anonymous_access": False},
            environ={},
        )
        with self.assertRaises(schema.ConfigError) as sto_err:
            config_loader.apply_unset(st_sto_explicit, "access.scope", environ={})
        self.assertEqual(sto_err.exception.code, "GIT_PUSH_AUTH_CONFLICT")

    def test_dl44_private_compose_preserves_anon_false_and_user_tokens_when_unset(self):
        # Claude R59 P2-1: unset schema defaults must not clobber valid private Compose settings
        # in local scope (megaui anonymous_access=false + user_tokens=true; storage-only user_tokens=true).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

            # 1) Valid megaui private Compose preserves MEGA_GIT__ANONYMOUS_ACCESS=false and MEGA_OCI__ACCEPT_USER_TOKENS=true.
            private_megaui = root / "private-megaui.yml"
            raw_megaui = (ROOT / "linux-megaui-compose.yml").read_text(encoding="utf-8")
            patched_megaui = raw_megaui.replace(
                'MEGA_GIT__ANONYMOUS_ACCESS: "true"',
                'MEGA_GIT__ANONYMOUS_ACCESS: "false"\n  MEGA_OCI__ACCEPT_USER_TOKENS: "true"',
            )
            self.assertIn('MEGA_GIT__ANONYMOUS_ACCESS: "false"', patched_megaui)
            self.assertIn('MEGA_OCI__ACCEPT_USER_TOKENS: "true"', patched_megaui)
            private_megaui.write_text(patched_megaui, encoding="utf-8")

            # 2) Valid non-conflicting storage-only private Compose preserves MEGA_OCI__ACCEPT_USER_TOKENS=true
            #    while keeping MEGA_GIT__ANONYMOUS_ACCESS=true and MEGA_GIT__PUSH_AUTH=none.
            private_storage_ok = root / "private-storage-ok.yml"
            raw_storage = (ROOT / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
            patched_storage_ok = raw_storage.replace(
                'MEGA_GIT__ANONYMOUS_ACCESS: "true"',
                'MEGA_GIT__ANONYMOUS_ACCESS: "true"\n  MEGA_OCI__ACCEPT_USER_TOKENS: "true"',
            )
            self.assertIn('MEGA_OCI__ACCEPT_USER_TOKENS: "true"', patched_storage_ok)
            private_storage_ok.write_text(patched_storage_ok, encoding="utf-8")

            for label, mode_var, compose_path in (
                ("megaui", "megaui", private_megaui),
                ("storage_non_conflicting", "storage", private_storage_ok),
            ):
                with self.subTest(mode=label):
                    case_dir = root / f"case-{label}"
                    case_dir.mkdir(mode=0o700)
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                            'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                            f'PLATFORM=linux; HOST_OS=linux; MODE={mode_var}; ACCESS=local; '
                            'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                            'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                            'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe && '
                            'dl08_cedar_install_guard "$COMPOSE_FILE" "" "$DLWB_OVERRIDE_FILE"',
                            "bash",
                            str(DEPLOY),
                            str(case_dir),
                            str(compose_path),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    dlwb_env = _load_override_mega2_env((case_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
                    self.assertNotIn("MEGA_GIT__ANONYMOUS_ACCESS", dlwb_env)
                    self.assertNotIn("MEGA_OCI__ACCEPT_USER_TOKENS", dlwb_env)
                    merged = _merge_compose_mega2_env(_load_compose_mega2_env(compose_path), dlwb_env)
                    self.assertEqual(merged["MEGA_OCI__ACCEPT_USER_TOKENS"], "true")
                    if label == "megaui":
                        self.assertEqual(merged["MEGA_GIT__ANONYMOUS_ACCESS"], "false")
                    else:
                        self.assertEqual(merged["MEGA_GIT__ANONYMOUS_ACCESS"], "true")
                        self.assertEqual(merged["MEGA_GIT__PUSH_AUTH"], "none")

                    # Explicit overrides still take precedence over the private Compose file.
                    exp_dir = root / f"case-exp-{label}"
                    exp_dir.mkdir(mode=0o700)
                    proc_exp = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                            'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                            f'PLATFORM=linux; HOST_OS=linux; MODE={mode_var}; ACCESS=local; '
                            'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                            'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                            'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe --set git.anonymous_access=true --set oci.accept_user_tokens=false && '
                            'dl08_cedar_install_guard "$COMPOSE_FILE" "" "$DLWB_OVERRIDE_FILE"',
                            "bash",
                            str(DEPLOY),
                            str(exp_dir),
                            str(compose_path),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_exp.returncode, 0, proc_exp.stdout + proc_exp.stderr)
                    exp_dlwb = _load_override_mega2_env((exp_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
                    self.assertEqual(exp_dlwb["MEGA_GIT__ANONYMOUS_ACCESS"], "true")
                    self.assertEqual(exp_dlwb["MEGA_OCI__ACCEPT_USER_TOKENS"], "false")
                    exp_merged = _merge_compose_mega2_env(_load_compose_mega2_env(compose_path), exp_dlwb)
                    self.assertEqual(exp_merged["MEGA_GIT__ANONYMOUS_ACCESS"], "true")
                    self.assertEqual(exp_merged["MEGA_OCI__ACCEPT_USER_TOKENS"], "false")

    def test_dl44_private_compose_preserves_oci_artifacts_and_chunk_when_unset(self):
        # Claude R72 P1-1: unset schema defaults must not clobber private Compose settings for
        # MEGA_OCI__ENABLED, MEGA_ARTIFACTS__ENABLED, or MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES under
        # images_only=True, while explicit overrides emit cleanly and full build_model stays intact.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

            private_disabled = root / "private-disabled-oci-artifacts.yml"
            raw_megaui = (ROOT / "linux-megaui-compose.yml").read_text(encoding="utf-8")
            patched_disabled = (
                raw_megaui.replace('MEGA_OCI__ENABLED: ${MEGA_OCI__ENABLED:-true}', 'MEGA_OCI__ENABLED: "false"')
                .replace('MEGA_ARTIFACTS__ENABLED: ${MEGA_ARTIFACTS__ENABLED:-true}', 'MEGA_ARTIFACTS__ENABLED: "false"')
            )
            self.assertIn('MEGA_OCI__ENABLED: "false"', patched_disabled)
            self.assertIn('MEGA_ARTIFACTS__ENABLED: "false"', patched_disabled)
            private_disabled.write_text(patched_disabled, encoding="utf-8")

            private_custom_chunk = root / "private-custom-chunk.yml"
            raw_storage = (ROOT / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
            patched_chunk = raw_storage.replace(
                'MEGA_OCI__ENABLED: "true"',
                'MEGA_OCI__ENABLED: "true"\n  MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "4294967296"',
            )
            self.assertIn('MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES: "4294967296"', patched_chunk)
            private_custom_chunk.write_text(patched_chunk, encoding="utf-8")

            cases = (
                (
                    "disabled_oci_and_artifacts",
                    "megaui",
                    private_disabled,
                    {"MEGA_OCI__ENABLED": "false", "MEGA_ARTIFACTS__ENABLED": "false"},
                    "--set oci.enabled=true --set artifacts.enabled=true --set oci.max_upload_chunk_bytes=2G",
                    {
                        "MEGA_OCI__ENABLED": "true",
                        "MEGA_ARTIFACTS__ENABLED": "true",
                        "MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES": "2147483648",
                    },
                ),
                (
                    "custom_chunk_limit",
                    "storage",
                    private_custom_chunk,
                    {
                        "MEGA_OCI__ENABLED": "true",
                        "MEGA_ARTIFACTS__ENABLED": "${MEGA_ARTIFACTS__ENABLED:-true}",
                        "MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES": "4294967296",
                    },
                    "--set oci.max_upload_chunk_bytes=2G --set artifacts.enabled=false",
                    {
                        "MEGA_ARTIFACTS__ENABLED": "false",
                        "MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES": "2147483648",
                    },
                ),
            )

            for label, mode_var, compose_path, expected_preserved, override_flags, expected_overridden in cases:
                with self.subTest(case=label):
                    case_dir = root / f"unset-{label}"
                    case_dir.mkdir(mode=0o700)
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                            'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                            f'PLATFORM=linux; HOST_OS=linux; MODE={mode_var}; ACCESS=local; '
                            'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                            'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                            'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe && '
                            'dl08_cedar_install_guard "$COMPOSE_FILE" "" "$DLWB_OVERRIDE_FILE"',
                            "bash",
                            str(DEPLOY),
                            str(case_dir),
                            str(compose_path),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    dlwb_env = _load_override_mega2_env((case_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
                    self.assertNotIn("MEGA_OCI__ENABLED", dlwb_env)
                    self.assertNotIn("MEGA_ARTIFACTS__ENABLED", dlwb_env)
                    self.assertNotIn("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", dlwb_env)
                    merged = _merge_compose_mega2_env(_load_compose_mega2_env(compose_path), dlwb_env)
                    for k, v in expected_preserved.items():
                        self.assertEqual(merged[k], v)

                    exp_dir = root / f"override-{label}"
                    exp_dir.mkdir(mode=0o700)
                    proc_exp = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                            'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                            f'PLATFORM=linux; HOST_OS=linux; MODE={mode_var}; ACCESS=local; '
                            'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                            'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                            'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                            f'dlwb_prepare_override --from-apply-stack --no-probe {override_flags} && '
                            'dl08_cedar_install_guard "$COMPOSE_FILE" "" "$DLWB_OVERRIDE_FILE"',
                            "bash",
                            str(DEPLOY),
                            str(exp_dir),
                            str(compose_path),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc_exp.returncode, 0, proc_exp.stdout + proc_exp.stderr)
                    exp_dlwb = _load_override_mega2_env((exp_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
                    exp_merged = _merge_compose_mega2_env(_load_compose_mega2_env(compose_path), exp_dlwb)
                    for k, v in expected_overridden.items():
                        self.assertEqual(exp_dlwb[k], v)
                        self.assertEqual(exp_merged[k], v)

            # Full build_model (images_only=False) still emits resolved schema defaults.
            default_state = schema.load_state(environ={})
            full_env = compose_gen.build_model(default_state)["services"]["mega2"]["environment"]
            self.assertEqual(full_env["MEGA_OCI__ENABLED"], "true")
            self.assertEqual(full_env["MEGA_ARTIFACTS__ENABLED"], "true")
            self.assertEqual(full_env["MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES"], "1073741824")

    def test_dl44_disabled_oci_explicit_vs_omitted_user_tokens_with_private_compose(self):
        # Codex R66 P2-2: explicit oci.enabled=false + oci.accept_user_tokens=false emits both
        # "false"/"false" and overrides private Compose MEGA_OCI__ACCEPT_USER_TOKENS=true;
        # omitted oci.accept_user_tokens leaves it omitted so merged guard refuses OCI_FLAG_CONFLICT
        # before publication.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

            private_storage_ok = root / "private-storage-ok.yml"
            raw_storage = (ROOT / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
            patched_storage_ok = raw_storage.replace(
                'MEGA_GIT__ANONYMOUS_ACCESS: "true"',
                'MEGA_GIT__ANONYMOUS_ACCESS: "true"\n  MEGA_OCI__ACCEPT_USER_TOKENS: "true"',
            )
            self.assertIn('MEGA_OCI__ACCEPT_USER_TOKENS: "true"', patched_storage_ok)
            private_storage_ok.write_text(patched_storage_ok, encoding="utf-8")

            # 1) Explicit oci.enabled=false + oci.accept_user_tokens=false renders "false"/"false" and passes guard.
            ok_dir = root / "oci-explicit-false"
            ok_dir.mkdir(mode=0o700)
            ok_env = dict(
                env,
                DL_SET_OPS_JSON=json.dumps([["set", "oci.enabled=false"], ["set", "oci.accept_user_tokens=false"]]),
            )
            ok_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                    'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; '
                    'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe && '
                    'dl08_cedar_install_guard "$COMPOSE_FILE" "" "$DLWB_OVERRIDE_FILE"',
                    "bash",
                    str(DEPLOY),
                    str(ok_dir),
                    str(private_storage_ok),
                ],
                env=ok_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            ok_dlwb = _load_override_mega2_env((ok_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertEqual(ok_dlwb["MEGA_OCI__ENABLED"], "false")
            self.assertEqual(ok_dlwb["MEGA_OCI__ACCEPT_USER_TOKENS"], "false")
            ok_merged = _merge_compose_mega2_env(_load_compose_mega2_env(private_storage_ok), ok_dlwb)
            self.assertEqual(ok_merged["MEGA_OCI__ENABLED"], "false")
            self.assertEqual(ok_merged["MEGA_OCI__ACCEPT_USER_TOKENS"], "false")

            # 2) Explicit oci.enabled=false with omitted oci.accept_user_tokens leaves it omitted and
            #    is rejected by merged guard with structured OCI_FLAG_CONFLICT before publication.
            bad_dir = root / "oci-omitted-user-tokens"
            bad_dir.mkdir(mode=0o700)
            bad_deploy = bad_dir / "deploy"
            bad_deploy.mkdir(mode=0o700)
            bad_state = bad_deploy / "deploy-state.json"
            prior_bytes = json.dumps({"schema_version": 1, "values": {"deployment.mode": "storage-only"}}).encode("utf-8")
            bad_state.write_bytes(prior_bytes)
            bad_env = dict(env, DL_SET_OPS_JSON=json.dumps([["set", "oci.enabled=false"]]))
            bad_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                    'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; '
                    'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    str(bad_dir),
                    str(private_storage_ok),
                ],
                env=bad_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(bad_proc.returncode, 0)
            bad_json_lines = [line for line in bad_proc.stderr.splitlines() if line.strip().startswith("{")]
            self.assertTrue(bad_json_lines, bad_proc.stderr)
            bad_err = json.loads(bad_json_lines[0])
            self.assertEqual(bad_err["error"]["code"], "OCI_FLAG_CONFLICT")
            self.assertEqual(bad_err["error"]["key"], "oci.accept_user_tokens")
            self.assertEqual(bad_state.read_bytes(), prior_bytes)
            self.assertFalse((bad_deploy / "secrets" / "mega2" / "dlwb-override.yml").exists())
            bad_dlwb = _load_override_mega2_env((bad_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertEqual(bad_dlwb["MEGA_OCI__ENABLED"], "false")
            self.assertNotIn("MEGA_OCI__ACCEPT_USER_TOKENS", bad_dlwb)

            # Final JSON guard also rejects disabled OCI ("false" or empty default-off) + accept_user_tokens=true.
            for oci_val in ("false", "0", "off", ""):
                with self.subTest(oci_val=oci_val):
                    final_json = bad_dir / f"final-{oci_val or 'empty'}.json"
                    final_json.write_text(
                        json.dumps(
                            {
                                "services": {
                                    "mega2": {
                                        "environment": {
                                            "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                            "MEGA_GIT__PUSH_AUTH": "none",
                                            "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                                            "MEGA_OCI__ENABLED": oci_val,
                                            "MEGA_OCI__ACCEPT_USER_TOKENS": "true",
                                            "MEGA_CEDAR__ENFORCEMENT": "off",
                                        }
                                    }
                                }
                            }
                        ),
                        encoding="utf-8",
                    )
                    fin_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                            "bash",
                            str(DEPLOY),
                            str(final_json),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(fin_proc.returncode, 0)
                    fin_json_lines = [line for line in fin_proc.stderr.splitlines() if line.strip().startswith("{")]
                    self.assertTrue(fin_json_lines, fin_proc.stderr)
                    fin_err = json.loads(fin_json_lines[0])
                    self.assertEqual(fin_err["error"]["code"], "OCI_FLAG_CONFLICT")
                    self.assertEqual(fin_err["error"]["key"], "oci.accept_user_tokens")

    def test_dl44_merged_guard_refuses_private_storage_none_plus_anon_false_conflict(self):
        # Codex R60 P1: private storage-only Compose with MEGA_GIT__PUSH_AUTH=none and
        # MEGA_GIT__ANONYMOUS_ACCESS=false (literal or interpolated) must fail closed with
        # structured GIT_PUSH_AUTH_CONFLICT in both overlay guard and final.json guard,
        # without flipping anonymous_access to true or mutating deployment state.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})
            env.pop("ANON_ACCESS", None)
            env.pop("PUSH_AUTH_MODE", None)

            raw_storage = (ROOT / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
            literal_conflict = root / "storage-conflict-literal.yml"
            literal_conflict.write_text(
                raw_storage.replace(
                    'MEGA_GIT__ANONYMOUS_ACCESS: "true"',
                    'MEGA_GIT__ANONYMOUS_ACCESS: "false"\n  MEGA_OCI__ACCEPT_USER_TOKENS: "true"',
                ),
                encoding="utf-8",
            )
            interp_conflict = root / "storage-conflict-interp.yml"
            interp_conflict.write_text(
                raw_storage.replace(
                    'MEGA_GIT__ANONYMOUS_ACCESS: "true"',
                    'MEGA_GIT__ANONYMOUS_ACCESS: "${ANON_ACCESS:-false}"',
                ).replace(
                    "MEGA_GIT__PUSH_AUTH: none",
                    'MEGA_GIT__PUSH_AUTH: "${PUSH_AUTH_MODE:-none}"',
                ),
                encoding="utf-8",
            )
            implicit_none_conflict = root / "storage-conflict-implicit-none.yml"
            implicit_none_conflict.write_text(
                raw_storage.replace(
                    'MEGA_GIT__ANONYMOUS_ACCESS: "true"',
                    'MEGA_GIT__ANONYMOUS_ACCESS: "false"',
                ).replace("  MEGA_GIT__PUSH_AUTH: none\n", ""),
                encoding="utf-8",
            )

            # Claude R61 P2-1(a): base-only preflight must allow private storage-only base Compose
            # so operators can resolve it with --set git.anonymous_access=true.
            base_only_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; MODE=storage ACCESS=local dl08_cedar_install_guard --base-only "$2"',
                    "bash",
                    str(DEPLOY),
                    str(literal_conflict),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(base_only_proc.returncode, 0, base_only_proc.stdout + base_only_proc.stderr)

            for label, bad_compose in (
                ("literal", literal_conflict),
                ("interpolated", interp_conflict),
                ("implicit-none", implicit_none_conflict),
            ):
                with self.subTest(conflict_kind=label):
                    case_dir = root / f"conflict-{label}"
                    case_dir.mkdir(mode=0o700)
                    deploy_dir = case_dir / "deploy"
                    deploy_dir.mkdir(mode=0o700)
                    state_file = deploy_dir / "deploy-state.json"
                    prior_bytes = json.dumps({"schema_version": 1, "values": {"deployment.mode": "storage-only"}}).encode("utf-8")
                    state_file.write_bytes(prior_bytes)

                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                            'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                            'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                            'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; '
                            'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                            'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                            'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe',
                            "bash",
                            str(DEPLOY),
                            str(case_dir),
                            str(bad_compose),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("GIT_PUSH_AUTH_CONFLICT", proc.stderr)
                    json_lines = [line for line in proc.stderr.splitlines() if line.strip().startswith("{")]
                    self.assertTrue(json_lines, proc.stderr)
                    err_doc = json.loads(json_lines[0])
                    self.assertEqual(err_doc["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")
                    self.assertEqual(err_doc["error"]["key"], "git.push_auth")
                    self.assertEqual(state_file.read_bytes(), prior_bytes)
                    self.assertFalse((deploy_dir / "secrets" / "mega2" / "dlwb-override.yml").exists())
                    dlwb_env = _load_override_mega2_env((case_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
                    self.assertNotIn("MEGA_GIT__ANONYMOUS_ACCESS", dlwb_env)

                    # Final JSON path (apply_stack line ~3263) also refuses with structured GIT_PUSH_AUTH_CONFLICT.
                    final_json = case_dir / "final.json"
                    final_json.write_text(
                        json.dumps(
                            {
                                "services": {
                                    "mega2": {
                                        "environment": {
                                            "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                            "MEGA_GIT__PUSH_AUTH": "none",
                                            "MEGA_GIT__ANONYMOUS_ACCESS": False,
                                            "MEGA_CEDAR__ENFORCEMENT": "off",
                                        }
                                    }
                                }
                            }
                        ),
                        encoding="utf-8",
                    )
                    fin_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; MODE=storage ACCESS=local dl08_cedar_install_guard "$2" "$3"',
                            "bash",
                            str(DEPLOY),
                            str(final_json),
                            str(state_file),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(fin_proc.returncode, 0)
                    fin_json_lines = [line for line in fin_proc.stderr.splitlines() if line.strip().startswith("{")]
                    self.assertTrue(fin_json_lines, fin_proc.stderr)
                    self.assertEqual(json.loads(fin_json_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")
                    self.assertEqual(state_file.read_bytes(), prior_bytes)

            # Explicit --set git.anonymous_access=true resolves the conflict and succeeds.
            resolve_dir = root / "resolve-explicit"
            resolve_dir.mkdir(mode=0o700)
            res_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                    'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=local; '
                    'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe --set git.anonymous_access=true && '
                    'dl08_cedar_install_guard "$COMPOSE_FILE" "" "$DLWB_OVERRIDE_FILE"',
                    "bash",
                    str(DEPLOY),
                    str(resolve_dir),
                    str(literal_conflict),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(res_proc.returncode, 0, res_proc.stdout + res_proc.stderr)
            res_dlwb = _load_override_mega2_env((resolve_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertEqual(res_dlwb["MEGA_GIT__ANONYMOUS_ACCESS"], "true")

    def test_dl44_merged_guard_refuses_review_token_and_receive_pack_conflicts(self):
        # Codex R63 P1 & Claude R63 P2-1: merged overlay/final.json guard must reject
        # review+token and push_auth+ssh_receive_pack=true with GIT_PUSH_AUTH_CONFLICT,
        # while keeping external storage-only (trunk+token+receive_pack=false) and
        # normal local MegaUI (review+omitted push_auth+receive_pack=true) valid.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

            # (a) Private MegaUI base Compose supplying MEGA_GIT__PUSH_AUTH=token +
            #     MegaUI builder (MEGA_GIT__SSH_RECEIVE_PACK=true) + images-only overlay -> GIT_PUSH_AUTH_CONFLICT.
            raw_megaui = (ROOT / "linux-megaui-compose.yml").read_text(encoding="utf-8")
            priv_megaui = root / "private-megaui-token.yml"
            priv_megaui.write_text(
                raw_megaui.replace(
                    "MEGA_MONOREPO__PUSH_POLICY: review",
                    "MEGA_MONOREPO__PUSH_POLICY: review\n  MEGA_GIT__PUSH_AUTH: token",
                ),
                encoding="utf-8",
            )
            case_a_dir = root / "case-a"
            case_a_dir.mkdir(mode=0o700)
            deploy_a = case_a_dir / "deploy"
            deploy_a.mkdir(mode=0o700)
            state_a = deploy_a / "deploy-state.json"
            prior_a = json.dumps({"schema_version": 1, "values": {"deployment.mode": "megaui"}}).encode("utf-8")
            state_a.write_bytes(prior_a)

            proc_a = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                    'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=megaui; ACCESS=local; '
                    'COMPOSE_FILE="$3"; COMPOSE_DIR="$(dirname "$3")"; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; IMAGE_WEB=genedna/megaui:latest; '
                    'IMAGE_DBINIT=genedna/megaui-db-init:latest; IMAGE_COLLAB=genedna/megaui-collab:latest; '
                    'DEPLOY_PULL_POLICY=never; SSH_ENABLED=true; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    str(case_a_dir),
                    str(priv_megaui),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(proc_a.returncode, 0)
            json_lines_a = [line for line in proc_a.stderr.splitlines() if line.strip().startswith("{")]
            self.assertTrue(json_lines_a, proc_a.stderr)
            err_a = json.loads(json_lines_a[0])
            self.assertEqual(err_a["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")
            self.assertEqual(err_a["error"]["key"], "git.push_auth")
            self.assertEqual(state_a.read_bytes(), prior_a)
            self.assertFalse((deploy_a / "secrets" / "mega2" / "dlwb-override.yml").exists())

            # (b)-(e) and normal local MegaUI via dl08_cedar_install_guard on final.json.
            guard_cases = (
                (
                    "final_json_review_token_receive_pack_true",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "review",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "true",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "final_json_review_token_receive_pack_false",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "review",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "final_json_review_none_receive_pack_false",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "review",
                        "MEGA_GIT__PUSH_AUTH": "none",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "final_json_trunk_token_receive_pack_true",
                    "DL_MODE=storage DL_ACCESS=external DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "true",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "external_storage_empty_push_tokens_list",
                    "DL_MODE=storage DL_ACCESS=external DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "false",
                        "MEGA_GIT__PUSH_TOKENS": "[]",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "external_storage_missing_gateway_evidence",
                    "DL_MODE=storage DL_ACCESS=external DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "false",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "external_storage_trunk_token_receive_pack_false",
                    "DL_MODE=storage DL_ACCESS=external DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__PUSH_TOKENS": '[{"name":"installer","token":"secret-value"}]',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    True,
                ),
                (
                    "normal_local_megaui_review_omitted_push_auth_receive_pack_true",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "review",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "true",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    True,
                ),
                (
                    "implicit_review_token",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_CONFIG": "/etc/mega2/config-review.toml",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_unprovisioned_token",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_empty_push_tokens_list",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS": "[]",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_incomplete_push_token_entry",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS": '[{"name":"ci"}]',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_incomplete_indexed_push_token_entry",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0__NAME": "ci",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_unverified_custom_mega_config",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_CONFIG": "/etc/mega2/custom.toml",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_valid_provisioned_push_tokens_json",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS": '[{"name":"ci","token":"ci-secret-value"}]',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    True,
                ),
                (
                    "local_valid_provisioned_push_tokens_indexed",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0__NAME": "ci",
                        "MEGA_GIT__PUSH_TOKENS__0__TOKEN": "ci-secret-value",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    True,
                ),
                (
                    "local_mixed_valid_json_invalid_indexed_push_tokens",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS": '[{"name":"ci","token":"ci-secret-value"}]',
                        "MEGA_GIT__PUSH_TOKENS__0__NAME": "ci",
                        "MEGA_GIT__PUSH_TOKENS__0__TOKEN": "",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_mixed_indexed_token_field_then_whole",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0__TOKEN": "",
                        "MEGA_GIT__PUSH_TOKENS__0": '{"name":"ci","token":"ci-secret-value"}',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_mixed_indexed_whole_then_token_field",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0": '{"name":"ci","token":"ci-secret-value"}',
                        "MEGA_GIT__PUSH_TOKENS__0__TOKEN": "",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_mixed_indexed_valid_field_then_whole",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0__NAME": "ci",
                        "MEGA_GIT__PUSH_TOKENS__0": '{"name":"ci","token":"ci-secret-value"}',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_mixed_indexed_whole_then_valid_field",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0": '{"name":"ci","token":"ci-secret-value"}',
                        "MEGA_GIT__PUSH_TOKENS__0__NAME": "ci",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_leading_zero_split_indexed_push_tokens",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0__NAME": "ci",
                        "MEGA_GIT__PUSH_TOKENS__00__TOKEN": "s",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_leading_zero_whole_indexed_push_tokens",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__00": '{"name":"ci","token":"s"}',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_leading_zero_field_indexed_push_tokens",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__01__NAME": "ci",
                        "MEGA_GIT__PUSH_TOKENS__01__TOKEN": "s",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_megaui_omitted_policy_token_without_custom_config",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_mixed_indexed_empty_whole_and_complete_fields",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__0": '{"name":"","token":""}',
                        "MEGA_GIT__PUSH_TOKENS__0__NAME": "ci",
                        "MEGA_GIT__PUSH_TOKENS__0__TOKEN": "s",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "local_non_ascii_digit_indexed_push_tokens",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_GIT__PUSH_TOKENS__\u0661": '{"name":"ci","token":"s"}',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "final_json_megaui_trunk_missing_push_auth",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_CONFIG": "/etc/mega2/config-review.toml",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "external_storage_explicit_trunk_overrides_review_config",
                    "DL_MODE=storage DL_ACCESS=external DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_CONFIG": "/etc/mega2/config-review.toml",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__PUSH_TOKENS": '[{"name":"installer","token":"secret-value"}]',
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    True,
                ),
                (
                    "final_json_trunk_none_receive_pack_true",
                    "DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_CONFIG": "/etc/mega2/config.toml",
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "none",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "true",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "storage_only_empty_push_policy_unprovisioned_token",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_BASE_DIR": "/var/lib/mega2",
                        "MEGA_GIT__PUSH_AUTH": "token",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
                (
                    "invalid_auth",
                    "DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0",
                    {
                        "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                        "MEGA_GIT__PUSH_AUTH": "tokne",
                        "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                        "MEGA_CEDAR__ENFORCEMENT": "off",
                    },
                    False,
                ),
            )
            for label, var_prefix, mega2_env_map, expect_ok in guard_cases:
                with self.subTest(guard_case=label):
                    final_json = root / f"{label}.json"
                    final_json.write_text(
                        json.dumps({"services": {"mega2": {"environment": mega2_env_map}}}),
                        encoding="utf-8",
                    )
                    fin_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            f'source "$1"; {var_prefix} dl08_cedar_install_guard "$2"',
                            "bash",
                            str(DEPLOY),
                            str(final_json),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if expect_ok:
                        self.assertEqual(fin_proc.returncode, 0, fin_proc.stdout + fin_proc.stderr)
                    else:
                        self.assertNotEqual(fin_proc.returncode, 0)
                        fin_json_lines = [line for line in fin_proc.stderr.splitlines() if line.strip().startswith("{")]
                        self.assertTrue(fin_json_lines, fin_proc.stderr)
                        err_doc = json.loads(fin_json_lines[0])
                        self.assertEqual(err_doc["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")
                        self.assertEqual(err_doc["error"]["key"], "git.push_auth")

            # Verified host custom MEGA_CONFIG (direct path or bind-mounted) with valid [[git.push_tokens]] passes,
            # while a custom MEGA_CONFIG on host lacking valid [[git.push_tokens]] is refused with GIT_PUSH_AUTH_CONFLICT.
            valid_custom_toml = root / "valid-custom.toml"
            valid_custom_toml.write_text(
                '[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "installer"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            empty_custom_toml = root / "empty-custom.toml"
            empty_custom_toml.write_text('[git]\npush_auth = "token"\n', encoding="utf-8")

            mounted_valid_compose = root / "mounted-valid-custom.yml"
            mounted_valid_compose.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {valid_custom_toml}:/etc/mega2/custom.toml:ro\n"
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            mounted_ok = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(mounted_valid_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(mounted_ok.returncode, 0, mounted_ok.stdout + mounted_ok.stderr)

            mounted_empty_compose = root / "mounted-empty-custom.yml"
            mounted_empty_compose.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {empty_custom_toml}:/etc/mega2/custom.toml:ro\n"
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            mounted_bad = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(mounted_empty_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(mounted_bad.returncode, 0)
            mounted_bad_lines = [line for line in mounted_bad.stderr.splitlines() if line.strip().startswith("{")]
            self.assertTrue(mounted_bad_lines, mounted_bad.stderr)
            self.assertEqual(json.loads(mounted_bad_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # Codex R67 P2-1: directory bind mounts resolve relative suffix, most specific covering bind wins,
            # and unmounted coincidental host paths are refused/ignored.
            cfg_dir = root / "cfgdir"
            (cfg_dir / "sub").mkdir(parents=True)
            (cfg_dir / "valid-custom.toml").write_text(
                '[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "dir-mount"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            (cfg_dir / "sub" / "custom.toml").write_text(
                '[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "sub-valid"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            dir_mount_compose = root / "dir-mount-custom.yml"
            dir_mount_compose.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {cfg_dir}:/opt/dl44-config:ro\n"
                "    environment:\n"
                "      MEGA_CONFIG: /opt/dl44-config/valid-custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            dir_ok = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(dir_mount_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(dir_ok.returncode, 0, dir_ok.stdout + dir_ok.stderr)

            # Most-specific covering bind mount overrides a parent directory bind mount.
            specific_bad_compose = root / "specific-bad-custom.yml"
            specific_bad_compose.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {cfg_dir}:/opt/dl44-config:ro\n"
                f"      - {empty_custom_toml}:/opt/dl44-config/sub/custom.toml:ro\n"
                "    environment:\n"
                "      MEGA_CONFIG: /opt/dl44-config/sub/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            specific_bad = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(specific_bad_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(specific_bad.returncode, 0)
            self.assertEqual(
                json.loads([ln for ln in specific_bad.stderr.splitlines() if ln.strip().startswith("{")][0])["error"]["code"],
                "GIT_PUSH_AUTH_CONFLICT",
            )

            # Unmounted coincidental host file must be ignored/refused when no bind mount covers MEGA_CONFIG.
            unmounted_compose = root / "unmounted-host-coincidence.yml"
            unmounted_compose.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {cfg_dir}:/opt/other-dir:ro\n"
                "    environment:\n"
                f"      MEGA_CONFIG: {valid_custom_toml}\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            unmounted_bad = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(unmounted_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(unmounted_bad.returncode, 0)
            self.assertEqual(
                json.loads([ln for ln in unmounted_bad.stderr.splitlines() if ln.strip().startswith("{")][0])["error"]["code"],
                "GIT_PUSH_AUTH_CONFLICT",
            )

            # Codex R68 P2-2: nested non-bind mount (volume/tmpfs) shadows parent bind, and short-form
            # named volumes (empty:/opt/dl44-config/sub) must not be treated as host bind paths.
            (cfg_dir / "sub" / "config.toml").write_text(
                '[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "sub-valid"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            shadow_json = root / "nested-volume-shadow.json"
            shadow_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "volumes": [
                                    {"type": "bind", "source": str(cfg_dir), "target": "/opt/dl44-config"},
                                    {
                                        "type": "volume",
                                        "source": "empty",
                                        "target": "/opt/dl44-config/sub",
                                        "volume": {"nocopy": True},
                                    },
                                ],
                                "environment": {
                                    "MEGA_CONFIG": "/opt/dl44-config/sub/config.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                    "MEGA_GIT__PUSH_AUTH": "token",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                    "MEGA_CEDAR__ENFORCEMENT": "off",
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            shadow_short_yml = root / "nested-short-volume-shadow.yml"
            shadow_short_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {cfg_dir}:/opt/dl44-config:ro\n"
                "      - empty:/opt/dl44-config/sub\n"
                "    environment:\n"
                "      MEGA_CONFIG: /opt/dl44-config/sub/config.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            shadow_long_yml = root / "nested-long-volume-shadow.yml"
            shadow_long_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                "      - type: bind\n"
                f"        source: {cfg_dir}\n"
                "        target: /opt/dl44-config\n"
                "      - type: volume\n"
                "        source: empty\n"
                "        target: /opt/dl44-config/sub\n"
                "        volume:\n"
                "          nocopy: true\n"
                "    environment:\n"
                "      MEGA_CONFIG: /opt/dl44-config/sub/config.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            rel_bind_yml = root / "relative-bind-ok.yml"
            rel_bind_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                "      - ./cfgdir:/opt/dl44-config:ro\n"
                "    environment:\n"
                "      MEGA_CONFIG: /opt/dl44-config/sub/config.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            for shadow_label, shadow_path in (
                ("nested_json_volume", shadow_json),
                ("nested_short_named_volume", shadow_short_yml),
                ("nested_yaml_long_volume", shadow_long_yml),
            ):
                with self.subTest(mount_shadow_case=shadow_label):
                    s_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                            "bash",
                            str(DEPLOY),
                            str(shadow_path),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(s_proc.returncode, 0)
                    s_lines = [ln for ln in s_proc.stderr.splitlines() if ln.strip().startswith("{")]
                    self.assertTrue(s_lines, s_proc.stderr)
                    self.assertEqual(json.loads(s_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")
            rel_ok = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(rel_bind_yml),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(rel_ok.returncode, 0, rel_ok.stdout + rel_ok.stderr)

            # Codex R78 P1: Local MegaUI with omitted MEGA_MONOREPO__PUSH_POLICY + MEGA_GIT__PUSH_AUTH=token
            # refuses unprovisioned custom config and passes when custom config declares monorepo.push_policy="trunk" + valid [[git.push_tokens]].
            megaui_empty_custom_toml = root / "megaui-empty-custom.toml"
            megaui_empty_custom_toml.write_text('[git]\npush_auth = "token"\n', encoding="utf-8")
            megaui_empty_compose = root / "megaui-empty-custom.yml"
            megaui_empty_compose.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {megaui_empty_custom_toml}:/etc/mega2/custom.toml:ro\n"
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            megaui_empty_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(megaui_empty_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(megaui_empty_proc.returncode, 0)
            megaui_empty_lines = [ln for ln in megaui_empty_proc.stderr.splitlines() if ln.strip().startswith("{")]
            self.assertTrue(megaui_empty_lines, megaui_empty_proc.stderr)
            self.assertEqual(json.loads(megaui_empty_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            megaui_trunk_custom_toml = root / "megaui-trunk-custom.toml"
            megaui_trunk_custom_toml.write_text(
                '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\n\n'
                '[[git.push_tokens]]\nname = "ci"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            megaui_trunk_compose = root / "megaui-trunk-custom.yml"
            megaui_trunk_compose.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {megaui_trunk_custom_toml}:/etc/mega2/custom.toml:ro\n"
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            megaui_trunk_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=megaui DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(megaui_trunk_compose),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(megaui_trunk_proc.returncode, 0, megaui_trunk_proc.stdout + megaui_trunk_proc.stderr)

            # Codex R77 P2: Compose variable interpolation (${VAR:-default}) in short and long volume mounts
            # must be resolved BEFORE splitting short-form source:target[:mode] on ':'.
            interp_dir = root / "interp-cfg"
            interp_dir.mkdir(mode=0o700)
            interp_custom_toml = interp_dir / "custom.toml"
            interp_dollar_dir = interp_dir / "a$b"
            interp_dollar_dir.mkdir(mode=0o700)
            interp_dollar_toml = interp_dollar_dir / "custom.toml"
            interp_dollar_toml.write_text(
                '[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "ci"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            interp_private_yml = interp_dir / "private.yml"
            interp_private_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                '      - "${CFG_DIR:-.}/custom.toml:/etc/mega2/custom.toml:ro"\n'
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            interp_literal_yml = interp_dir / "literal.yml"
            interp_literal_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                '      - "./custom.toml:/etc/mega2/custom.toml:ro"\n'
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            interp_long_yml = interp_dir / "long.yml"
            interp_long_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                "      - type: bind\n"
                '        source: "${CFG_DIR:-.}/custom.toml"\n'
                '        target: "${TGT_DIR:-/etc/mega2}/custom.toml"\n'
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            interp_dollar_yml = interp_dir / "dollar-escaped.yml"
            interp_dollar_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                '      - "./a$$b/custom.toml:/etc/mega2/custom.toml:ro"\n'
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            interp_inline_yml = interp_dir / "inline-list.yml"
            interp_inline_yml.write_text(
                "services:\n  mega2:\n"
                '    volumes: ["${CFG_DIR:-.}/custom.toml:/etc/mega2/custom.toml:ro"]\n'
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            interp_long_type_yml = interp_dir / "long-type.yml"
            interp_long_type_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                "      - type: ${T:-bind}\n"
                '        source: "${CFG_DIR:-.}/custom.toml"\n'
                '        target: "${TGT_DIR:-/etc/mega2}/custom.toml"\n'
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            interp_env = {k: v for k, v in env.items() if k not in ("CFG_DIR", "TGT_DIR", "T")}
            # 1) Missing custom.toml -> refused with GIT_PUSH_AUTH_CONFLICT.
            interp_missing = subprocess.run(
                [
                    "bash",
                    "-c",
                    'unset CFG_DIR TGT_DIR T; source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(interp_private_yml),
                ],
                env=interp_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(interp_missing.returncode, 0)
            self.assertEqual(
                json.loads([ln for ln in interp_missing.stderr.splitlines() if ln.strip().startswith("{")][0])["error"]["code"],
                "GIT_PUSH_AUTH_CONFLICT",
            )
            # 2) Empty custom.toml -> refused with GIT_PUSH_AUTH_CONFLICT.
            interp_custom_toml.write_text('[git]\npush_auth = "token"\n', encoding="utf-8")
            interp_empty = subprocess.run(
                [
                    "bash",
                    "-c",
                    'unset CFG_DIR TGT_DIR T; source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(interp_private_yml),
                ],
                env=interp_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(interp_empty.returncode, 0)
            self.assertEqual(
                json.loads([ln for ln in interp_empty.stderr.splitlines() if ln.strip().startswith("{")][0])["error"]["code"],
                "GIT_PUSH_AUTH_CONFLICT",
            )
            # 3) Valid custom.toml -> interpolated short, literal short, long, $$ source, inline-list, and type=${T:-bind} pass.
            interp_custom_toml.write_text(
                '[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "ci"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            for interp_label, interp_yml in (
                ("short_interpolated", interp_private_yml),
                ("short_literal", interp_literal_yml),
                ("long_interpolated", interp_long_yml),
                ("short_dollar_escaped", interp_dollar_yml),
                ("short_inline_list_interpolated", interp_inline_yml),
                ("long_type_interpolated", interp_long_type_yml),
            ):
                with self.subTest(interp_volume_case=interp_label):
                    interp_ok = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'unset CFG_DIR TGT_DIR T; source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                            "bash",
                            str(DEPLOY),
                            str(interp_yml),
                        ],
                        env=interp_env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(interp_ok.returncode, 0, interp_ok.stdout + interp_ok.stderr)

            # Claude R74 P2-2: standalone named-volume mounts (long type: volume in YAML/JSON and short
            # volname:/etc/mega2/custom.toml) must never count as a provisioned bind-mounted custom MEGA_CONFIG,
            # even when a file of the same name exists in the compose file directory.
            named_vol_host_file = root / "volname"
            named_vol_host_file.write_text(
                '[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "vol"\ntoken = "secret-value"\n',
                encoding="utf-8",
            )
            named_vol_long_yml = root / "named-vol-long.yml"
            named_vol_long_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                "      - type: volume\n"
                "        source: volname\n"
                "        target: /etc/mega2/custom.toml\n"
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            named_vol_long_json = root / "named-vol-long.json"
            named_vol_long_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "volumes": [
                                    {
                                        "type": "volume",
                                        "source": "volname",
                                        "target": "/etc/mega2/custom.toml",
                                    }
                                ],
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/custom.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                    "MEGA_GIT__PUSH_AUTH": "token",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                    "MEGA_CEDAR__ENFORCEMENT": "off",
                                },
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            named_vol_short_yml = root / "named-vol-short.yml"
            named_vol_short_yml.write_text(
                "services:\n  mega2:\n    volumes:\n"
                "      - volname:/etc/mega2/custom.toml\n"
                "    environment:\n"
                "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            for nv_label, nv_path in (
                ("named_vol_long_yaml", named_vol_long_yml),
                ("named_vol_long_json", named_vol_long_json),
                ("named_vol_short_yaml", named_vol_short_yml),
            ):
                with self.subTest(named_volume_case=nv_label):
                    nv_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                            "bash",
                            str(DEPLOY),
                            str(nv_path),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(nv_proc.returncode, 0)
                    nv_lines = [ln for ln in nv_proc.stderr.splitlines() if ln.strip().startswith("{")]
                    self.assertTrue(nv_lines, nv_proc.stderr)
                    nv_err = json.loads(nv_lines[0])["error"]
                    self.assertEqual(nv_err["code"], "GIT_PUSH_AUTH_CONFLICT")
                    self.assertEqual(nv_err["key"], "git.push_auth")
                    self.assertIn("provisioned [[git.push_tokens]]", nv_err["message"])

            # Codex R67 P2-2 + Claude R67 P2-3: symlink refusal, per-entry missing token, non-string inline token,
            # and valid multi-line / dotted custom MEGA_CONFIG cases via guard.
            symlink_toml = root / "symlink-custom.toml"
            symlink_toml.symlink_to(valid_custom_toml)
            missing_second_tok = root / "missing-second-token.toml"
            missing_second_tok.write_text(
                '[git]\npush_auth = "token"\n\n'
                '[[git.push_tokens]]\nname = "ci"\ntoken = "ok"\n\n'
                '[[git.push_tokens]]\nname = "incomplete"\n',
                encoding="utf-8",
            )
            non_str_tok = root / "non-str-token.toml"
            non_str_tok.write_text('[git]\npush_tokens = [{name = "ci", token = 123}]\n', encoding="utf-8")
            multiline_tok = root / "multiline-token.toml"
            multiline_tok.write_text(
                '[git]\npush_tokens = [\n  { name = "ci", token = "secret-value" },\n]\n',
                encoding="utf-8",
            )
            dotted_tok = root / "dotted-token.toml"
            dotted_tok.write_text(
                'git.push_tokens = [\n  { name = "ci", token = "secret-value" },\n]\n',
                encoding="utf-8",
            )
            for cfg_label, cfg_path, expect_cfg_ok in (
                ("symlink_refused", symlink_toml, False),
                ("missing_second_token_refused", missing_second_tok, False),
                ("non_str_token_refused", non_str_tok, False),
                ("multiline_inline_ok", multiline_tok, True),
                ("dotted_inline_ok", dotted_tok, True),
            ):
                with self.subTest(custom_cfg_case=cfg_label):
                    c_yml = root / f"{cfg_label}.yml"
                    c_yml.write_text(
                        "services:\n  mega2:\n    volumes:\n"
                        f"      - {cfg_path}:/etc/mega2/custom.toml:ro\n"
                        "    environment:\n"
                        "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                        "      MEGA_GIT__PUSH_AUTH: token\n"
                        "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                        "      MEGA_CEDAR__ENFORCEMENT: off\n",
                        encoding="utf-8",
                    )
                    c_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                            "bash",
                            str(DEPLOY),
                            str(c_yml),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if expect_cfg_ok:
                        self.assertEqual(c_proc.returncode, 0, c_proc.stdout + c_proc.stderr)
                    else:
                        self.assertNotEqual(c_proc.returncode, 0)
                        c_lines = [ln for ln in c_proc.stderr.splitlines() if ln.strip().startswith("{")]
                        self.assertTrue(c_lines, c_proc.stderr)
                        self.assertEqual(json.loads(c_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # Claude R69 P2-1: symlinked file or parent directory component under a directory bind source
            # (exercising rel_parts traversal in verify_custom_mega_config_tokens) must be refused with
            # git_push_auth_trunk_token_unprovisioned.
            (cfg_dir / "sym-file.toml").symlink_to(valid_custom_toml)
            (cfg_dir / "sym-dir").symlink_to(cfg_dir / "sub")
            for sym_label, container_cfg in (
                ("dir_bind_symlink_file", "/opt/dl44-config/sym-file.toml"),
                ("dir_bind_symlink_parent_dir", "/opt/dl44-config/sym-dir/custom.toml"),
            ):
                with self.subTest(custom_cfg_symlink_case=sym_label):
                    sym_yml = root / f"{sym_label}.yml"
                    sym_yml.write_text(
                        "services:\n  mega2:\n    volumes:\n"
                        f"      - {cfg_dir}:/opt/dl44-config:ro\n"
                        "    environment:\n"
                        f"      MEGA_CONFIG: {container_cfg}\n"
                        "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                        "      MEGA_GIT__PUSH_AUTH: token\n"
                        "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                        "      MEGA_CEDAR__ENFORCEMENT: off\n",
                        encoding="utf-8",
                    )
                    sym_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                            "bash",
                            str(DEPLOY),
                            str(sym_yml),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertNotEqual(sym_proc.returncode, 0)
                    sym_lines = [ln for ln in sym_proc.stderr.splitlines() if ln.strip().startswith("{")]
                    self.assertTrue(sym_lines, sym_proc.stderr)
                    sym_err = json.loads(sym_lines[0])["error"]
                    self.assertEqual(sym_err["code"], "GIT_PUSH_AUTH_CONFLICT")
                    self.assertEqual(sym_err["key"], "git.push_auth")
                    self.assertIn("provisioned [[git.push_tokens]]", sym_err["message"])

            # Codex R70 P2-1: verified gateway profile mount passes, while explicit empty
            # MEGA_GIT__PUSH_TOKENS="[]" overrides gateway profile provisioning and refuses.
            gw_profile_toml = root / "config.gateway.toml"
            gw_profile_toml.write_text(
                '[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n',
                encoding="utf-8",
            )
            gw_mounted_ok = root / "external-gateway-mounted-ok.yml"
            gw_mounted_ok.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {gw_profile_toml}:/etc/mega2/config.gateway.toml:ro\n"
                "    environment:\n"
                "      MEGA_PROFILE: gateway\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_GIT__ANONYMOUS_ACCESS: \"false\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            gw_ok_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=external DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(gw_mounted_ok),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(gw_ok_proc.returncode, 0, gw_ok_proc.stdout + gw_ok_proc.stderr)

            gw_empty_override = root / "external-gateway-empty-override.yml"
            gw_empty_override.write_text(
                "services:\n  mega2:\n    volumes:\n"
                f"      - {gw_profile_toml}:/etc/mega2/config.gateway.toml:ro\n"
                "    environment:\n"
                "      MEGA_PROFILE: gateway\n"
                "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                "      MEGA_GIT__PUSH_AUTH: token\n"
                "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                "      MEGA_GIT__ANONYMOUS_ACCESS: \"false\"\n"
                "      MEGA_GIT__PUSH_TOKENS: \"[]\"\n"
                "      MEGA_CEDAR__ENFORCEMENT: off\n",
                encoding="utf-8",
            )
            gw_bad_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=external DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(gw_empty_override),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertNotEqual(gw_bad_proc.returncode, 0)
            gw_bad_lines = [ln for ln in gw_bad_proc.stderr.splitlines() if ln.strip().startswith("{")]
            self.assertTrue(gw_bad_lines, gw_bad_proc.stderr)
            self.assertEqual(json.loads(gw_bad_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # Codex R74 P1: mounted custom MEGA_CONFIG where [git] is an array ([[git]] + [[git.push_tokens]],
            # [[git]] + inline push_tokens = [...], or git = [...]) must refuse with GIT_PUSH_AUTH_CONFLICT
            # under both native tomllib and the fallback parser path.
            git_array_aot_toml = root / "git-array-aot.toml"
            git_array_aot_toml.write_text(
                '[[git]]\n[[git.push_tokens]]\nname = "ci"\ntoken = "fixture"\n',
                encoding="utf-8",
            )
            git_array_inline_toml = root / "git-array-inline.toml"
            git_array_inline_toml.write_text(
                '[[git]]\npush_tokens = [{ name = "ci", token = "fixture" }]\n',
                encoding="utf-8",
            )
            git_inline_array_toml = root / "git-inline-array.toml"
            git_inline_array_toml.write_text(
                'git = [{ push_tokens = [{ name = "ci", token = "fixture" }] }]\n',
                encoding="utf-8",
            )
            no_tomllib_bin = root / "no-tomllib-bin"
            no_tomllib_bin.mkdir(mode=0o700)
            no_tomllib_py_helper = no_tomllib_bin / "shim.py"
            no_tomllib_py_helper.write_text(
                "import os, sys\n"
                f"REAL_PY = {sys.executable!r}\n"
                "args = sys.argv[1:]\n"
                "if '-' in args:\n"
                "    idx = args.index('-')\n"
                "    code = sys.stdin.read()\n"
                "    sys.modules['tomllib'] = None\n"
                "    sys.argv = args[idx:]\n"
                "    exec(compile(code, '<stdin>', 'exec'), {'__name__': '__main__'})\n"
                "else:\n"
                "    os.execv(REAL_PY, [REAL_PY] + args)\n",
                encoding="utf-8",
            )
            no_tomllib_shim = no_tomllib_bin / "python3"
            no_tomllib_shim.write_text(
                f"#!/bin/sh\nexec {sys.executable!r} -I -B {str(no_tomllib_py_helper)!r} \"$@\"\n",
                encoding="utf-8",
            )
            no_tomllib_shim.chmod(0o700)
            fallback_env = dict(env, PATH=f"{no_tomllib_bin}:{env.get('PATH', os.environ.get('PATH', ''))}")

            # Verify fallback parser shim accepts a genuinely valid mounted custom config.
            fb_valid_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                    "bash",
                    str(DEPLOY),
                    str(mounted_valid_compose),
                ],
                env=fallback_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(fb_valid_proc.returncode, 0, fb_valid_proc.stdout + fb_valid_proc.stderr)

            for arr_label, arr_toml in (
                ("git_array_aot", git_array_aot_toml),
                ("git_array_inline", git_array_inline_toml),
                ("git_inline_array", git_inline_array_toml),
            ):
                arr_compose = root / f"{arr_label}.yml"
                arr_compose.write_text(
                    "services:\n  mega2:\n    volumes:\n"
                    f"      - {arr_toml}:/etc/mega2/custom.toml:ro\n"
                    "    environment:\n"
                    "      MEGA_CONFIG: /etc/mega2/custom.toml\n"
                    "      MEGA_MONOREPO__PUSH_POLICY: trunk\n"
                    "      MEGA_GIT__PUSH_AUTH: token\n"
                    "      MEGA_GIT__SSH_RECEIVE_PACK: \"false\"\n"
                    "      MEGA_CEDAR__ENFORCEMENT: off\n",
                    encoding="utf-8",
                )
                for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                    with self.subTest(git_array_case=arr_label, parser=parser_label):
                        arr_proc = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'source "$1"; DL_MODE=storage DL_ACCESS=local DL08_GUARD_BASE_ONLY=0 dl08_cedar_install_guard "$2"',
                                "bash",
                                str(DEPLOY),
                                str(arr_compose),
                            ],
                            env=run_env,
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertNotEqual(arr_proc.returncode, 0)
                        arr_lines = [ln for ln in arr_proc.stderr.splitlines() if ln.strip().startswith("{")]
                        self.assertTrue(arr_lines, arr_proc.stderr)
                        arr_err = json.loads(arr_lines[0])["error"]
                        self.assertEqual(arr_err["code"], "GIT_PUSH_AUTH_CONFLICT")
                        self.assertEqual(arr_err["key"], "git.push_auth")
                        self.assertIn("provisioned [[git.push_tokens]]", arr_err["message"])

    def test_dl44_toml_push_tokens_fallback_parity_with_tomllib(self):
        # Codex R67 P2-2 + Claude R67 P2-3: extract the guard's TOML parser from sh_10_wizard.sh
        # and verify _fallback_parse_toml_push_tokens matches tomllib on valid and invalid inputs.
        wiz_src = (ROOT / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
        start_marker = "def is_valid_push_token_entry(entry):"
        end_marker = "def evaluate_push_token_env(mega2_env):"
        s_idx = wiz_src.index(start_marker)
        e_idx = wiz_src.index(end_marker, s_idx)
        parser_src = (
            "import json\nimport re\n"
            + "try:\n    import tomllib as _tomllib\nexcept ImportError:\n    _tomllib = None\n"
            + wiz_src[s_idx:e_idx]
        )
        runner_tail = """
if __name__ == "__main__":
    import sys as _sys
    _payload = json.loads(_sys.stdin.read())
    _case_out = []
    for _lbl, _txt, _allow in _payload["cases"]:
        _toks = parse_toml_push_tokens(_txt, allow_bare_push_tokens=_allow)
        _valid = bool(_toks) and all(is_valid_push_token_entry(_it) for _it in _toks)
        _case_out.append([_lbl, _toks, _valid])
    _git_out = []
    for _lbl, _txt in _payload["git_cases"]:
        _git_out.append([_lbl, parse_toml_monorepo_push_policy(_txt), parse_toml_git_fields(_txt)])
    _cfg_out = []
    for _lbl, _txt in _payload.get("raw_cfgs", []):
        _cfg_out.append([
            _lbl,
            parse_toml_monorepo_push_policy(_txt),
            parse_toml_git_fields(_txt),
            parse_toml_oci_fields(_txt),
            parse_toml_push_tokens(_txt, allow_bare_push_tokens=False),
        ])
    _oci_out = []
    for _lbl, _txt in _payload.get("oci_cases", []):
        _oci_out.append([_lbl, parse_toml_oci_fields(_txt)])
    print(json.dumps({"cases": _case_out, "git_cases": _git_out, "raw_cfgs": _cfg_out, "oci_cases": _oci_out}))
"""
        try:
            import tomllib as real_tomllib
        except ImportError:
            real_tomllib = None

        cases = (
            ("aot_valid", '[[git.push_tokens]]\nname = "ci"\ntoken = "secret"\n', False, True),
            ("inline_valid", '[git]\npush_tokens = [{name = "ci", token = "secret"}]\n', False, True),
            (
                "multiline_inline_valid",
                '[git]\npush_tokens = [\n  { name = "ci", token = "secret" },\n  { name = "cd", token = "secret2" },\n]\n',
                False,
                True,
            ),
            (
                "dotted_multiline_valid",
                'git.push_tokens = [\n  { name = "ci", token = "secret" },\n]\n',
                False,
                True,
            ),
            ("bare_inline_valid", 'push_tokens = [{name = "ci", token = "secret"}]\n', True, True),
            ("non_string_token_int", '[git]\npush_tokens = [{name = "ci", token = 123}]\n', False, False),
            ("non_string_name_int", '[git]\npush_tokens = [{name = 123, token = "secret"}]\n', False, False),
            ("non_string_token_bool", '[git]\npush_tokens = [{name = "ci", token = true}]\n', False, False),
            ("aot_non_string_token", '[[git.push_tokens]]\nname = "ci"\ntoken = 123\n', False, False),
            (
                "aot_missing_second_token",
                '[[git.push_tokens]]\nname = "ci"\ntoken = "secret"\n[[git.push_tokens]]\nname = "missing"\n',
                False,
                False,
            ),
            ("aot_duplicate_key", '[[git.push_tokens]]\nname = "ci"\nname = "ci2"\ntoken = "secret"\n', False, False),
            ("inline_duplicate_key", '[git]\npush_tokens = [{name = "ci", name = "ci2", token = "secret"}]\n', False, False),
            ("empty_list", '[git]\npush_tokens = []\n', False, False),
            ("absent_push_tokens", '[git]\npush_auth = "token"\n', False, False),
            (
                "example_only",
                "example = '''\n[[git.push_tokens]]\nname = \"ci\"\ntoken = \"fixture\"\n[other]\n'''\n",
                False,
                False,
            ),
            (
                "example_then_valid",
                "example = \"\"\"\n[[git.push_tokens]]\nname = \"fake\"\n[other]\n\"\"\"\n[[git.push_tokens]]\nname = \"ci\"\ntoken = \"secret\"\n",
                False,
                True,
            ),
            (
                "aot_multiline_token",
                "[[git.push_tokens]]\nname = \"ci\"\ntoken = '''\nsecret\n'''\n",
                False,
                True,
            ),
            (
                "unterminated_multiline_invalid",
                "example = '''\n[[git.push_tokens]]\nname = \"ci\"\ntoken = \"secret\"\n",
                False,
                False,
            ),
            ("quoted_keys", '[[git.push_tokens]]\n"name" = "ci"\n"token" = "fixture"\n', False, True),
            ("single_quoted_keys", "[[git.push_tokens]]\n'name' = 'ci'\n'token' = 'fixture'\n", False, True),
            ("mixed_bare_quoted_dup_key", '[[git.push_tokens]]\nname = "ci"\n"name" = "ci2"\ntoken = "fixture"\n', False, False),
            ("mixed_quoted_bare_dup_key", '[[git.push_tokens]]\n"name" = "ci"\nname = "ci2"\ntoken = "fixture"\n', False, False),
            ("mixed_single_quoted_bare_dup_key", "[[git.push_tokens]]\n'token' = 'a'\ntoken = 'b'\nname = 'ci'\n", False, False),
            ("quoted_aot", '[[git."push_tokens"]]\nname = "ci"\ntoken = "fixture"\n', False, True),
            ("quoted_spaced_aot", '[[ git . "push_tokens" ]]\nname = "ci"\ntoken = "fixture"\n', False, True),
            ("single_quoted_aot", "[[ 'git' . 'push_tokens' ]]\nname = 'ci'\ntoken = 'fixture'\n", False, True),
            ("quoted_dotted_table_and_key", '["git"]\n"push_tokens" = [{name = "ci", token = "fixture"}]\n', False, True),
            ("quoted_spaced_dotted_inline", 'git . "push_tokens" = [{name = "ci", token = "fixture"}]\n', False, True),
            ("quoted_single_key_not_dotted_aot", '[["git.push_tokens"]]\nname = "ci"\ntoken = "fixture"\n', False, False),
            ("inline_git", 'git = { push_tokens = [{ name = "ci", token = "fixture" }] }\n', False, True),
            ("inline_git_with_extra_key", 'git = { push_auth = "token", push_tokens = [{ name = "ci", token = "fixture" }] }\n', False, True),
            ("inline_git_dup_key", 'git = { push_tokens = [{ name = "ci", name = "cd", token = "fixture" }] }\n', False, False),
            ("inline_git_non_list_push_tokens", 'git = { push_tokens = "bad" }\n', False, False),
            ("inline_git_absent_push_tokens", 'git = { push_auth = "token" }\n', False, False),
            ("inline_git_conflict_aot", 'git = { push_tokens = [{ name = "ci", token = "fixture" }] }\n[[git.push_tokens]]\nname = "cd"\ntoken = "b"\n', False, False),
            ("inline_git_conflict_section", '[git]\npush_auth = "token"\ngit = { push_tokens = [{ name = "ci", token = "fixture" }] }\n', False, False),
            ("git_is_array", '[[git]]\n[[git.push_tokens]]\nname = "ci"\ntoken = "fixture"\n', False, False),
            ("git_is_array_inline", '[[git]]\npush_tokens = [{ name = "ci", token = "fixture" }]\n', False, False),
            ("git_inline_array", 'git = [{ push_tokens = [{ name = "ci", token = "fixture" }] }]\n', False, False),
            ("table_then_array", '[git.push_tokens]\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, False),
            ("array_then_table", '[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n[git.push_tokens]\nname="x"\n', False, False),
            ("aot_then_git_array", '[[git.push_tokens]]\nname = "ci"\ntoken = "s"\n[[git]]\nx = 1\n', False, False),
            ("git_inline_arr_then_aot", 'git = [1]\n[[git.push_tokens]]\nname = "ci"\ntoken = "s"\n', False, False),
            ("broken_git_assignment", '[git]\npush_auth =\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, False),
            ("stray_non_assignment", '[git]\nnot_an_assignment\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, False),
            ("broken_other_assignment", '[other]\nbroken =\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, False),
            ("stray_other_non_assignment", '[other]\nstray_line\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, False),
            ("aot_before_git_section", '[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n[git]\npush_auth="token"\n', False, True),
            ("other_section_dates_and_trailing_comma", '[oauth]\nallowed_cors_origins = [\n  "http://localhost:3000",\n]\ncreated = 2026-12-26T01:15:06Z\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, True),
            ("other_section_space_datetime", '[oauth]\ncreated = 2026-12-26 01:15:06\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, True),
            ("other_section_local_time", '[oauth]\nrun_at = 01:15:06\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, True),
            ("other_section_inf_nan", '[other]\na = inf\nb = -inf\nc = nan\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, True),
            ("non_ascii_digit_datetime", '[oauth]\ncreated = \u0662026-12-26T01:15:06Z\n[[git.push_tokens]]\nname="ci"\ntoken="fixture"\n', False, False),
            ("codex_json_only_slash_escape", '[[git.push_tokens]]\nname = "ci"\ntoken = "sample\\/text"\n', False, False),
            ("codex_toml_big_u_escape", '[[git.push_tokens]]\nname = "ci"\ntoken = "sample\\U00000041"\n', False, True),
            ("u2028_inside_basic_string", '[git]\npush_auth = "token"\n[[git.push_tokens]]\nname = "build\u2028team"\ntoken = "fixture"\n', False, True),
            ("u2028_inside_literal_string", "[git]\npush_auth = 'token'\n[[git.push_tokens]]\nname = 'build\u2028team'\ntoken = 'fixture'\n", False, True),
            ("u2028_inside_multiline_string", '[[git.push_tokens]]\nname = """build\u2028team"""\ntoken = "fixture"\n', False, True),
        )
        git_field_cases = (
            (
                "table_all_fields",
                '[monorepo]\npush_policy = "trunk"\n[git]\npush_auth = "token"\nanonymous_access = false\nssh_receive_pack = false\n',
                "trunk",
                {"push_auth": "token", "anonymous_access": "false", "ssh_receive_pack": "false"},
            ),
            (
                "dotted_keys",
                'monorepo.push_policy = "review"\ngit.push_auth = "token"\ngit.anonymous_access = false\ngit.ssh_receive_pack = true\n',
                "review",
                {"push_auth": "token", "anonymous_access": "false", "ssh_receive_pack": "true"},
            ),
            (
                "inline_git_fields",
                'monorepo = { push_policy = "trunk" }\ngit = { push_auth = "none", anonymous_access = false, ssh_receive_pack = false }\n',
                "trunk",
                {"push_auth": "none", "anonymous_access": "false", "ssh_receive_pack": "false"},
            ),
            (
                "git_subtable_ignored",
                '[git]\npush_auth = "token"\n[git.sub]\npush_auth = "none"\nanonymous_access = false\n',
                "",
                {"push_auth": "token", "anonymous_access": "", "ssh_receive_pack": ""},
            ),
            (
                "git_aot_ignored",
                '[[git]]\npush_auth = "token"\nanonymous_access = false\nssh_receive_pack = true\n',
                "",
                {"push_auth": "", "anonymous_access": "", "ssh_receive_pack": ""},
            ),
            (
                "invalid_toml_returns_none",
                '[git]\npush_auth =\n',
                None,
                None,
            ),
        )
        oci_field_cases = (
            (
                "oci_table_booleans",
                '[oci]\nenabled = true\naccept_user_tokens = false\n',
                {"enabled": "true", "accept_user_tokens": "false"},
            ),
            (
                "oci_dotted_keys",
                'oci.enabled = false\noci.accept_user_tokens = true\n',
                {"enabled": "false", "accept_user_tokens": "true"},
            ),
            (
                "oci_inline_table",
                'oci = { enabled = false, accept_user_tokens = true }\n',
                {"enabled": "false", "accept_user_tokens": "true"},
            ),
            (
                "oci_subtable_ignored",
                '[oci]\naccept_user_tokens = true\n[oci.sub]\nenabled = true\n',
                {"enabled": "", "accept_user_tokens": "true"},
            ),
            (
                "oci_aot_ignored",
                '[[oci]]\nenabled = false\naccept_user_tokens = true\n',
                {"enabled": "", "accept_user_tokens": ""},
            ),
            (
                "oci_inline_array_ignored",
                'oci = [{ enabled = false, accept_user_tokens = true }]\n',
                {"enabled": "", "accept_user_tokens": ""},
            ),
            (
                "u2028_with_oci_and_git",
                'title = "build\u2028team"\n[git]\npush_auth = "token"\n[oci]\nenabled = false\naccept_user_tokens = true\n',
                {"enabled": "false", "accept_user_tokens": "true"},
            ),
            (
                "oci_invalid_toml_returns_none",
                '[oci]\nenabled =\n',
                None,
            ),
        )
        # Codex R80 P1-2: self-contained TOML fixtures mirroring mega2/config/config*.toml structures.
        embedded_cfg_fixtures = {
            "config.toml": (
                '# Local sample config for mega2.\n'
                'base_dir = "/tmp/.mono"\n\n'
                '[monorepo]\n'
                'import_dir = "/third-party"\n'
                'admin = ["mega2"]\n'
                'root_dirs = ["third-party", "project", "doc"]\n'
                'object_format = "sha1"\n'
                '# push_policy = "trunk"\n\n'
                '[pack]\n'
                'pack_decode_mem_size = "4G"\n'
                'pack_decode_disk_size = "20%"\n\n'
                '[cedar]\n'
                'enforcement = "off"\n\n'
                '[git]\n'
                'anonymous_access = true\n'
                'push_auth = "none"\n'
                'ssh_receive_pack = false\n'
                '# [[git.push_tokens]]\n'
                '# name = "team-foo"\n'
            ),
            "config-review.toml": (
                '# Review-morphology sample config for mega2.\n'
                'base_dir = "/tmp/.mono"\n\n'
                '[monorepo]\n'
                'import_dir = "/third-party"\n'
                'admin = ["mega2"]\n'
                'root_dirs = ["third-party", "project", "doc"]\n'
                'object_format = "sha1"\n'
                'push_policy = "review"\n\n'
                '[pack]\n'
                'pack_decode_mem_size = "4G"\n\n'
                '[cedar]\n'
                'enforcement = "off"\n\n'
                '# [git]\n'
                '# push_auth = "token"\n'
            ),
            "config-storage-only.toml": (
                '# Storage-only (trunk) sample configuration.\n'
                'base_dir = "/tmp/.mono"\n\n'
                '[monorepo]\n'
                'import_dir = "/third-party"\n'
                'admin = ["mega2"]\n'
                'root_dirs = ["third-party", "project", "doc"]\n'
                'object_format = "sha1"\n'
                'push_policy = "trunk"\n'
                'max_push_commits = 250\n\n'
                '[cedar]\n'
                'enforcement = "off"\n\n'
                '[git]\n'
                'anonymous_access = true\n'
                'push_auth = "token"\n'
                'ssh_receive_pack = false\n\n'
                '[[git.push_tokens]]\n'
                'name = "agent-ci"\n'
                'token = "${file:/run/secrets/mega2-push-token}"\n\n'
                '[oci]\n'
                'enabled = true\n'
            ),
            "config-storage-only.none.toml": (
                '# Storage-only (trunk, push_auth=none) sample configuration.\n'
                'base_dir = "/tmp/.mono"\n\n'
                '[monorepo]\n'
                'import_dir = "/third-party"\n'
                'admin = ["mega2"]\n'
                'root_dirs = ["third-party", "project", "doc"]\n'
                'object_format = "sha1"\n'
                'push_policy = "trunk"\n'
                'max_push_commits = 250\n\n'
                '[cedar]\n'
                'enforcement = "off"\n\n'
                '[git]\n'
                'anonymous_access = true\n'
                'push_auth = "none"\n'
                'ssh_receive_pack = false\n'
            ),
        }
        with tempfile.TemporaryDirectory() as mod_tmp:
            cfg_fixture_dir = Path(mod_tmp) / "cfg_fixtures"
            cfg_fixture_dir.mkdir()
            for cfg_name, cfg_body in embedded_cfg_fixtures.items():
                (cfg_fixture_dir / cfg_name).write_text(cfg_body, encoding="utf-8")
            cfg_files = sorted(cfg_fixture_dir.glob("config*.toml"))
            self.assertEqual(len(cfg_files), 4, cfg_files)
            raw_cfgs_req = [[cp.name, cp.read_text(encoding="utf-8")] for cp in cfg_files]
            req_json = json.dumps(
                {
                    "cases": [[lbl, txt, allow] for lbl, txt, allow, _ in cases],
                    "git_cases": [[lbl, txt] for lbl, txt, _, _ in git_field_cases],
                    "oci_cases": [[lbl, txt] for lbl, txt, _ in oci_field_cases],
                    "raw_cfgs": raw_cfgs_req,
                }
            )
            fb_script = Path(mod_tmp) / "toml_fb.py"
            fb_script.write_text(
                parser_src.replace("    import tomllib as _tomllib", "    _tomllib = None") + runner_tail,
                encoding="utf-8",
            )
            fb_proc = subprocess.run([sys.executable, "-B", str(fb_script)], input=req_json, capture_output=True, text=True, check=True)
            fb_res = json.loads(fb_proc.stdout)
            tl_res = None
            if real_tomllib is not None:
                tl_script = Path(mod_tmp) / "toml_tl.py"
                tl_script.write_text(parser_src + runner_tail, encoding="utf-8")
                tl_proc = subprocess.run([sys.executable, "-B", str(tl_script)], input=req_json, capture_output=True, text=True, check=True)
                tl_res = json.loads(tl_proc.stdout)

        for idx, (label, _toml_text, _allow_bare, expect_valid) in enumerate(cases):
            with self.subTest(toml_case=label):
                _lbl_f, fb_tokens, fb_valid = fb_res["cases"][idx]
                self.assertEqual(fb_valid, expect_valid, f"fallback mismatch for {label}: {fb_tokens!r}")
                if label == "codex_toml_big_u_escape":
                    self.assertEqual(fb_tokens[0]["token"], "sampleA")
                if tl_res is not None:
                    _lbl_t, tl_tokens, tl_valid = tl_res["cases"][idx]
                    self.assertEqual(fb_valid, tl_valid, f"parity mismatch for {label}: fb={fb_tokens!r} tl={tl_tokens!r}")
                    self.assertEqual(fb_tokens, tl_tokens, f"parsed structure mismatch for {label}")

        for idx, (label, _toml_text, exp_policy, exp_git) in enumerate(git_field_cases):
            with self.subTest(git_field_case=label):
                _lbl_f, fb_policy, fb_git = fb_res["git_cases"][idx]
                self.assertEqual(fb_policy, exp_policy, f"fallback policy mismatch for {label}")
                self.assertEqual(fb_git, exp_git, f"fallback git fields mismatch for {label}")
                if tl_res is not None:
                    _lbl_t, tl_policy, tl_git = tl_res["git_cases"][idx]
                    self.assertEqual(fb_policy, tl_policy, f"policy parity mismatch for {label}")
                    self.assertEqual(fb_git, tl_git, f"git fields parity mismatch for {label}")

        for idx, (cfg_name, _raw_cfg) in enumerate(raw_cfgs_req):
            with self.subTest(embedded_repo_config=cfg_name):
                _lbl_f, fb_policy, fb_git, fb_oci, fb_tokens = fb_res["raw_cfgs"][idx]
                self.assertIsNotNone(fb_policy, cfg_name)
                self.assertIsInstance(fb_git, dict, cfg_name)
                self.assertIsInstance(fb_oci, dict, cfg_name)
                if tl_res is not None:
                    _lbl_t, tl_policy, tl_git, tl_oci, tl_tokens = tl_res["raw_cfgs"][idx]
                    self.assertEqual(fb_policy, tl_policy)
                    self.assertEqual(fb_git, tl_git)
                    self.assertEqual(fb_oci, tl_oci)
                    self.assertEqual(fb_tokens, tl_tokens)
                if cfg_name == "config-storage-only.toml":
                    self.assertEqual(fb_policy, "trunk")
                    self.assertEqual(fb_git, {"push_auth": "token", "anonymous_access": "true", "ssh_receive_pack": "false"})
                    self.assertEqual(fb_oci, {"enabled": "true", "accept_user_tokens": ""})
                    self.assertTrue(bool(fb_tokens))
                elif cfg_name == "config-storage-only.none.toml":
                    self.assertEqual(fb_policy, "trunk")
                    self.assertEqual(fb_git, {"push_auth": "none", "anonymous_access": "true", "ssh_receive_pack": "false"})
                    self.assertIsNone(fb_tokens)
                elif cfg_name == "config-review.toml":
                    self.assertEqual(fb_policy, "review")
                    self.assertEqual(fb_git, {"push_auth": "", "anonymous_access": "", "ssh_receive_pack": ""})
                    self.assertIsNone(fb_tokens)
                elif cfg_name == "config.toml":
                    self.assertEqual(fb_policy, "")
                    self.assertEqual(fb_git, {"push_auth": "none", "anonymous_access": "true", "ssh_receive_pack": "false"})
                    self.assertIsNone(fb_tokens)

        for idx, (label, _toml_text, exp_oci) in enumerate(oci_field_cases):
            with self.subTest(oci_field_case=label):
                _lbl_f, fb_oci = fb_res["oci_cases"][idx]
                self.assertEqual(fb_oci, exp_oci, f"fallback oci fields mismatch for {label}")
                if tl_res is not None:
                    _lbl_t, tl_oci = tl_res["oci_cases"][idx]
                    self.assertEqual(fb_oci, tl_oci, f"oci fields parity mismatch for {label}")

    def test_dl44_guard_mounted_git_fields_precedence_and_project_root_binds(self):
        # Codex R79 P1 & P2 regressions under both native tomllib and fallback TOML parser.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

            no_tomllib_bin = root / "no-tomllib-bin"
            no_tomllib_bin.mkdir(mode=0o700)
            no_tomllib_py_helper = no_tomllib_bin / "shim.py"
            no_tomllib_py_helper.write_text(
                "import os, sys\n"
                f"REAL_PY = {sys.executable!r}\n"
                "args = sys.argv[1:]\n"
                "if '-' in args:\n"
                "    idx = args.index('-')\n"
                "    code = sys.stdin.read()\n"
                "    sys.modules['tomllib'] = None\n"
                "    sys.argv = args[idx:]\n"
                "    exec(compile(code, '<stdin>', 'exec'), {'__name__': '__main__'})\n"
                "else:\n"
                "    os.execv(REAL_PY, [REAL_PY] + args)\n",
                encoding="utf-8",
            )
            no_tomllib_shim = no_tomllib_bin / "python3"
            no_tomllib_shim.write_text(
                f"#!/bin/sh\nexec {sys.executable!r} -I -B {str(no_tomllib_py_helper)!r} \"$@\"\n",
                encoding="utf-8",
            )
            no_tomllib_shim.chmod(0o700)
            fallback_env = dict(env, PATH=f"{no_tomllib_bin}:{env.get('PATH', os.environ.get('PATH', ''))}")

            def run_guard(var_prefix, compose_paths, state_path=None, run_env=env):
                if state_path is not None:
                    cmd_tail = ' "$2" "$3"' + "".join(f' "${{{i}}}"' for i in range(4, 3 + len(compose_paths)))
                    argv = ["bash", "-c", f'source "$1"; {var_prefix} dl08_cedar_install_guard{cmd_tail}', "bash", str(DEPLOY), str(compose_paths[0]), str(state_path), *(str(p) for p in compose_paths[1:])]
                else:
                    cmd_tail = "".join(f' "${{{i}}}"' for i in range(2, 2 + len(compose_paths)))
                    argv = ["bash", "-c", f'source "$1"; {var_prefix} dl08_cedar_install_guard{cmd_tail}', "bash", str(DEPLOY), *(str(p) for p in compose_paths)]
                return subprocess.run(argv, env=run_env, capture_output=True, text=True, timeout=60)

            def assert_git_conflict(proc):
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                json_lines = [ln for ln in proc.stderr.splitlines() if ln.strip().startswith("{")]
                self.assertTrue(json_lines, proc.stderr)
                err_doc = json.loads(json_lines[0])["error"]
                self.assertEqual(err_doc["code"], "GIT_PUSH_AUTH_CONFLICT")
                self.assertEqual(err_doc["key"], "git.push_auth")

            # (a) Codex exact P1: megaui + local + review + mounted [git] push_auth = "token" -> GIT_PUSH_AUTH_CONFLICT.
            p1_dir = root / "p1-review-token"
            p1_dir.mkdir(mode=0o700)
            p1_toml = p1_dir / "custom.toml"
            p1_toml.write_text('[git]\npush_auth = "token"\n', encoding="utf-8")
            p1_state = p1_dir / "state.json"
            p1_state.write_text('{"values":{"deployment.mode":"megaui","access.scope":"local"}}', encoding="utf-8")
            p1_final = p1_dir / "final.json"
            p1_final.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/opt/custom.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(p1_toml), "target": "/opt/custom.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                with self.subTest(p1_review_token=parser_label):
                    assert_git_conflict(run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env))

            # Codex R80 P1: literal U+2028 inside a quoted TOML string must not split lines in fallback parser.
            p1_toml.write_text(
                '[git]\npush_auth = "token"\n[[git.push_tokens]]\nname = "build\u2028team"\ntoken = "fixture"\n',
                encoding="utf-8",
            )
            for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                with self.subTest(p1_u2028_repro=parser_label):
                    assert_git_conflict(run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env))

            # Codex R80 P1: malformed or unreadable mounted TOML must fail closed with structured JSON error
            # (distinct from validly parsed TOML with absent settings).
            def assert_invalid_mounted_config(proc, expected_code):
                self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                json_lines = [ln for ln in proc.stderr.splitlines() if ln.strip().startswith("{")]
                self.assertTrue(json_lines, proc.stderr)
                err_doc = json.loads(json_lines[0])["error"]
                self.assertEqual(err_doc["code"], expected_code)
                self.assertEqual(err_doc["key"], "mega.config")
                self.assertTrue(err_doc["message"])

            p1_toml.write_text('[git]\npush_auth =\n', encoding="utf-8")
            for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                with self.subTest(p1_malformed_toml=parser_label):
                    assert_invalid_mounted_config(
                        run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env),
                        "INVALID_CONFIG",
                    )

            p1_toml.write_bytes(b"\xff\xfe[git]\n")
            assert_invalid_mounted_config(
                run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, env),
                "CONFIG_READ_FAILED",
            )

            p1_toml.write_text('[git]\npush_auth = "token"\n', encoding="utf-8")
            p1_toml.chmod(0o000)
            try:
                assert_invalid_mounted_config(
                    run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, env),
                    "CONFIG_READ_FAILED",
                )
            finally:
                p1_toml.chmod(0o600)

            # Codex R80 P2: mounted [oci] booleans with explicit Compose env taking precedence.
            p2_oci_orig = p1_final.read_text(encoding="utf-8")
            try:
                p1_toml.write_text('[oci]\naccept_user_tokens = true\n', encoding="utf-8")
                doc_oci_bad = json.loads(p2_oci_orig)
                doc_oci_bad["services"]["mega2"]["environment"]["MEGA_OCI__ENABLED"] = "false"
                p1_final.write_text(json.dumps(doc_oci_bad), encoding="utf-8")
                for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                    with self.subTest(p2_oci_conflict=parser_label):
                        proc = run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env)
                        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        json_lines = [ln for ln in proc.stderr.splitlines() if ln.strip().startswith("{")]
                        self.assertTrue(json_lines, proc.stderr)
                        err_doc = json.loads(json_lines[0])["error"]
                        self.assertEqual(err_doc["code"], "OCI_FLAG_CONFLICT")
                        self.assertEqual(err_doc["key"], "oci.accept_user_tokens")

                # Passing control: explicit MEGA_OCI__ACCEPT_USER_TOKENS="false" overrides mounted true.
                doc_oci_ok = json.loads(p2_oci_orig)
                doc_oci_ok["services"]["mega2"]["environment"]["MEGA_OCI__ENABLED"] = "false"
                doc_oci_ok["services"]["mega2"]["environment"]["MEGA_OCI__ACCEPT_USER_TOKENS"] = "false"
                p1_final.write_text(json.dumps(doc_oci_ok), encoding="utf-8")
                for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                    with self.subTest(p2_oci_env_override_false=parser_label):
                        proc = run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env)
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

                # Additional passing controls: mounted [oci] enabled = true + accept_user_tokens = true
                # (with MEGA_OCI__ENABLED omitted), and explicit MEGA_OCI__ENABLED = "true" over mounted false.
                p1_final.write_text(p2_oci_orig, encoding="utf-8")
                p1_toml.write_text('[oci]\nenabled = true\naccept_user_tokens = true\n', encoding="utf-8")
                for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                    with self.subTest(p2_oci_mounted_enabled_true=parser_label):
                        proc = run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env)
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

                for label, toml_body in (
                    ("dotted", "oci.enabled = false\noci.accept_user_tokens = true\n"),
                    ("inline", "oci = { enabled = false, accept_user_tokens = true }\n"),
                ):
                    p1_toml.write_text(toml_body, encoding="utf-8")
                    p1_final.write_text(p2_oci_orig, encoding="utf-8")
                    for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                        with self.subTest(p2_oci_toml_form_conflict=label, parser=parser_label):
                            proc = run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env)
                            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                            self.assertIn("OCI_FLAG_CONFLICT", proc.stderr)

                    doc_oci_enable = json.loads(p2_oci_orig)
                    doc_oci_enable["services"]["mega2"]["environment"]["MEGA_OCI__ENABLED"] = "true"
                    p1_final.write_text(json.dumps(doc_oci_enable), encoding="utf-8")
                    for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                        with self.subTest(p2_oci_env_enable_override=label, parser=parser_label):
                            proc = run_guard("DL_MODE=megaui DL_ACCESS=local", [p1_final], p1_state, run_env)
                            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            finally:
                p1_final.write_text(p2_oci_orig, encoding="utf-8")
                p1_toml.write_text('[git]\npush_auth = "token"\n', encoding="utf-8")

            # (c) storage-only + trunk + mounted push_auth = "token" with no tokens -> GIT_PUSH_AUTH_CONFLICT
            # (must NOT infer push_auth="none" from storage-only state).
            c_dir = root / "p1-sto-token-unprovisioned"
            c_dir.mkdir(mode=0o700)
            c_toml = c_dir / "custom.toml"
            c_toml.write_text('[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\n', encoding="utf-8")
            c_state = c_dir / "state.json"
            c_state.write_text('{"values":{"deployment.mode":"storage-only","access.scope":"local"}}', encoding="utf-8")
            c_final = c_dir / "final.json"
            c_final.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/opt/custom.toml",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(c_toml), "target": "/opt/custom.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                with self.subTest(p1_sto_token_no_tokens=parser_label):
                    assert_git_conflict(run_guard("DL_MODE=storage DL_ACCESS=local", [c_final], c_state, run_env))

            # (b) Explicit env override beats mounted TOML fields.
            b_env_none = c_dir / "override-none.json"
            b_env_none.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/opt/custom.toml",
                                    "MEGA_GIT__PUSH_AUTH": "none",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(c_toml), "target": "/opt/custom.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            b_toml_bad_flags = c_dir / "custom-bad-flags.toml"
            b_toml_bad_flags.write_text(
                '[monorepo]\npush_policy = "trunk"\n\n'
                '[git]\npush_auth = "none"\nanonymous_access = false\nssh_receive_pack = true\n\n'
                '[[git.push_tokens]]\nname = "ci"\ntoken = "secret"\n',
                encoding="utf-8",
            )
            b_env_override_all = c_dir / "override-all.json"
            b_env_override_all.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/opt/custom.toml",
                                    "MEGA_GIT__PUSH_AUTH": "token",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(b_toml_bad_flags), "target": "/opt/custom.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            b_env_override_anon = c_dir / "override-anon.json"
            b_env_override_anon.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/opt/custom.toml",
                                    "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(b_toml_bad_flags), "target": "/opt/custom.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            for label, cfg_json in (
                ("env_push_auth_none_overrides_toml_token", b_env_none),
                ("env_token_and_ssh_false_override_toml", b_env_override_all),
                ("env_anon_true_overrides_toml_anon_false", b_env_override_anon),
            ):
                for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                    with self.subTest(env_override=label, parser=parser_label):
                        proc = run_guard("DL_MODE=storage DL_ACCESS=local", [cfg_json], c_state, run_env)
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # (d) Mounted anonymous_access = false / ssh_receive_pack = false / ssh_receive_pack = true without env overrides.
            d_none_anon_false = c_dir / "none-anon-false.toml"
            d_none_anon_false.write_text(
                '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "none"\nanonymous_access = false\nssh_receive_pack = false\n',
                encoding="utf-8",
            )
            d_token_ssh_true = c_dir / "token-ssh-true.toml"
            d_token_ssh_true.write_text(
                '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\nanonymous_access = true\nssh_receive_pack = true\n\n'
                '[[git.push_tokens]]\nname = "ci"\ntoken = "secret"\n',
                encoding="utf-8",
            )
            d_token_both_false_ok = c_dir / "token-both-false-ok.toml"
            d_token_both_false_ok.write_text(
                '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\nanonymous_access = false\nssh_receive_pack = false\n\n'
                '[[git.push_tokens]]\nname = "ci"\ntoken = "secret"\n',
                encoding="utf-8",
            )
            for label, toml_path, expect_ok in (
                ("none_anon_false_refused", d_none_anon_false, False),
                ("token_ssh_receive_pack_true_refused", d_token_ssh_true, False),
                ("token_anon_false_ssh_false_ok", d_token_both_false_ok, True),
            ):
                d_json = c_dir / f"{label}.json"
                d_json.write_text(
                    json.dumps(
                        {
                            "services": {
                                "mega2": {
                                    "environment": {"MEGA_CONFIG": "/opt/custom.toml"},
                                    "volumes": [
                                        {"type": "bind", "source": str(toml_path), "target": "/opt/custom.toml"}
                                    ],
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                    with self.subTest(mounted_git_flags=label, parser=parser_label):
                        proc = run_guard("DL_MODE=storage DL_ACCESS=local", [d_json], c_state, run_env)
                        if expect_ok:
                            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        else:
                            assert_git_conflict(proc)

            # (e) Self-contained end-to-end guard check mounting deterministic config*.toml fixtures.
            embedded_cfg_dir = c_dir / "embedded-mega2-config"
            embedded_cfg_dir.mkdir(mode=0o700)
            embedded_cfg_fixtures = {
                "config-storage-only.toml": (
                    '[monorepo]\npush_policy = "trunk"\n\n'
                    '[cedar]\nenforcement = "off"\n\n'
                    '[git]\nanonymous_access = true\npush_auth = "token"\nssh_receive_pack = false\n\n'
                    '[[git.push_tokens]]\nname = "agent-ci"\ntoken = "${file:/run/secrets/mega2-push-token}"\n'
                ),
                "config-storage-only.none.toml": (
                    '[monorepo]\npush_policy = "trunk"\n\n'
                    '[cedar]\nenforcement = "off"\n\n'
                    '[git]\nanonymous_access = true\npush_auth = "none"\nssh_receive_pack = false\n'
                ),
                "config-review.toml": (
                    '[monorepo]\npush_policy = "review"\n\n'
                    '[cedar]\nenforcement = "off"\n'
                ),
                "config.toml": (
                    '[monorepo]\n# push_policy = "trunk"\n\n'
                    '[cedar]\nenforcement = "off"\n\n'
                    '[git]\nanonymous_access = true\npush_auth = "none"\nssh_receive_pack = false\n'
                ),
            }
            for cfg_name, cfg_body in embedded_cfg_fixtures.items():
                (embedded_cfg_dir / cfg_name).write_text(cfg_body, encoding="utf-8")
            for cfg_name, mode_val in (
                ("config-storage-only.toml", "storage"),
                ("config-storage-only.none.toml", "storage"),
                ("config-review.toml", "megaui"),
                ("config.toml", "storage"),
            ):
                cfg_file = embedded_cfg_dir / cfg_name
                self.assertTrue(cfg_file.is_file(), cfg_file)
                ro_json = c_dir / f"ro-{cfg_name}.json"
                ro_json.write_text(
                    json.dumps(
                        {
                            "services": {
                                "mega2": {
                                    "environment": {"MEGA_CONFIG": "/opt/repo-config.toml"},
                                    "volumes": [
                                        {"type": "bind", "source": str(cfg_file), "target": "/opt/repo-config.toml"}
                                    ],
                                }
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                for parser_label, run_env in (("native_tomllib", env), ("fallback_parser", fallback_env)):
                    with self.subTest(embedded_cfg_guard=cfg_name, parser=parser_label):
                        proc = run_guard(f"DL_MODE={mode_val} DL_ACCESS=local", [ro_json], None, run_env)
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # Codex R79 P2: single Compose project root (COMPOSE_DIR, falling back to first Compose file's dir)
            # resolves relative bind sources uniformly across all compose/overlay layers while keeping most-specific mount.
            p2_dir = root / "p2-project-root"
            proj_dir = p2_dir / "project"
            extra_dir = p2_dir / "extra"
            other_dir = p2_dir / "other"
            proj_dir.mkdir(parents=True, mode=0o700)
            extra_dir.mkdir(mode=0o700)
            other_dir.mkdir(mode=0o700)
            (proj_dir / "custom.toml").write_text(
                '[[git.push_tokens]]\nname = "example"\ntoken = "fictional"\n',
                encoding="utf-8",
            )
            (proj_dir / "base.json").write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/opt/custom.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                    "MEGA_GIT__PUSH_AUTH": "token",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            (extra_dir / "overlay.json").write_text(
                json.dumps({"services": {"mega2": {"volumes": ["./custom.toml:/opt/custom.toml:ro"]}}}),
                encoding="utf-8",
            )
            p2_state = p2_dir / "state.json"
            p2_state.write_text('{"values":{"deployment.mode":"storage-only","access.scope":"local"}}', encoding="utf-8")

            # Valid: project/custom.toml exists, with explicit COMPOSE_DIR=project and with unset COMPOSE_DIR fallback.
            for dir_prefix in (f'COMPOSE_DIR="{proj_dir}"', "unset COMPOSE_DIR"):
                with self.subTest(p2_valid=dir_prefix):
                    proc = run_guard(f"{dir_prefix}; DL_MODE=storage DL_ACCESS=local", [proj_dir / "base.json", extra_dir / "overlay.json"], p2_state, env)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # Explicit COMPOSE_DIR overrides first compose file's directory when both differ.
            (other_dir / "other-custom.toml").write_text(
                '[[git.push_tokens]]\nname = "other"\ntoken = "fictional"\n',
                encoding="utf-8",
            )
            (extra_dir / "overlay-other.json").write_text(
                json.dumps({"services": {"mega2": {"volumes": ["./other-custom.toml:/opt/custom.toml:ro"]}}}),
                encoding="utf-8",
            )
            other_ok = run_guard(
                f'COMPOSE_DIR="{other_dir}"; DL_MODE=storage DL_ACCESS=local',
                [proj_dir / "base.json", extra_dir / "overlay-other.json"],
                p2_state,
                env,
            )
            self.assertEqual(other_ok.returncode, 0, other_ok.stdout + other_ok.stderr)

            # Reverse layout: extra/custom.toml instead of project/custom.toml -> refuses with GIT_PUSH_AUTH_CONFLICT.
            (proj_dir / "custom.toml").unlink()
            (extra_dir / "custom.toml").write_text(
                '[[git.push_tokens]]\nname = "example"\ntoken = "fictional"\n',
                encoding="utf-8",
            )
            for dir_prefix in (f'COMPOSE_DIR="{proj_dir}"', "unset COMPOSE_DIR"):
                with self.subTest(p2_reverse=dir_prefix):
                    assert_git_conflict(
                        run_guard(f"{dir_prefix}; DL_MODE=storage DL_ACCESS=local", [proj_dir / "base.json", extra_dir / "overlay.json"], p2_state, env)
                    )

            # Most-specific mount selection across layers under COMPOSE_DIR.
            (proj_dir / "cfg" / "sub").mkdir(parents=True, mode=0o700)
            (proj_dir / "cfg" / "sub" / "custom.toml").write_text(
                '[[git.push_tokens]]\nname = "dir"\ntoken = "fictional"\n',
                encoding="utf-8",
            )
            (proj_dir / "empty.toml").write_text('[git]\npush_auth = "token"\n', encoding="utf-8")
            (proj_dir / "base-dir.json").write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/opt/cfg/sub/custom.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "trunk",
                                    "MEGA_GIT__PUSH_AUTH": "token",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                },
                                "volumes": ["./cfg:/opt/cfg:ro"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            (extra_dir / "overlay-specific-bad.json").write_text(
                json.dumps({"services": {"mega2": {"volumes": ["./empty.toml:/opt/cfg/sub/custom.toml:ro"]}}}),
                encoding="utf-8",
            )
            assert_git_conflict(
                run_guard(
                    f'COMPOSE_DIR="{proj_dir}"; DL_MODE=storage DL_ACCESS=local',
                    [proj_dir / "base-dir.json", extra_dir / "overlay-specific-bad.json"],
                    p2_state,
                    env,
                )
            )
            (extra_dir / "overlay-specific-good.json").write_text(
                json.dumps({"services": {"mega2": {"volumes": ["./valid-leaf.toml:/opt/cfg/sub/custom.toml:ro"]}}}),
                encoding="utf-8",
            )
            (proj_dir / "valid-leaf.toml").write_text(
                '[[git.push_tokens]]\nname = "leaf"\ntoken = "fictional"\n',
                encoding="utf-8",
            )
            (proj_dir / "cfg" / "sub" / "custom.toml").write_text('[git]\npush_auth = "token"\n', encoding="utf-8")
            spec_ok = run_guard(
                f'COMPOSE_DIR="{proj_dir}"; DL_MODE=storage DL_ACCESS=local',
                [proj_dir / "base-dir.json", extra_dir / "overlay-specific-good.json"],
                p2_state,
                env,
            )
            self.assertEqual(spec_ok.returncode, 0, spec_ok.stdout + spec_ok.stderr)

    def test_dl44_guard_builtin_config_bind_mounts_and_size_cap(self):
        # Codex R80 P1-1 & Claude R79 P2-2: direct file binds and directory binds covering
        # built-in container config paths (/etc/mega2/config-review.toml, /etc/mega2/config.toml,
        # /etc/mega2/config-storage-only.toml) or unset MEGA_CONFIG mode defaults must resolve
        # before applying built-in defaults, with explicit env overrides winning and >1 MiB failing closed.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

            def run_guard(var_prefix, target_json):
                return subprocess.run(
                    ["bash", "-c", f'source "$1"; {var_prefix} dl08_cedar_install_guard "$2"', "bash", str(DEPLOY), str(target_json)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )

            # 1) Codex exact P1-1 reproduction: direct bind replacement at /etc/mega2/config-review.toml
            # with [git]\npush_auth = "none"\n -> nonzero exit + GIT_PUSH_AUTH_CONFLICT.
            repl_review_none = root / "replacement-review-none.toml"
            repl_review_none.write_text('[git]\npush_auth = "none"\n', encoding="utf-8")
            codex_repro_json = root / "codex-repro.json"
            codex_repro_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/config-review.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                    "MEGA_CEDAR__ENFORCEMENT": "off",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(repl_review_none), "target": "/etc/mega2/config-review.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            repro_proc = run_guard("DL_MODE=megaui DL_ACCESS=local", codex_repro_json)
            self.assertNotEqual(repro_proc.returncode, 0, repro_proc.stdout + repro_proc.stderr)
            repro_lines = [ln for ln in repro_proc.stderr.splitlines() if ln.strip().startswith("{")]
            self.assertTrue(repro_lines, repro_proc.stderr)
            self.assertEqual(json.loads(repro_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # 2) Direct file bind and directory bind (/etc/mega2) at /etc/mega2/config-review.toml,
            # /etc/mega2/config.toml, /etc/mega2/config-storage-only.toml, and unset MEGA_CONFIG.
            etc_dir = root / "etc-mega2"
            etc_dir.mkdir(mode=0o700)
            (etc_dir / "config-review.toml").write_text('[git]\npush_auth = "none"\n', encoding="utf-8")
            (etc_dir / "config.toml").write_text('[monorepo]\npush_policy = "review"\n', encoding="utf-8")
            (etc_dir / "config-storage-only.toml").write_text('[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\n', encoding="utf-8")

            # 2a) Directory bind /etc/mega2 with unset MEGA_CONFIG in DL_MODE=megaui resolves /etc/mega2/config-review.toml -> conflict.
            dir_review_unset_json = root / "dir-review-unset.json"
            dir_review_unset_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"},
                                "volumes": [{"type": "bind", "source": str(etc_dir), "target": "/etc/mega2"}],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            dir_rev_bad = run_guard("DL_MODE=megaui DL_ACCESS=local", dir_review_unset_json)
            self.assertNotEqual(dir_rev_bad.returncode, 0)
            dir_rev_lines = [ln for ln in dir_rev_bad.stderr.splitlines() if ln.strip().startswith("{")]
            self.assertTrue(dir_rev_lines, dir_rev_bad.stderr)
            self.assertEqual(json.loads(dir_rev_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # 2b) Direct file bind and directory bind replacing /etc/mega2/config.toml with review (no push_auth) -> OK.
            for bind_label, vol_entry in (
                ("direct_file_bind", {"type": "bind", "source": str(etc_dir / "config.toml"), "target": "/etc/mega2/config.toml"}),
                ("dir_bind", {"type": "bind", "source": str(etc_dir), "target": "/etc/mega2"}),
            ):
                with self.subTest(mounted_config_toml_review=bind_label):
                    cfg_json = root / f"cfg-review-{bind_label}.json"
                    cfg_json.write_text(
                        json.dumps(
                            {
                                "services": {
                                    "mega2": {
                                        "environment": {
                                            "MEGA_CONFIG": "/etc/mega2/config.toml",
                                            "MEGA_CEDAR__ENFORCEMENT": "off",
                                        },
                                        "volumes": [vol_entry],
                                    }
                                }
                            }
                        ),
                        encoding="utf-8",
                    )
                    ok_proc = run_guard("DL_MODE=megaui DL_ACCESS=local", cfg_json)
                    self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)

            # 2c) Directory bind replacing /etc/mega2/config.toml with unset MEGA_CONFIG in DL_MODE=storage:
            # mounted config.toml sets token+push_tokens -> OK; without push_tokens -> conflict (must NOT infer none).
            sto_dir_ok = root / "sto-dir-ok"
            sto_dir_ok.mkdir(mode=0o700)
            (sto_dir_ok / "config.toml").write_text(
                '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\nssh_receive_pack = false\n\n'
                '[[git.push_tokens]]\nname = "ci"\ntoken = "secret"\n',
                encoding="utf-8",
            )
            sto_dir_ok_json = root / "sto-dir-ok.json"
            sto_dir_ok_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"},
                                "volumes": [{"type": "bind", "source": str(sto_dir_ok), "target": "/etc/mega2"}],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            sto_ok_proc = run_guard("DL_MODE=storage DL_ACCESS=local", sto_dir_ok_json)
            self.assertEqual(sto_ok_proc.returncode, 0, sto_ok_proc.stdout + sto_ok_proc.stderr)

            sto_dir_bad = root / "sto-dir-bad"
            sto_dir_bad.mkdir(mode=0o700)
            (sto_dir_bad / "config.toml").write_text(
                '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\n',
                encoding="utf-8",
            )
            sto_dir_bad_json = root / "sto-dir-bad.json"
            sto_dir_bad_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"},
                                "volumes": [{"type": "bind", "source": str(sto_dir_bad), "target": "/etc/mega2"}],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            sto_bad_proc = run_guard("DL_MODE=storage DL_ACCESS=local", sto_dir_bad_json)
            self.assertNotEqual(sto_bad_proc.returncode, 0)
            sto_bad_lines = [ln for ln in sto_bad_proc.stderr.splitlines() if ln.strip().startswith("{")]
            self.assertTrue(sto_bad_lines, sto_bad_proc.stderr)
            self.assertEqual(json.loads(sto_bad_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # 2d) Built-in /etc/mega2/config-storage-only.toml mounted via directory bind without tokens -> conflict.
            cso_json = root / "cso-unprovisioned.json"
            cso_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/config-storage-only.toml",
                                    "MEGA_CEDAR__ENFORCEMENT": "off",
                                },
                                "volumes": [{"type": "bind", "source": str(etc_dir), "target": "/etc/mega2"}],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            cso_bad = run_guard("DL_MODE=storage DL_ACCESS=local", cso_json)
            self.assertNotEqual(cso_bad.returncode, 0)
            cso_lines = [ln for ln in cso_bad.stderr.splitlines() if ln.strip().startswith("{")]
            self.assertTrue(cso_lines, cso_bad.stderr)
            self.assertEqual(json.loads(cso_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # 3) Explicit env precedence vs mounted built-in file values.
            # 3a) Mounted /etc/mega2/config-review.toml sets trunk+none (valid without env override),
            #     but explicit MEGA_MONOREPO__PUSH_POLICY=review beats mounted file -> conflict.
            repl_trunk_none = root / "repl-trunk-none.toml"
            repl_trunk_none.write_text('[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "none"\n', encoding="utf-8")
            mounted_trunk_ok_json = root / "mounted-review-trunk-ok.json"
            mounted_trunk_ok_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/config-review.toml",
                                    "MEGA_CEDAR__ENFORCEMENT": "off",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(repl_trunk_none), "target": "/etc/mega2/config-review.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            mt_ok = run_guard("DL_MODE=megaui DL_ACCESS=local", mounted_trunk_ok_json)
            self.assertEqual(mt_ok.returncode, 0, mt_ok.stdout + mt_ok.stderr)

            env_beats_review_json = root / "env-beats-review.json"
            env_beats_review_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/config-review.toml",
                                    "MEGA_MONOREPO__PUSH_POLICY": "review",
                                    "MEGA_CEDAR__ENFORCEMENT": "off",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(repl_trunk_none), "target": "/etc/mega2/config-review.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            eb_bad = run_guard("DL_MODE=megaui DL_ACCESS=local", env_beats_review_json)
            self.assertNotEqual(eb_bad.returncode, 0)
            eb_lines = [ln for ln in eb_bad.stderr.splitlines() if ln.strip().startswith("{")]
            self.assertTrue(eb_lines, eb_bad.stderr)
            self.assertEqual(json.loads(eb_lines[0])["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # 3b) Mounted /etc/mega2/config.toml sets anonymous_access=false, ssh_receive_pack=true, push_auth=none,
            #     while explicit env overrides beat mounted values -> OK.
            bad_flags_cfg = root / "bad-flags-config.toml"
            bad_flags_cfg.write_text(
                '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "none"\nanonymous_access = false\nssh_receive_pack = true\n',
                encoding="utf-8",
            )
            env_beats_flags_json = root / "env-beats-flags.json"
            env_beats_flags_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {
                                    "MEGA_CONFIG": "/etc/mega2/config.toml",
                                    "MEGA_GIT__ANONYMOUS_ACCESS": "true",
                                    "MEGA_GIT__SSH_RECEIVE_PACK": "false",
                                    "MEGA_CEDAR__ENFORCEMENT": "off",
                                },
                                "volumes": [
                                    {"type": "bind", "source": str(bad_flags_cfg), "target": "/etc/mega2/config.toml"}
                                ],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            eb_flags_ok = run_guard("DL_MODE=storage DL_ACCESS=local", env_beats_flags_json)
            self.assertEqual(eb_flags_ok.returncode, 0, eb_flags_ok.stdout + eb_flags_ok.stderr)

            # 4) Claude P2-2: 1 MiB (1048576 bytes) size cap in read_mounted_custom_mega_config (fail closed if exceeded).
            base_ok_toml = '[monorepo]\npush_policy = "trunk"\n\n[git]\npush_auth = "token"\n\n[[git.push_tokens]]\nname = "ci"\ntoken = "secret"\n'
            exact_1mib = root / "exact-1mib.toml"
            pad_exact = 1048576 - len(base_ok_toml.encode("utf-8"))
            exact_1mib.write_text(base_ok_toml + ("#" * pad_exact), encoding="utf-8")
            self.assertEqual(exact_1mib.stat().st_size, 1048576)
            exact_1mib_json = root / "exact-1mib.json"
            exact_1mib_json.write_text(
                json.dumps(
                    {
                        "services": {
                            "mega2": {
                                "environment": {"MEGA_CONFIG": "/etc/mega2/config.toml", "MEGA_CEDAR__ENFORCEMENT": "off"},
                                "volumes": [{"type": "bind", "source": str(exact_1mib), "target": "/etc/mega2/config.toml"}],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            exact_ok = run_guard("DL_MODE=storage DL_ACCESS=local", exact_1mib_json)
            self.assertEqual(exact_ok.returncode, 0, exact_ok.stdout + exact_ok.stderr)

            over_1mib = root / "over-1mib.toml"
            over_1mib.write_text(base_ok_toml + ("#" * (pad_exact + 1)), encoding="utf-8")
            self.assertEqual(over_1mib.stat().st_size, 1048577)
            for cap_label, container_cfg in (
                ("builtin_review_over_1mib", "/etc/mega2/config-review.toml"),
                ("custom_over_1mib", "/opt/custom.toml"),
            ):
                with self.subTest(size_cap_case=cap_label):
                    over_json = root / f"{cap_label}.json"
                    over_json.write_text(
                        json.dumps(
                            {
                                "services": {
                                    "mega2": {
                                        "environment": {"MEGA_CONFIG": container_cfg, "MEGA_CEDAR__ENFORCEMENT": "off"},
                                        "volumes": [{"type": "bind", "source": str(over_1mib), "target": container_cfg}],
                                    }
                                }
                            }
                        ),
                        encoding="utf-8",
                    )
                    over_bad = run_guard("DL_MODE=megaui DL_ACCESS=local", over_json)
                    self.assertNotEqual(over_bad.returncode, 0)
                    over_lines = [ln for ln in over_bad.stderr.splitlines() if ln.strip().startswith("{")]
                    self.assertTrue(over_lines, over_bad.stderr)
                    self.assertEqual(json.loads(over_lines[0])["error"]["code"], "CONFIG_TOO_LARGE")

    def test_dl44_bundled_cli_rejects_invalid_oci_size_with_readonly_tmpdir(self):
        # Codex R67 P1: invalid OCI size must exit 2 with INVALID_VALUE JSON BEFORE make_py_runtime
        # touches TMPDIR or HOME/MEGA2_DEPLOY_DIR (proven at kernel level via chmod 0500 directories).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ro_tmp = root / "ro_tmp"
            ro_home = root / "ro_home"
            ro_deploy = root / "ro_deploy"
            ro_tmp.mkdir(mode=0o700)
            ro_home.mkdir(mode=0o700)
            ro_deploy.mkdir(mode=0o700)

            cfg_json = root / "bad-oci.json"
            cfg_json.write_text(json.dumps({"oci": {"max_upload_chunk_bytes": "1Q"}}), encoding="utf-8")
            cfg_env = root / "bad-oci.env"
            cfg_env.write_text("MEGA2_OCI_MAX_LAYER_SIZE=1Q\n", encoding="utf-8")
            cfg_hash_env = root / "bad-hash-oci.env"
            cfg_hash_env.write_text("MEGA2_OCI_MAX_LAYER_SIZE=1G#Q\n", encoding="utf-8")
            saved_state_file = ro_deploy / "deploy-state.json"
            saved_state_file.write_text(
                json.dumps({"schema_version": 1, "values": {"oci.max_upload_chunk_bytes": "1Q"}}),
                encoding="utf-8",
            )
            saved_state_file.chmod(0o400)

            base_env = {
                key: value
                for key, value in os.environ.items()
                if key not in (
                    "SCRIPT_RUNTIME_DIR",
                    "TMP_DIR",
                    "DL_OWNED_RUNTIME_DIR",
                    "DL_OWNED_TMP_DIR",
                    "MEGA2_OCI_MAX_LAYER_SIZE",
                    "MEGA2_OCI_MAX_UPLOAD_CHUNK_BYTES",
                )
            }
            base_env.update(
                {
                    "TMPDIR": str(ro_tmp),
                    "HOME": str(ro_home),
                    "MEGA2_DEPLOY_DIR": str(ro_deploy),
                    "MEGA2_DEPLOY_LANG": "en",
                    "NO_COLOR": "1",
                }
            )
            cfg_valid_json = root / "valid-oci.json"
            cfg_valid_json.write_text(json.dumps({"oci": {"max_upload_chunk_bytes": "512M"}}), encoding="utf-8")
            valid_saved_dir = root / "valid_deploy"
            valid_saved_dir.mkdir(mode=0o700)
            valid_saved_file = valid_saved_dir / "deploy-state.json"
            valid_saved_file.write_text(
                json.dumps({"schema_version": 1, "values": {"oci.max_upload_chunk_bytes": "512M"}}),
                encoding="utf-8",
            )
            valid_saved_file.chmod(0o400)
            valid_saved_dir.chmod(0o500)

            cfg_dup_aliases = root / "dup-aliases-oci.json"
            cfg_dup_aliases.write_text('{"oci.max_upload_chunk_bytes":"1Q","oci.max_layer_size":"1G"}', encoding="utf-8")
            cfg_valid_then_dup_alias = root / "valid-then-dup-alias-oci.json"
            cfg_valid_then_dup_alias.write_text('{"oci.max_upload_chunk_bytes":"1G","oci.max_layer_size":"1Q"}', encoding="utf-8")
            cfg_oversize_json = root / "oversize-oci.json"
            cfg_oversize_json.write_bytes(b'{"oci":{"max_upload_chunk_bytes":"1Q"}}' + b" " * 1048576)
            over_1mib_saved_dir = root / "over_1mib_deploy"
            over_1mib_saved_dir.mkdir(mode=0o700)
            over_1mib_saved_file = over_1mib_saved_dir / "deploy-state.json"
            over_1mib_saved_file.write_bytes(
                b'{"schema_version":1,"values":{"oci.max_upload_chunk_bytes":"1Q"}}' + b" " * 1048576
            )
            over_1mib_saved_file.chmod(0o400)
            over_1mib_saved_dir.chmod(0o500)
            nan_metadata_saved_dir = root / "nan_metadata_deploy"
            nan_metadata_saved_dir.mkdir(mode=0o700)
            nan_metadata_saved_file = nan_metadata_saved_dir / "deploy-state.json"
            nan_metadata_saved_file.write_text(
                '{"schema_version":1,"values":{"oci.max_upload_chunk_bytes":"1Q"},"metadata":NaN}',
                encoding="utf-8",
            )
            nan_metadata_saved_file.chmod(0o400)
            nan_metadata_saved_dir.chmod(0o500)
            wipe_cwd = root / "wipe_cwd"
            wipe_cwd.mkdir(mode=0o700)
            (wipe_cwd / "wipe").write_text("# defaults\n", encoding="utf-8")

            dot_json_cfg_dir = root / "dot_json_cfg"
            dot_json_cfg_dir.mkdir(mode=0o700)
            dot_json_state_dir = root / "dot_json_state"
            dot_json_state_dir.mkdir(mode=0o700)
            dot_json_state_file = dot_json_state_dir / "deploy-state.json"
            dot_json_state_file.write_text(
                json.dumps({"schema_version": 1, "values": {"oci.max_upload_chunk_bytes": "1Q"}}),
                encoding="utf-8",
            )
            dot_json_state_file.chmod(0o400)
            cfg_dot_json = dot_json_cfg_dir / ".json"
            cfg_dot_json.write_text(f"MEGA2_DEPLOY_DIR={dot_json_state_dir}\n", encoding="utf-8")
            cfg_dot_json.chmod(0o400)
            dot_json_state_dir.chmod(0o500)
            dot_json_cfg_dir.chmod(0o500)
            set_deploy_dir = root / "set_deploy_dir"
            set_deploy_dir.mkdir(mode=0o700)
            set_deploy_state_file = set_deploy_dir / "deploy-state.json"
            set_deploy_state_file.write_text(
                json.dumps({"schema_version": 1, "values": {"oci.max_upload_chunk_bytes": "1Q"}}),
                encoding="utf-8",
            )
            set_deploy_state_file.chmod(0o400)
            set_deploy_dir.chmod(0o500)

            ro_tmp.chmod(0o500)
            ro_home.chmod(0o500)
            ro_deploy.chmod(0o500)
            try:
                bad_cases = (
                    ("cli_canonical", ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=1Q", "--print-config"], {}),
                    ("cli_legacy_alias", ["--non-interactive", "--set", "oci.max_layer_size=1Q", "--print-config"], {}),
                    ("cli_mutating", ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=1Q"], {}),
                    ("cli_unset_then_bad_set", ["--non-interactive", "--unset", "oci.max_upload_chunk_bytes", "--set", "oci.max_upload_chunk_bytes=1Q", "--print-config"], {}),
                    ("cli_bad_then_valid_set", ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=1Q", "--set", "oci.max_upload_chunk_bytes=512M", "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                    ("cli_bad_then_unset", ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=1Q", "--unset", "oci.max_upload_chunk_bytes", "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                    ("cli_over_valid_env", ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=1Q", "--print-config"], {"MEGA2_OCI_MAX_LAYER_SIZE": "512M"}),
                    ("env_layer_size", ["--non-interactive", "--print-config"], {"MEGA2_OCI_MAX_LAYER_SIZE": "1Q"}),
                    ("env_bad_with_valid_set", ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=512M", "--print-config"], {"MEGA2_OCI_MAX_LAYER_SIZE": "1Q", "MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                    ("env_chunk_bytes_does_not_mask_saved", ["--non-interactive", "--print-config"], {"MEGA2_OCI_MAX_UPLOAD_CHUNK_BYTES": "512M"}),
                    ("env_over_valid_config", ["--non-interactive", "--config", str(cfg_valid_json), "--print-config"], {"MEGA2_OCI_MAX_LAYER_SIZE": "1Q"}),
                    ("config_json", ["--non-interactive", "--config", str(cfg_json), "--print-config"], {}),
                    ("config_json_duplicate_aliases", ["--non-interactive", "--config", str(cfg_dup_aliases), "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                    ("config_dotenv", ["--non-interactive", "--config", str(cfg_env), "--print-config"], {}),
                    ("config_dotenv_hash_suffix", ["--non-interactive", "--config", str(cfg_hash_env), "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                    ("config_over_valid_saved", ["--non-interactive", "--config", str(cfg_json), "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                    ("saved_state_only", ["--non-interactive", "--print-config"], {}),
                    ("saved_state_over_1mib", ["--non-interactive", "--print-config"], {"MEGA2_DEPLOY_DIR": str(over_1mib_saved_dir)}),
                    ("saved_state_nan_metadata", ["--non-interactive", "--print-config"], {"MEGA2_DEPLOY_DIR": str(nan_metadata_saved_dir)}),
                    ("cli_set_deploy_dir", ["--non-interactive", "--set", f"deployment.deploy_dir={set_deploy_dir}", "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                )
                for label, argv, extra_env in bad_cases:
                    with self.subTest(readonly_case=label):
                        proc = subprocess.run(
                            ["bash", str(DEPLOY), *argv],
                            env={**base_env, **extra_env},
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                        self.assertEqual(proc.stdout, "")
                        err_doc = json.loads(proc.stderr)
                        self.assertEqual(err_doc["error"]["code"], "INVALID_VALUE")
                        self.assertEqual(err_doc["error"]["key"], "oci.max_upload_chunk_bytes")
                        self.assertEqual(sorted(p.name for p in ro_tmp.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_home.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_deploy.iterdir()), ["deploy-state.json"])

                # Codex R72 P1: a dotenv config file literally named ".json" has empty Path(".json").suffix,
                # so dl44_oci_size_precheck must parse it as dotenv, honor MEGA2_DEPLOY_DIR, and reject
                # invalid saved oci.max_upload_chunk_bytes before any TMPDIR/runtime-dir write.
                dot_json_env = {k: v for k, v in base_env.items() if k != "MEGA2_DEPLOY_DIR"}
                dot_json_proc = subprocess.run(
                    ["bash", str(DEPLOY), "--non-interactive", "--config", str(cfg_dot_json), "--print-config"],
                    env=dot_json_env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(dot_json_proc.returncode, 2, dot_json_proc.stdout + dot_json_proc.stderr)
                self.assertEqual(dot_json_proc.stdout, "")
                dot_json_err = json.loads(dot_json_proc.stderr)
                self.assertEqual(dot_json_err["error"]["code"], "INVALID_VALUE")
                self.assertEqual(dot_json_err["error"]["key"], "oci.max_upload_chunk_bytes")
                self.assertEqual(sorted(p.name for p in ro_tmp.iterdir()), [])
                self.assertEqual(sorted(p.name for p in ro_home.iterdir()), [])
                self.assertEqual(sorted(p.name for p in dot_json_state_dir.iterdir()), ["deploy-state.json"])

                # Codex R74 P1: direct dl44_oci_size_precheck must also reject saved state with
                # nonstandard JSON metadata constants (NaN) before runtime allocation.
                direct_nan_proc = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'source "$1"; dl44_oci_size_precheck --non-interactive --print-config',
                        "bash",
                        str(DEPLOY),
                    ],
                    env={**base_env, "MEGA2_DEPLOY_DIR": str(nan_metadata_saved_dir)},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(direct_nan_proc.returncode, 2, direct_nan_proc.stdout + direct_nan_proc.stderr)
                self.assertEqual(direct_nan_proc.stdout, "")
                direct_nan_err = json.loads(direct_nan_proc.stderr)
                self.assertEqual(direct_nan_err["error"]["code"], "INVALID_VALUE")
                self.assertEqual(direct_nan_err["error"]["key"], "oci.max_upload_chunk_bytes")
                self.assertEqual(sorted(p.name for p in ro_tmp.iterdir()), [])
                self.assertEqual(sorted(p.name for p in ro_home.iterdir()), [])
                self.assertEqual(sorted(p.name for p in nan_metadata_saved_dir.iterdir()), ["deploy-state.json"])

                # Codex R71 P1-1: option values named "wipe" (e.g. --config wipe / --config ./wipe)
                # must be consumed as option operands rather than triggering the wipe confirmation skip.
                wipe_config_cases = (
                    ("config_named_wipe", ["--non-interactive", "--config", "wipe", "--print-config"]),
                    ("config_dot_slash_wipe", ["--non-interactive", "--config", "./wipe", "--print-config"]),
                )
                for label, argv in wipe_config_cases:
                    with self.subTest(readonly_wipe_config_case=label):
                        proc = subprocess.run(
                            ["bash", str(DEPLOY), *argv],
                            env=base_env,
                            cwd=str(wipe_cwd),
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                        self.assertEqual(proc.stdout, "")
                        err_doc = json.loads(proc.stderr)
                        self.assertEqual(err_doc["error"]["code"], "INVALID_VALUE")
                        self.assertEqual(err_doc["error"]["key"], "oci.max_upload_chunk_bytes")
                        self.assertEqual(sorted(p.name for p in ro_tmp.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_home.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_deploy.iterdir()), ["deploy-state.json"])
                        self.assertEqual(sorted(p.name for p in wipe_cwd.iterdir()), ["wipe"])

                # Codex R69 P1: ASCII control characters in size operands must fail in memory with
                # CONTROL_CHARACTER before make_py_runtime allocates anything in TMPDIR.
                control_cases = (
                    ("cli_control_tab", ["--non-interactive", "--set", "oci.max_upload_chunk_bytes=1Q\t", "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}),
                    ("env_control_tab", ["--non-interactive", "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir), "MEGA2_OCI_MAX_LAYER_SIZE": "1Q\t"}),
                )
                for label, argv, extra_env in control_cases:
                    with self.subTest(readonly_control_case=label):
                        proc = subprocess.run(
                            ["bash", str(DEPLOY), *argv],
                            env={**base_env, **extra_env},
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                        self.assertEqual(proc.stdout, "")
                        err_doc = json.loads(proc.stderr)
                        self.assertEqual(err_doc["error"]["code"], "CONTROL_CHARACTER")
                        self.assertEqual(err_doc["error"]["key"], "oci.max_upload_chunk_bytes")
                        self.assertEqual(sorted(p.name for p in ro_tmp.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_home.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_deploy.iterdir()), ["deploy-state.json"])

                # Codex R70 P1: oversize --config and valid-then-duplicate-alias --config must also
                # refuse pre-allocation with CONFIG_TOO_LARGE / DUPLICATE_CONFIG_KEY before TMPDIR allocation.
                prealloc_loader_cases = (
                    ("config_too_large", ["--non-interactive", "--config", str(cfg_oversize_json), "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}, "CONFIG_TOO_LARGE", None),
                    ("config_valid_then_dup_alias", ["--non-interactive", "--config", str(cfg_valid_then_dup_alias), "--print-config"], {"MEGA2_DEPLOY_DIR": str(valid_saved_dir)}, "DUPLICATE_CONFIG_KEY", "oci.max_layer_size"),
                )
                for label, argv, extra_env, exp_code, exp_key in prealloc_loader_cases:
                    with self.subTest(readonly_loader_case=label):
                        proc = subprocess.run(
                            ["bash", str(DEPLOY), *argv],
                            env={**base_env, **extra_env},
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                        self.assertEqual(proc.stdout, "")
                        err_doc = json.loads(proc.stderr)
                        self.assertEqual(err_doc["error"]["code"], exp_code)
                        self.assertEqual(err_doc["error"].get("key"), exp_key)
                        self.assertEqual(sorted(p.name for p in ro_tmp.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_home.iterdir()), [])
                        self.assertEqual(sorted(p.name for p in ro_deploy.iterdir()), ["deploy-state.json"])

                # Claude R70 P2-2: wipe without --confirm-wipe still reports WIPE_CONFIRMATION_REQUIRED
                # first even when saved state has an invalid OCI unit.
                wipe_rw_tmp = root / "wipe_rw_tmp"
                wipe_rw_tmp.mkdir(mode=0o700)
                wipe_proc = subprocess.run(
                    ["bash", str(DEPLOY), "wipe", "--dry-run", "--non-interactive"],
                    env={**base_env, "TMPDIR": str(wipe_rw_tmp)},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(wipe_proc.returncode, 2, wipe_proc.stdout + wipe_proc.stderr)
                self.assertEqual(json.loads(wipe_proc.stderr)["error"]["code"], "WIPE_CONFIRMATION_REQUIRED")

                # Single env alias contract: MEGA2_OCI_MAX_LAYER_SIZE=512M resolves to 536870912,
                # while undocumented MEGA2_OCI_MAX_UPLOAD_CHUNK_BYTES=1Q is ignored identically in bundled and in-process CLI.
                rw_tmp = root / "rw_tmp"
                rw_tmp.mkdir(mode=0o700)
                rw_env = dict(base_env, TMPDIR=str(rw_tmp))
                empty_deploy = root / "empty_deploy"

                env_pos = subprocess.run(
                    ["bash", str(DEPLOY), "--non-interactive", "--print-config"],
                    env={**rw_env, "MEGA2_DEPLOY_DIR": str(empty_deploy), "MEGA2_OCI_MAX_LAYER_SIZE": "512M"},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(env_pos.returncode, 0, env_pos.stdout + env_pos.stderr)
                self.assertEqual(json.loads(env_pos.stdout)["values"]["oci.max_upload_chunk_bytes"], 536870912)

                bundled_ignored = subprocess.run(
                    ["bash", str(DEPLOY), "--non-interactive", "--print-config"],
                    env={**rw_env, "MEGA2_DEPLOY_DIR": str(empty_deploy), "MEGA2_OCI_MAX_UPLOAD_CHUNK_BYTES": "1Q"},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(bundled_ignored.returncode, 0, bundled_ignored.stdout + bundled_ignored.stderr)
                self.assertEqual(json.loads(bundled_ignored.stdout)["values"]["oci.max_upload_chunk_bytes"], 1073741824)

                inproc_out = _Stream()
                inproc_err = _Stream()
                inproc_rc = app.cli_main(
                    ["--non-interactive", "--print-config"],
                    environ={**rw_env, "MEGA2_DEPLOY_DIR": str(empty_deploy), "MEGA2_OCI_MAX_UPLOAD_CHUNK_BYTES": "1Q"},
                    stdout=inproc_out,
                    stderr=inproc_err,
                )
                self.assertEqual(inproc_rc, 0, inproc_out.text + inproc_err.text)
                self.assertEqual(json.loads(inproc_out.text)["values"]["oci.max_upload_chunk_bytes"], 1073741824)

                ok_unset = subprocess.run(
                    [
                        "bash",
                        str(DEPLOY),
                        "--non-interactive",
                        "--set",
                        "oci.max_upload_chunk_bytes=512M",
                        "--unset",
                        "oci.max_upload_chunk_bytes",
                        "--print-config",
                    ],
                    env={**rw_env, "MEGA2_DEPLOY_DIR": str(empty_deploy)},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(ok_unset.returncode, 0, ok_unset.stdout + ok_unset.stderr)
                self.assertEqual(json.loads(ok_unset.stdout)["values"]["oci.max_upload_chunk_bytes"], 1073741824)
            finally:
                ro_tmp.chmod(0o700)
                ro_home.chmod(0o700)
                ro_deploy.chmod(0o700)
                saved_state_file.chmod(0o600)
                valid_saved_dir.chmod(0o700)
                valid_saved_file.chmod(0o600)
                over_1mib_saved_dir.chmod(0o700)
                over_1mib_saved_file.chmod(0o600)
                nan_metadata_saved_dir.chmod(0o700)
                nan_metadata_saved_file.chmod(0o600)
                dot_json_cfg_dir.chmod(0o700)
                cfg_dot_json.chmod(0o600)
                dot_json_state_dir.chmod(0o700)
                dot_json_state_file.chmod(0o600)
                set_deploy_dir.chmod(0o700)
                set_deploy_state_file.chmod(0o600)

    def test_dl44_bundled_cli_wiring(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})
            ok = subprocess.run(
                ["bash", str(DEPLOY), "--set", "oci.max_upload_chunk_bytes=1G", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            document = json.loads(ok.stdout)
            self.assertEqual(document["values"]["oci.max_upload_chunk_bytes"], 1073741824)
            self.assertIsNone(document["values"]["git.push_auth"])
            bad = subprocess.run(
                ["bash", str(DEPLOY), "--set", "oci.max_upload_chunk_bytes=1Q", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(json.loads(bad.stderr)["error"]["code"], "INVALID_VALUE")
            conflict = subprocess.run(
                ["bash", str(DEPLOY), "--set", "deployment.mode=storage-only", "--set", "git.anonymous_access=false", "--print-config"],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(conflict.returncode, 2)
            conflict_err = json.loads(conflict.stderr)["error"]
            self.assertEqual(conflict_err["code"], "GIT_PUSH_AUTH_CONFLICT")
            self.assertIn("git.push_auth=none (implicit in local storage-only)", conflict_err["message"])
            self.assertIn("git.anonymous_access=false", conflict_err["message"])
            self.assertEqual(sorted(p.name for p in root.iterdir() if p.name.startswith("deploy-local")), [])

    def test_dl44_legacy_saved_state_conflicts_fail_closed_on_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, (values, expected_code, expected_key) in enumerate(
                (
                    (
                        {"deployment.mode": "storage-only", "git.anonymous_access": False},
                        "GIT_PUSH_AUTH_CONFLICT",
                        "git.push_auth",
                    ),
                    (
                        {"deployment.mode": "storage-only", "git.push_auth": "none", "git.anonymous_access": False},
                        "GIT_PUSH_AUTH_CONFLICT",
                        "git.push_auth",
                    ),
                    (
                        {"oci.enabled": False, "oci.accept_user_tokens": True},
                        "OCI_FLAG_CONFLICT",
                        "oci.accept_user_tokens",
                    ),
                )
            ):
                with self.subTest(expected_code=expected_code, values=values):
                    saved_path = root / f"legacy-v1-{idx}.json"
                    saved_path.write_text(
                        json.dumps({"schema_version": 1, "values": values}),
                        encoding="utf-8",
                    )
                    with self.assertRaises(schema.ConfigError) as caught_schema:
                        schema.load_state(saved_path=saved_path, environ={})
                    self.assertEqual(caught_schema.exception.code, expected_code)
                    self.assertEqual(caught_schema.exception.key, expected_key)
                    with self.assertRaises(schema.ConfigError) as caught_compose:
                        compose_gen.load_state_document(saved_path)
                    self.assertEqual(caught_compose.exception.code, expected_code)
                    self.assertEqual(caught_compose.exception.key, expected_key)

            # Versioned partial alias documents normalize cleanly.
            alias_doc = root / "alias-only-state.json"
            alias_doc.write_text(
                json.dumps({"schema_version": 1, "values": {"oci.max_layer_size": "2G"}}),
                encoding="utf-8",
            )
            loaded = compose_gen.load_state_document(alias_doc)
            self.assertEqual(loaded["values"]["oci.max_upload_chunk_bytes"], 2 * 1024 ** 3)
            self.assertEqual(loaded["values"]["oci.max_layer_size"], 2 * 1024 ** 3)

            # Metadata-bearing truncated documents (including deprecated aliases like images.gateway
            # or oci.max_layer_size) must NEVER bypass full-state completeness.
            for key_name, val in (("images.gateway", "nginx:1.27"), ("oci.max_layer_size", "2G")):
                with self.subTest(metadata_partial=key_name):
                    bad_partial = root / f"bad-partial-{key_name}.json"
                    bad_partial.write_text(
                        json.dumps(
                            {
                                "values": {key_name: val},
                                "value_states": {key_name: "explicit"},
                                "provenance": {key_name: "cli"},
                            }
                        ),
                        encoding="utf-8",
                    )
                    with self.assertRaises(schema.ConfigError) as partial_err:
                        compose_gen.load_state_document(bad_partial)
                    self.assertEqual(partial_err.exception.code, "INVALID_SAVED_STATE")

    def test_dl44_apply_stack_binds_external_scope_over_inherited_dl_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_dir = root / "deploy"
            auth_dir = deploy_dir / "secrets" / "mega2"
            auth_dir.mkdir(parents=True, mode=0o700)
            fake_bin = root / "fake-bin"
            fake_bin.mkdir()
            base_env = _load_compose_mega2_env(ROOT / "linux-storage-only-compose.yml")
            base_cfg = {
                "services": {
                    "postgres": {"image": "postgres:18", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
                    "redis": {"image": "redis:8", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
                    "rustfs": {"image": "rustfs/rustfs:latest", "ports": [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "19000", "protocol": "tcp"}]},
                    "rustfs-init": {"image": "rustfs/rustfs:latest", "entrypoint": ["/bin/sh", "-ec", '/usr/bin/rc alias set local http://rustfs:9000 "$$RUSTFS_ACCESS_KEY" "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']},
                    "mega2": {"image": "genedna/mega2:latest", "network_mode": "host", "command": ["service", "http", "--host", "127.0.0.1", "-p", "18000"], "ports": [{"published": 18000, "target": 8000}], "environment": dict(base_env)},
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
                f"        cat {str(fake_bin / 'base.json')!r}; exit 0 ;;\n"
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

            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update(
                {
                    "TMPDIR": str(root),
                    "HOME": str(root),
                    "MEGA2_DEPLOY_DIR": str(deploy_dir),
                    "MEGA2_DEPLOY_LANG": "en",
                    "NO_COLOR": "1",
                    "DL_ACCESS": "local",
                    "PATH": str(fake_bin) + os.pathsep + env["PATH"],
                }
            )
            script = (
                'set -euo pipefail; exec 4>/dev/null; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT=mega2; AUTHORITY_ROOT="$3"; GATEWAY_DIR="$3"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; COMPOSE_FILE="$4"; COMPOSE_DIR="$5"; '
                'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS=external; RECREATE=0; VOLUME_ACTION=create; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; DEPLOY_PULL_POLICY=never; '
                'IMAGE_MEGA2=genedna/mega2:latest; BIND_IP="192.0.2.10"; DOMAIN="mega2.example.test"; '
                'PORT_MEGA2=18000; PORT_WEB=""; PORT_COLLAB=""; PORT_POSTGRES=15433; PORT_REDIS=16380; PORT_RUSTFS=19000; PORT_SSH=""; '
                'GW_WEB="8443"; GW_GIT="9443"; GW_S3="10443"; GW_SSH=""; '
                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_RUSTFS=""; VOL_DIR_MEGA2=""; '
                'ADMIN_LIST=mega2; FEISHU_ENABLED=0; TEST_ACCOUNT_ENABLED=false; SSH_ENABLED=false; DOWNLOADED_COMPOSE=0; '
                'TUI_LOG="$TMP_DIR/tui.log"; TUI_LOG_KEPT=0; '
                'run_builder() { echo "unchanged"; }; '
                'dl_credentials() { '
                '  case "${1:-}" in '
                '    preflight|verify-staged|finalize-staged|check-wiped) return 0 ;; '
                '    commit-staged) cp "$TMP_DIR/deploy-local.compose.yml.candidate" "$OVERRIDE_FILE"; return 0 ;; '
                '    stage-candidate) '
                '      python3 -I -B -c "import hashlib,json,os,sys; d=json.load(open(sys.argv[1])); gw=sys.argv[4]; n=(json.load(open(gw)).get(\\"services\\",{}).get(\\"nginx\\") if gw and os.path.isfile(gw) else None); n and d.setdefault(\\"services\\",{}).__setitem__(\\"nginx\\",n); raw=json.dumps(d).encode(\\"utf-8\\"); open(sys.argv[2],\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"live-compose.json\\"),\\"wb\\").write(raw); open(os.path.join(sys.argv[3],\\"stage-meta.json\\"),\\"w\\").write(json.dumps({\\"live_compose_sha256\\":hashlib.sha256(raw).hexdigest()}))" "$8" "$9" "${10}" "${ACTIVE_GATEWAY:-}"; return 0 ;; '
                '  esac; '
                '}; '
                'dl06_stamp_scope_labels() { :; }; '
                'dl06_verify_final_labels() { :; }; '
                'dl06_validate_scope_evidence() { :; }; '
                'eval "$(declare -f run_py | sed \'1s/run_py/orig_run_py/\')"; '
                'run_py() { '
                '  if [[ "${1:-}" == "audit-bindings" ]]; then return 0; fi; '
                '  orig_run_py "$@"; '
                '}; '
                'dl06_write_scope_evidence() { :; }; '
                'prepare_host_volume_dirs() { :; }; '
                + _FAKE_AUTHORITY
                + 'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { cat >/dev/null; printf "%s\\n" "[]"; }; apply_stack; '
                'cp "$TMP_DIR/gateway.json" "$6"'
            )
            gw_copy = root / "captured-gateway.json"
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    script,
                    "bash",
                    str(DEPLOY),
                    str(deploy_dir),
                    str(auth_dir),
                    str(ROOT / "linux-storage-only-compose.yml"),
                    str(ROOT),
                    str(gw_copy),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            gw_env = json.loads(gw_copy.read_text(encoding="utf-8"))["services"]["mega2"]["environment"]
            dlwb_env = _load_override_mega2_env((auth_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertNotIn("MEGA_GIT__ANONYMOUS_ACCESS", dlwb_env)
            self.assertNotIn("MEGA_GIT__PUSH_AUTH", dlwb_env)
            merged = _merge_compose_mega2_env(base_env, gw_env, dlwb_env)
            self.assertEqual(merged["MEGA_GIT__ANONYMOUS_ACCESS"], "false")
            self.assertEqual(merged["MEGA_GIT__PUSH_AUTH"], "token")

            # Direct dlwb_prepare_override --from-apply-stack also binds ACCESS=external over inherited DL_ACCESS=local.
            direct_dir = root / "direct-bind"
            direct_dir.mkdir(mode=0o700)
            direct = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; '
                    'mkdir -p "$DEPLOY_DIR/secrets/mega2"; MODE=storage; PLATFORM=linux; PROJECT=mega2; '
                    'AUTHORITY_ROOT="$DEPLOY_DIR/secrets/mega2"; ACCESS=external; '
                    'OCI_ENABLED=false; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; SSH_ENABLED=false; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    str(direct_dir),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(direct.returncode, 0, direct.stdout + direct.stderr)
            direct_env = _load_override_mega2_env((direct_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertNotIn("MEGA_GIT__ANONYMOUS_ACCESS", direct_env)
            self.assertNotIn("MEGA_GIT__PUSH_AUTH", direct_env)

    def test_dl44_underived_artifacts_persistence_and_import_order_independent_unset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Direct persistent_state on an underived state resolves explicit features.artifacts_enabled=False.
            underived = schema._blank_state()
            underived["values"]["features.artifacts_enabled"] = False
            underived["value_states"]["features.artifacts_enabled"] = "explicit"
            underived["provenance"]["features.artifacts_enabled"] = "cli"
            self.assertEqual(schema.persistent_state(underived), {"artifacts.enabled": False})

            # 2) Unsetting an unrelated key on raw v1 JSON preserves legacy features.artifacts_enabled=false.
            raw_v1 = root / "raw-v1.json"
            raw_v1.write_text(
                json.dumps({"schema_version": 1, "values": {"features.artifacts_enabled": False, "oci.enabled": False}}),
                encoding="utf-8",
            )
            self.assertTrue(config_loader.unset_saved_values(raw_v1, ["oci.enabled"], environ={}))
            self.assertEqual(json.loads(raw_v1.read_text(encoding="utf-8"))["values"], {"artifacts.enabled": False})

            # 3) Fresh subprocess importing config_loader FIRST handles both unset directions cleanly.
            scripts_dir = str(ROOT / "scripts")
            for initial_key, unset_key in (
                ("artifacts.enabled", "features.artifacts_enabled"),
                ("features.artifacts_enabled", "artifacts.enabled"),
            ):
                with self.subTest(initial_key=initial_key, unset_key=unset_key):
                    sp = root / f"fresh-{initial_key}-{unset_key}.json"
                    sp.write_text(
                        json.dumps({"schema_version": 1, "values": {initial_key: False}}),
                        encoding="utf-8",
                    )
                    code = (
                        "import json, sys\n"
                        f"sys.path.insert(0, {scripts_dir!r})\n"
                        "from deploy_local.py import config_loader\n"
                        f"changed = config_loader.unset_saved_values({str(sp)!r}, [{unset_key!r}], environ={{}})\n"
                        "assert changed is True, changed\n"
                    )
                    proc = subprocess.run(
                        [sys.executable, "-I", "-B", "-W", "error", "-c", code],
                        env={"TMPDIR": str(root), "PATH": os.environ.get("PATH", "")},
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertEqual(json.loads(sp.read_text(encoding="utf-8"))["values"], {})

    def test_dl44_external_database_refuses_explicit_dl44_switches_and_megaui_trunk(self):
        ext_admin = "postgresql://admin:pass@pg.internal:5432/mega2"
        # Codex R58 P1: ANY explicit DL-44 switch with database.mode=external fails closed with
        # UNSUPPORTED_EXTERNAL_OVERRIDE before any mutation.
        ext_cases = (
            ("oci_enabled_false", {"oci.enabled": False}, "oci.enabled"),
            ("oci_enabled_true", {"oci.enabled": True}, "oci.enabled"),
            ("oci_accept_user_tokens", {"oci.accept_user_tokens": True}, "oci.accept_user_tokens"),
            ("oci_max_upload_chunk_bytes", {"oci.max_upload_chunk_bytes": "512M"}, "oci.max_upload_chunk_bytes"),
            ("artifacts_enabled", {"artifacts.enabled": False}, "artifacts.enabled"),
            ("features_artifacts_enabled", {"features.artifacts_enabled": False}, "artifacts.enabled"),
            ("git_push_auth", {"git.push_auth": "none"}, "git.push_auth"),
            ("git_anonymous_access", {"git.anonymous_access": False}, "git.anonymous_access"),
            # Claude R58 P2-1: megaui + trunk + explicit git.push_auth=none + ssh.enabled=false still hits
            # UNSUPPORTED_EXTERNAL_OVERRIDE on monorepo.push_policy.
            (
                "megaui_trunk_none",
                {"deployment.mode": "megaui", "monorepo.push_policy": "trunk", "git.push_auth": "none", "ssh.enabled": False},
                "monorepo.push_policy",
            ),
        )
        for label, extra_vals, expected_key in ext_cases:
            with self.subTest(schema_case=label):
                cli_vals = {"database.mode": "external", "database.external_admin_url": ext_admin}
                cli_vals.update(extra_vals)
                with self.assertRaises(schema.ConfigError) as ctx:
                    schema.load_state(cli_values=cli_vals, environ={})
                self.assertEqual(ctx.exception.code, "UNSUPPORTED_EXTERNAL_OVERRIDE")
                self.assertEqual(ctx.exception.key, expected_key)
                if expected_key != "monorepo.push_policy":
                    self.assertIn(f"--unset {expected_key}", ctx.exception.message)

        # Default-off external DB (no explicit DL-44/DL-08 switches) remains valid.
        ok_ext = schema.load_state(
            cli_values={"database.mode": "external", "database.external_admin_url": ext_admin},
            environ={},
        )
        self.assertEqual(ok_ext["values"]["database.mode"], "external")

        # Shipped CLI (--non-interactive --print-config and mutating --non-interactive) refuses with zero disk writes.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            deploy_dir = root / "deploy"
            env.update(
                {
                    "TMPDIR": str(root / "tmp"),
                    "HOME": str(root),
                    "MEGA2_DEPLOY_DIR": str(deploy_dir),
                    "MEGA2_DEPLOY_LANG": "en",
                    "NO_COLOR": "1",
                }
            )
            (root / "tmp").mkdir(mode=0o700)
            secret_dsn = root / "admin.dsn"
            secret_dsn.write_text(ext_admin + "\n", encoding="utf-8")
            secret_dsn.chmod(0o600)

            cli_cases = (
                ("print_oci_chunk", ["--print-config", "--set", "oci.max_upload_chunk_bytes=512M"], "oci.max_upload_chunk_bytes"),
                ("mut_oci_chunk", ["--set", "oci.max_upload_chunk_bytes=512M"], "oci.max_upload_chunk_bytes"),
                ("print_artifacts", ["--print-config", "--set", "artifacts.enabled=false"], "artifacts.enabled"),
                ("print_git_anon", ["--print-config", "--set", "git.anonymous_access=false"], "git.anonymous_access"),
                ("print_oci_disabled", ["--print-config", "--set", "oci.enabled=false"], "oci.enabled"),
                ("print_oci_tokens", ["--print-config", "--set", "oci.accept_user_tokens=true"], "oci.accept_user_tokens"),
                ("print_git_push", ["--print-config", "--set", "git.push_auth=none"], "git.push_auth"),
                (
                    "print_megaui_trunk_none",
                    [
                        "--print-config",
                        "--mode",
                        "megaui",
                        "--set",
                        "monorepo.push_policy=trunk",
                        "--set",
                        "git.push_auth=none",
                        "--set",
                        "ssh.enabled=false",
                    ],
                    "monorepo.push_policy",
                ),
            )
            for label, extra_args, expected_key in cli_cases:
                with self.subTest(cli_case=label):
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
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    err_doc = json.loads(proc.stderr)
                    self.assertEqual(err_doc["error"]["code"], "UNSUPPORTED_EXTERNAL_OVERRIDE")
                    self.assertEqual(err_doc["error"]["key"], expected_key)
                    if expected_key != "monorepo.push_policy":
                        self.assertIn(f"--unset {expected_key}", err_doc["error"]["message"])
                    self.assertFalse(deploy_dir.exists())

    def test_dl44_wizard_seeds_ssh_enabled_from_resolved_config_on_fresh_megaui(self):
        # Claude R60 P2-1: on a fresh megaui install, configured ssh.enabled=false must be
        # seeded into SSH_ENABLED so documented megaui trunk+push_auth+ssh=false works,
        # while unconfigured ssh.enabled stays SSH_ENABLED=true and refuses trunk+push_auth.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})

            cfg_ssh_false = root / "megaui-trunk-ssh-false.json"
            cfg_ssh_false.write_text(
                json.dumps(
                    {
                        "monorepo": {"push_policy": "trunk"},
                        "git": {"push_auth": "none"},
                        "ssh": {"enabled": False},
                    }
                ),
                encoding="utf-8",
            )
            ok_dir = root / "fresh-ssh-false"
            ok_dir.mkdir(mode=0o700)
            ok_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                    'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=megaui; ACCESS=local; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; '
                    'SSH_ENABLED=true; '
                    'dl26_seed_effective_images ""; '
                    'test "$SSH_ENABLED" = "false"; '
                    'dl26_resolve_wizard_images; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    str(ok_dir),
                ],
                env=dict(env, MEGA2_CONFIG=str(cfg_ssh_false)),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
            ok_env = _load_override_mega2_env((ok_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertEqual(ok_env["MEGA_MONOREPO__PUSH_POLICY"], "trunk")
            self.assertEqual(ok_env["MEGA_GIT__PUSH_AUTH"], "none")
            self.assertEqual(ok_env["MEGA_GIT__SSH_RECEIVE_PACK"], "false")

            # Unconfigured ssh.enabled retains fresh megaui SSH_ENABLED=true default and refuses conflict.
            cfg_ssh_omitted = root / "megaui-trunk-ssh-omitted.json"
            cfg_ssh_omitted.write_text(
                json.dumps({"monorepo": {"push_policy": "trunk"}, "git": {"push_auth": "none"}}),
                encoding="utf-8",
            )
            bad_dir = root / "fresh-ssh-omitted"
            bad_dir.mkdir(mode=0o700)
            bad_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                    'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=megaui; ACCESS=local; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; '
                    'SSH_ENABLED=true; '
                    'dl26_seed_effective_images ""; '
                    'test "$SSH_ENABLED" = "true"; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    str(bad_dir),
                ],
                env=dict(env, MEGA2_CONFIG=str(cfg_ssh_omitted)),
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(bad_proc.returncode, 2)
            self.assertEqual(json.loads(bad_proc.stderr)["error"]["code"], "GIT_PUSH_AUTH_CONFLICT")

            # Claude R61 P2-2: inherited DL_SSH_ENABLED=true must not override explicit MEGA2_SSH_ENABLED=false.
            inh_dir = root / "fresh-inherited-dl-ssh"
            inh_dir.mkdir(mode=0o700)
            inh_env = dict(
                env,
                MEGA2_CONFIG=str(cfg_ssh_omitted),
                DL_SSH_ENABLED="true",
                MEGA2_SSH_ENABLED="false",
            )
            inh_proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; dl_ensure_modules; '
                    'TMP_DIR="$2"; DEPLOY_DIR="$2/deploy"; STATE_DIR="$2/deploy"; PROJECT="mega2"; '
                    'AUTHORITY_ROOT="$2/deploy/secrets/mega2"; mkdir -p "$AUTHORITY_ROOT"; '
                    'PLATFORM=linux; HOST_OS=linux; MODE=megaui; ACCESS=local; '
                    'OCI_ENABLED=true; ARTIFACTS_ENABLED=true; OCI_MAX_UPLOAD=1073741824; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; '
                    'SSH_ENABLED=true; '
                    'dl26_seed_effective_images ""; '
                    'test "$SSH_ENABLED" = "false"; '
                    'dl26_resolve_wizard_images; '
                    'DL26_BUILDER_ENV_RESET=0; reset_builder_env; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(DEPLOY),
                    str(inh_dir),
                ],
                env=inh_env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(inh_proc.returncode, 0, inh_proc.stdout + inh_proc.stderr)
            inh_override = _load_override_mega2_env((inh_dir / "dlwb-override.yml").read_text(encoding="utf-8"))
            self.assertEqual(inh_override["MEGA_MONOREPO__PUSH_POLICY"], "trunk")
            self.assertEqual(inh_override["MEGA_GIT__PUSH_AUTH"], "none")
            self.assertEqual(inh_override["MEGA_GIT__SSH_RECEIVE_PACK"], "false")

    def test_dl44_has_configured_scope_direct_branches(self):
        # Claude R60 P2-2: direct tests for saved deploy-state.json, DL_SET_OPS_JSON
        # (valid + malformed payload refusal), and cli_ops (set/unset/cli_flag).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy_dir = root / "deploy"
            deploy_dir.mkdir(mode=0o700)
            base_env = {"HOME": str(root), "MEGA2_DEPLOY_DIR": str(deploy_dir)}

            # 1) Unconfigured -> False.
            self.assertFalse(compose_gen._dl44_has_configured_scope(base_env))

            # 2) Saved deploy-state.json without access.scope -> False; with access.scope -> True.
            state_path = deploy_dir / "deploy-state.json"
            state_path.write_text(json.dumps({"schema_version": 1, "values": {"deployment.mode": "storage-only"}}), encoding="utf-8")
            self.assertFalse(compose_gen._dl44_has_configured_scope(base_env))
            state_path.write_text(
                json.dumps({"schema_version": 1, "values": {"deployment.mode": "storage-only", "access.scope": "external"}}),
                encoding="utf-8",
            )
            self.assertTrue(compose_gen._dl44_has_configured_scope(base_env))
            state_path.unlink()

            # 3) DL_SET_OPS_JSON valid set/unset and malformed payload refusal.
            self.assertTrue(
                compose_gen._dl44_has_configured_scope(
                    dict(base_env, DL_SET_OPS_JSON=json.dumps([["set", "access.scope=external"]]))
                )
            )
            self.assertFalse(
                compose_gen._dl44_has_configured_scope(
                    dict(
                        base_env,
                        DL_SET_OPS_JSON=json.dumps([["set", "access.scope=external"], ["unset", "access.scope"]]),
                    )
                )
            )
            for bad_payload in ("{not-json", json.dumps({"not": "a-list"}), json.dumps([["bogus", "access.scope=local"]])):
                with self.subTest(bad_dl_set_ops=bad_payload):
                    with self.assertRaises(schema.ConfigError) as caught:
                        compose_gen._dl44_has_configured_scope(dict(base_env, DL_SET_OPS_JSON=bad_payload))
                    self.assertEqual(caught.exception.code, "INVALID_CONFIG")

            # 4) cli_ops: set, unset, and cli_flag.
            self.assertTrue(compose_gen._dl44_has_configured_scope(base_env, cli_ops=[("set", "access.scope=local")]))
            self.assertFalse(
                compose_gen._dl44_has_configured_scope(
                    base_env,
                    cli_ops=[("set", "access.scope=external"), ("unset", "access.scope")],
                )
            )
            self.assertTrue(
                compose_gen._dl44_has_configured_scope(
                    base_env,
                    cli_ops=[("cli_flag", ("access.scope", "external"))],
                )
            )

    def test_dl44_oci_size_precheck_matches_schema_parity(self):
        # Claude R69 P2-3 + Codex R69 P1: dl44_oci_size_precheck must match schema.coerce_value /
        # parse_byte_size accept/reject, code, key, and exact message across shared edge vectors.
        vectors = (
            ("1G", 1073741824),
            ("1.5G", 1610612736),
            (" 1G ", 1073741824),
            ("1 G", 1073741824),
            ("00001G", 1073741824),
            ("0.015625T", 17179869184),
            ("1048576", 1048576),
            ("64G", 68719476736),
            (1048576, 1048576),
            ("1Q", None),
            ("1kib", None),
            ("0x10", None),
            ("1e9", None),
            ("1.G", None),
            (".5G", None),
            ("0", None),
            ("0b", None),
            ("0.5b", None),
            ("512K", None),
            ("65G", None),
            ("64.0000001G", None),
            ("1T", None),
            ("1" * 21, None),
            ("0" * 33 + "1G", None),
            ("1Q\t", None),
            ("\n1G", None),
            (True, None),
            (None, None),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                key: value
                for key, value in os.environ.items()
                if key not in ("SCRIPT_RUNTIME_DIR", "TMP_DIR", "DL_OWNED_RUNTIME_DIR", "DL_OWNED_TMP_DIR")
            }
            env.update({"TMPDIR": str(root), "HOME": str(root), "MEGA2_DEPLOY_LANG": "en", "NO_COLOR": "1"})
            for idx, (raw_val, expected_bytes) in enumerate(vectors):
                with self.subTest(vector_idx=idx, raw_val=raw_val):
                    schema_err = None
                    try:
                        coerced = schema.coerce_value("oci.max_upload_chunk_bytes", raw_val)
                    except schema.ConfigError as exc:
                        coerced = None
                        schema_err = (exc.code, exc.key, exc.message)

                    if expected_bytes is not None:
                        self.assertIsNone(schema_err)
                        self.assertEqual(coerced, expected_bytes)
                    else:
                        self.assertIsNotNone(schema_err)

                    cfg_file = root / f"vec-{idx}.json"
                    cfg_file.write_text(
                        json.dumps({"oci": {"max_upload_chunk_bytes": raw_val}}),
                        encoding="utf-8",
                    )
                    pre_proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; dl44_oci_size_precheck --non-interactive --config "$2" --print-config',
                            "bash",
                            str(DEPLOY),
                            str(cfg_file),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    if expected_bytes is not None:
                        self.assertEqual(pre_proc.returncode, 0, pre_proc.stdout + pre_proc.stderr)
                    else:
                        self.assertEqual(pre_proc.returncode, 2, pre_proc.stdout + pre_proc.stderr)
                        err_doc = json.loads(pre_proc.stderr)["error"]
                        self.assertEqual(
                            (err_doc["code"], err_doc["key"], err_doc["message"]),
                            schema_err,
                        )



if __name__ == "__main__":
    unittest.main()
