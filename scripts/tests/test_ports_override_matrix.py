"""Tests for DL-25: 11-role port schema registry, bind metadata, collision detection, and compose !override matrix."""

import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import compose_gen
from deploy_local.py import options_schema as schema


STAGE = Path(__file__).resolve().parents[2]
SCRIPT = STAGE / "deploy-local.sh"
COMPOSE_GEN_PY = STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"


def _compose_available():
    if not shutil.which("docker"):
        return False
    proc = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
    return proc.returncode == 0


def _compose_config_json(*files):
    cmd = ["docker", "compose"]
    for file_path in files:
        cmd.extend(["-f", str(file_path)])
    cmd.extend(["config", "--format", "json"])
    out = subprocess.check_output(cmd, cwd=str(STAGE), text=True)
    return json.loads(out)


def _offline_apply_override(base_cfg, ov_model):
    import copy
    merged = copy.deepcopy(base_cfg)
    svcs = merged.setdefault("services", {})
    for svc_name, body in (ov_model.get("services") or {}).items():
        dst = svcs.setdefault(svc_name, {})
        if "ports_override" in body:
            ov_ports = body["ports_override"]
            if not ov_ports:
                dst.pop("ports", None)
            else:
                norm_list = []
                for entry in ov_ports:
                    if isinstance(entry, dict):
                        norm_list.append(copy.deepcopy(entry))
                    else:
                        parsed = compose_gen._normalize_port_entries([entry])[0]
                        item = {
                            "mode": "ingress",
                            "target": compose_gen._port_target_value(parsed[2]),
                            "protocol": parsed[3],
                        }
                        if parsed[0]:
                            item["host_ip"] = parsed[0]
                        if parsed[1]:
                            item["published"] = parsed[1]
                        norm_list.append(item)
                dst["ports"] = norm_list
        if "command" in body:
            dst["command"] = list(body["command"])
        if "environment" in body:
            dst.setdefault("environment", {}).update(body["environment"])
        if "healthcheck_test" in body:
            dst.setdefault("healthcheck", {})["test"] = list(body["healthcheck_test"])
    return merged


def _clean_env(tmp_dir, extra=None):
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "SCRIPT_RUNTIME_DIR",
            "TMP_DIR",
            "DL_OWNED_RUNTIME_DIR",
            "DL_OWNED_TMP_DIR",
            "MEGA2_DEPLOY_DIR",
            "MEGA2_SSH_ENABLED",
            "MEGA2_SSH_PORT",
        )
    }
    env["TMPDIR"] = str(tmp_dir)
    if extra:
        env.update(extra)
    return env


class PortsOverrideMatrixTests(unittest.TestCase):
    def test_dl25_schema_registers_all_port_roles_with_bind_metadata(self):
        expected_roles = {
            "ports.mega2_http": (9000, 8000, "mega2", "loopback", True),
            "ports.mega2_ssh": (2222, 2222, "mega2", "loopback", True),
            "ports.web": (7001, 7001, "megaui-next", "loopback", True),
            "ports.collab": (7002, 7002, "megaui-collab", "loopback", True),
            "ports.postgres": (15433, 5432, "postgres", "loopback", False),
            "ports.redis": (16380, 6379, "redis", "loopback", False),
            "ports.rustfs_api": (29000, 9000, "rustfs", "loopback", False),
            "ports.rustfs_console": (29001, 9001, "rustfs", "loopback", False),
            "ports.gateway_web": (8443, 8443, "nginx", "access.bind_ip", True),
            "ports.gateway_git": (9443, 9443, "nginx", "access.bind_ip", True),
            "ports.gateway_object": (10443, 10443, "nginx", "access.bind_ip", True),
            "ports.gateway_ssh": (2222, 2222, "nginx", "access.bind_ip", True),
        }
        self.assertEqual(set(schema.PORT_ROLE_KEYS), set(expected_roles))
        self.assertEqual(set(schema.PORT_ROLES), set(expected_roles))

        js = schema.json_schema()
        self.assertEqual(set(js["x-port-roles"]), set(expected_roles))

        required_fields = {
            "key",
            "role",
            "service",
            "protocol",
            "default_host_port",
            "container_port",
            "container_port_matches_host",
            "linux_host_network",
            "bind_interface",
            "default_bind_ip",
            "allowed_bind_scopes",
            "modes",
            "scopes",
            "requires_ssh",
            "ssh_role",
            "publish_by_default",
        }
        for key, (default_host, container_port, service, bind_iface, host_net) in expected_roles.items():
            with self.subTest(key=key):
                opt = schema.OPTIONS[key]
                self.assertEqual(opt["type"], "port")
                self.assertEqual(opt["default"], default_host)
                meta = opt["port_role"]
                self.assertFalse(required_fields - set(meta))
                self.assertEqual(meta["default_host_port"], default_host)
                self.assertEqual(meta["container_port"], container_port)
                self.assertEqual(meta["service"], service)
                self.assertEqual(meta["bind_interface"], bind_iface)
                self.assertEqual(meta["linux_host_network"], host_net)
                self.assertEqual(meta["default_bind_ip"], "127.0.0.1")
                self.assertNotEqual(meta["default_bind_ip"], "0.0.0.0")
                if not key.startswith("ports.gateway_"):
                    self.assertEqual(meta["allowed_bind_scopes"], ["loopback"])

    def test_dl25_defaults_preserve_wizard_numbers_and_local_bind_interface(self):
        state = schema.load_state(environ={})
        self.assertEqual(state["values"]["access.scope"], "local")
        self.assertEqual(state["values"]["access.bind_ip"], "127.0.0.1")
        self.assertEqual(state["values"]["ports.mega2_http"], 9000)
        self.assertEqual(state["values"]["ports.mega2_ssh"], 2222)
        self.assertEqual(state["values"]["ports.web"], 7001)
        self.assertEqual(state["values"]["ports.collab"], 7002)
        self.assertEqual(state["values"]["ports.postgres"], 15433)
        self.assertEqual(state["values"]["ports.redis"], 16380)
        self.assertEqual(state["values"]["ports.rustfs_api"], 29000)
        self.assertEqual(state["values"]["ports.rustfs_console"], 29001)
        self.assertEqual(state["values"]["ports.gateway_web"], 8443)
        self.assertEqual(state["values"]["ports.gateway_git"], 9443)
        self.assertEqual(state["values"]["ports.gateway_object"], 10443)
        self.assertEqual(state["values"]["ports.gateway_ssh"], 2222)

        for platform in ("linux", "macos"):
            for mode in ("megaui", "storage-only"):
                st = schema.load_state(
                    cli_values={"deployment.platform": platform, "deployment.mode": mode},
                    environ={},
                )
                bindings = schema.validate_port_bindings(st)
                for item in bindings:
                    self.assertEqual(item["bind_ip"], "127.0.0.1")
                    if item["service"] in ("postgres", "redis", "rustfs") and platform == "macos":
                        self.assertFalse(item["active"])
                self.assertEqual(compose_gen.render_ports_override(st), "")

        st_ext = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "access.bind_ip": "0.0.0.0",
            },
            environ={},
        )
        ext_map = {item["key"]: item for item in schema.validate_port_bindings(st_ext)}
        for internal_key in ("ports.postgres", "ports.redis", "ports.rustfs_api", "ports.mega2_http", "ports.web", "ports.collab"):
            self.assertEqual(ext_map[internal_key]["bind_ip"], "127.0.0.1")
        for gw_key in ("ports.gateway_web", "ports.gateway_git", "ports.gateway_object"):
            self.assertEqual(ext_map[gw_key]["bind_ip"], "0.0.0.0")

    def test_dl25_compose_override_tag_replaces_base_ports_without_residue(self):
        has_docker = _compose_available()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1. Linux megaui: override postgres, redis, rustfs_api + rustfs_console, and host-network services
            lin_megaui_tpl = STAGE / "linux-megaui-compose.yml"
            lin_megaui_base = _compose_config_json(lin_megaui_tpl) if has_docker else compose_gen._default_base_compose_config("linux", "megaui")
            st_lin_megaui = schema.load_state(
                cli_values={
                    "deployment.platform": "linux",
                    "deployment.mode": "megaui",
                    "ssh.enabled": True,
                    "ports.mega2_http": 19000,
                    "ports.mega2_ssh": 12222,
                    "ports.web": 17001,
                    "ports.collab": 17002,
                    "ports.postgres": 25433,
                    "ports.redis": 26380,
                    "ports.rustfs_api": 39000,
                    "ports.rustfs_console": 39001,
                },
                environ={},
            )
            ov_lin_megaui = tmp_dir / "lin-megaui-ov.yml"
            ov_lin_megaui_txt = compose_gen.render_ports_override(st_lin_megaui, config=lin_megaui_base)
            self.assertIn("ports: !override", ov_lin_megaui_txt)
            self.assertNotIn("15433", ov_lin_megaui_txt)
            self.assertNotIn("16380", ov_lin_megaui_txt)
            self.assertNotIn("29000", ov_lin_megaui_txt)
            ov_lin_megaui.write_text(ov_lin_megaui_txt, encoding="utf-8")

            if has_docker:
                merged_lin_megaui = _compose_config_json(lin_megaui_tpl, ov_lin_megaui)["services"]
            else:
                merged_lin_megaui = _offline_apply_override(
                    lin_megaui_base, compose_gen.ports_override_model(st_lin_megaui, config=lin_megaui_base)
                )["services"]
            self.assertEqual(
                merged_lin_megaui["postgres"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "25433", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_lin_megaui["redis"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "26380", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_lin_megaui["rustfs"]["ports"],
                [
                    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "39000", "protocol": "tcp"},
                    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 9001, "published": "39001", "protocol": "tcp"},
                ],
            )
            self.assertNotIn("ports", merged_lin_megaui["mega2"])
            self.assertEqual(
                merged_lin_megaui["mega2"]["command"],
                ["service", "multi", "http", "ssh", "--host", "127.0.0.1", "-p", "19000", "--ssh-port", "12222"],
            )
            self.assertEqual(
                merged_lin_megaui["mega2"]["healthcheck"]["test"],
                ["CMD", "curl", "-fsS", "http://127.0.0.1:19000/api/openapi.json"],
            )
            self.assertEqual(merged_lin_megaui["megaui-next"]["environment"]["PORT"], "17001")
            self.assertIn("127.0.0.1:17001/api/health", " ".join(merged_lin_megaui["megaui-next"]["healthcheck"]["test"]))
            self.assertEqual(merged_lin_megaui["megaui-collab"]["environment"]["MEGA_COLLAB_PORT"], "17002")
            self.assertEqual(
                merged_lin_megaui["megaui-collab"]["healthcheck"]["test"],
                ["CMD", "wget", "-qO-", "http://127.0.0.1:17002/health"],
            )

            # 2. Linux storage-only: postgres / redis / rustfs replaced cleanly without old 15433/16380/29000
            lin_sto_tpl = STAGE / "linux-storage-only-compose.yml"
            lin_sto_base = _compose_config_json(lin_sto_tpl) if has_docker else compose_gen._default_base_compose_config("linux", "storage-only")
            st_lin_sto = schema.load_state(
                cli_values={
                    "deployment.platform": "linux",
                    "deployment.mode": "storage-only",
                    "ports.postgres": 25434,
                    "ports.redis": 26381,
                    "ports.rustfs_api": 39002,
                    "ports.mega2_http": 19001,
                },
                environ={},
            )
            ov_lin_sto = tmp_dir / "lin-sto-ov.yml"
            ov_lin_sto_txt = compose_gen.render_ports_override(st_lin_sto, config=lin_sto_base)
            self.assertIn("ports: !override", ov_lin_sto_txt)
            ov_lin_sto.write_text(ov_lin_sto_txt, encoding="utf-8")

            if has_docker:
                merged_lin_sto = _compose_config_json(lin_sto_tpl, ov_lin_sto)["services"]
            else:
                merged_lin_sto = _offline_apply_override(
                    lin_sto_base, compose_gen.ports_override_model(st_lin_sto, config=lin_sto_base)
                )["services"]
            self.assertEqual(
                merged_lin_sto["postgres"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "25434", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_lin_sto["rustfs"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "39002", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_lin_sto["mega2"]["command"],
                ["service", "http", "--host", "127.0.0.1", "-p", "19001"],
            )
            self.assertEqual(
                merged_lin_sto["mega2"]["healthcheck"]["test"],
                ["CMD", "curl", "-fsS", "http://127.0.0.1:19001/api/openapi.json"],
            )

            # 3. macOS OrbStack megaui: bridge ports + ssh + explicit DB/Redis/RustFS publish + gateway nginx
            mac_megaui_tpl = STAGE / "macos-orbstack-megaui-compose.yml"
            mac_megaui_base = _compose_config_json(mac_megaui_tpl) if has_docker else compose_gen._default_base_compose_config("macos", "megaui")
            st_mac_megaui = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "megaui",
                    "access.scope": "external",
                    "access.bind_ip": "192.0.2.24",
                    "ssh.enabled": True,
                    "ports.mega2_http": 19002,
                    "ports.mega2_ssh": 12224,
                    "ports.web": 17003,
                    "ports.collab": 17004,
                    "ports.postgres": 25435,
                    "ports.gateway_web": 18443,
                    "ports.gateway_git": 19443,
                    "ports.gateway_object": 20443,
                    "ports.gateway_ssh": 12225,
                },
                environ={},
            )
            ov_mac_megaui = tmp_dir / "mac-megaui-ov.yml"
            ov_mac_megaui_txt = compose_gen.render_ports_override(
                st_mac_megaui,
                config=mac_megaui_base,
                include_gateway=True,
            )
            self.assertIn("ports: !override", ov_mac_megaui_txt)
            ov_mac_megaui.write_text(ov_mac_megaui_txt, encoding="utf-8")

            # Verify nginx override independently of a base nginx definition (merge against base template for non-nginx)
            base_with_stub_gw = tmp_dir / "stub-gw.yml"
            base_with_stub_gw.write_text(
                "services:\n  nginx:\n    image: nginx:stable-alpine\n    ports:\n      - \"127.0.0.1:8443:8443\"\n",
                encoding="utf-8",
            )
            if has_docker:
                merged_mac_megaui = _compose_config_json(mac_megaui_tpl, base_with_stub_gw, ov_mac_megaui)["services"]
            else:
                merged_mac_megaui = _offline_apply_override(
                    mac_megaui_base, compose_gen.ports_override_model(st_mac_megaui, config=mac_megaui_base, include_gateway=True)
                )["services"]
            self.assertEqual(
                merged_mac_megaui["mega2"]["ports"],
                [
                    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "19002", "protocol": "tcp"},
                    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 2222, "published": "12224", "protocol": "tcp"},
                ],
            )
            self.assertEqual(
                merged_mac_megaui["megaui-next"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 7001, "published": "17003", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_mac_megaui["megaui-collab"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 7002, "published": "17004", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_mac_megaui["postgres"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "25435", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_mac_megaui["nginx"]["ports"],
                [
                    {"name": "mega2-gateway-web", "mode": "ingress", "host_ip": "192.0.2.24", "target": 18443, "published": "18443", "protocol": "tcp"},
                    {"name": "mega2-gateway-git", "mode": "ingress", "host_ip": "192.0.2.24", "target": 19443, "published": "19443", "protocol": "tcp"},
                    {"name": "mega2-gateway-object", "mode": "ingress", "host_ip": "192.0.2.24", "target": 20443, "published": "20443", "protocol": "tcp"},
                    {"name": "mega2-gateway-ssh", "mode": "ingress", "host_ip": "192.0.2.24", "target": 12225, "published": "12225", "protocol": "tcp"},
                ],
            )

            # 4. macOS OrbStack storage-only: mega2 port override replaces 9000 without residue
            mac_sto_tpl = STAGE / "macos-orbstack-storage-only-compose.yml"
            mac_sto_base = _compose_config_json(mac_sto_tpl) if has_docker else compose_gen._default_base_compose_config("macos", "storage-only")
            st_mac_sto = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "storage-only",
                    "ports.mega2_http": 19005,
                },
                environ={},
            )
            ov_mac_sto = tmp_dir / "mac-sto-ov.yml"
            ov_mac_sto.write_text(compose_gen.render_ports_override(st_mac_sto, config=mac_sto_base), encoding="utf-8")
            if has_docker:
                merged_mac_sto = _compose_config_json(mac_sto_tpl, ov_mac_sto)["services"]
            else:
                merged_mac_sto = _offline_apply_override(
                    mac_sto_base, compose_gen.ports_override_model(st_mac_sto, config=mac_sto_base)
                )["services"]
            self.assertEqual(
                merged_mac_sto["mega2"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "19005", "protocol": "tcp"}],
            )

    def test_dl25_active_port_collision_rejected_pre_write_with_conflicting_keys(self):
        with self.assertRaises(schema.ConfigError) as ctx:
            schema.load_state(
                cli_values={
                    "deployment.platform": "linux",
                    "deployment.mode": "megaui",
                    "ports.postgres": 25433,
                    "ports.redis": 25433,
                },
                environ={},
            )
        self.assertEqual(ctx.exception.code, "PORT_CONFLICT")
        self.assertIn("ports.postgres", ctx.exception.message)
        self.assertIn("ports.redis", ctx.exception.message)
        self.assertIn("25433", ctx.exception.message)

        # Wildcard 0.0.0.0 gateway bind colliding with loopback 127.0.0.1 internal role
        with self.assertRaises(schema.ConfigError) as ctx_wild:
            schema.load_state(
                cli_values={
                    "deployment.platform": "linux",
                    "deployment.mode": "megaui",
                    "access.scope": "external",
                    "access.bind_ip": "0.0.0.0",
                    "ports.gateway_git": 9000,
                    "ports.mega2_http": 9000,
                },
                environ={},
            )
        self.assertEqual(ctx_wild.exception.code, "PORT_CONFLICT")
        self.assertIn("ports.mega2_http", ctx_wild.exception.message)
        self.assertIn("ports.gateway_git", ctx_wild.exception.message)

        # Swapping two active ports cleanly succeeds; distinct non-wildcard IPs on same port succeed
        swapped = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "ports.postgres": 16380,
                "ports.redis": 15433,
            },
            environ={},
        )
        self.assertEqual(swapped["values"]["ports.postgres"], 16380)
        self.assertEqual(swapped["values"]["ports.redis"], 15433)

        distinct_ip_state = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "access.bind_ip": "192.0.2.24",
                "ssh.enabled": True,
                "ports.mega2_ssh": 2222,
                "ports.gateway_ssh": 2222,
            },
            environ={},
        )
        distinct_bindings = {b["key"]: b for b in schema.validate_port_bindings(distinct_ip_state)}
        self.assertEqual(distinct_bindings["ports.mega2_ssh"]["bind_ip"], "127.0.0.1")
        self.assertEqual(distinct_bindings["ports.gateway_ssh"]["bind_ip"], "192.0.2.24")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tmp_dir.chmod(0o700)
            ov_dest = tmp_dir / "should-not-exist.yml"
            proc_cg = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(COMPOSE_GEN_PY),
                    "ports-override",
                    "-",
                    str(ov_dest),
                    "--platform",
                    "linux",
                    "--mode",
                    "megaui",
                    "--set",
                    "ports.web=18000",
                    "--set",
                    "ports.collab=18000",
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc_cg.returncode, 0)
            self.assertFalse(ov_dest.exists())
            err_doc = json.loads(proc_cg.stderr)["error"]
            self.assertEqual(err_doc["code"], "PORT_CONFLICT")
            self.assertIn("ports.web", err_doc["message"])
            self.assertIn("ports.collab", err_doc["message"])

            dep_dir = tmp_dir / "deploy"
            proc_sh = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "--non-interactive",
                    "--set",
                    f"deployment.deploy_dir={dep_dir}",
                    "--set",
                    "ports.web=18001",
                    "--set",
                    "ports.collab=18001",
                ],
                env=_clean_env(tmp_dir),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_sh.returncode, 2, proc_sh.stderr)
            self.assertFalse(dep_dir.exists())
            sh_err = json.loads(proc_sh.stderr)["error"]
            self.assertEqual(sh_err["code"], "PORT_CONFLICT")
            self.assertIn("ports.web", sh_err["message"])
            self.assertIn("ports.collab", sh_err["message"])

    def test_dl25_inactive_roles_excluded_from_collision_detection(self):
        # storage-only ignores ports.web, ports.collab, and ports.gateway_web
        st_sto = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "storage-only",
                "ports.mega2_http": 7001,
                "ports.web": 7001,
                "ports.collab": 7001,
                "ports.rustfs_api": 8443,
                "ports.gateway_web": 8443,
            },
            environ={},
        )
        sto_map = {b["key"]: b for b in schema.validate_port_bindings(st_sto)}
        self.assertFalse(sto_map["ports.web"]["active"])
        self.assertFalse(sto_map["ports.collab"]["active"])
        self.assertFalse(sto_map["ports.gateway_web"]["active"])
        self.assertTrue(sto_map["ports.mega2_http"]["active"])

        # local ignores gateway_*; ssh.enabled=False ignores mega2_ssh / gateway_ssh
        st_local = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "local",
                "ssh.enabled": False,
                "ports.mega2_http": 8443,
                "ports.gateway_web": 8443,
                "ports.web": 2222,
                "ports.mega2_ssh": 2222,
                "ports.gateway_ssh": 2222,
            },
            environ={},
        )
        loc_map = {b["key"]: b for b in schema.validate_port_bindings(st_local)}
        self.assertFalse(loc_map["ports.gateway_web"]["active"])
        self.assertFalse(loc_map["ports.mega2_ssh"]["active"])
        self.assertFalse(loc_map["ports.gateway_ssh"]["active"])

        # external ignores rustfs_console (local-only debug console)
        st_ext = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "ports.mega2_http": 29001,
                "ports.rustfs_console": 29001,
            },
            environ={},
        )
        ext_map = {b["key"]: b for b in schema.validate_port_bindings(st_ext)}
        self.assertFalse(ext_map["ports.rustfs_console"]["active"])

        # macOS default excludes unconfigured postgres/redis/rustfs_api, but activates if explicitly set
        st_mac = schema.load_state(
            cli_values={
                "deployment.platform": "macos",
                "deployment.mode": "megaui",
                "ports.mega2_http": 15433,
            },
            environ={},
        )
        mac_map = {b["key"]: b for b in schema.validate_port_bindings(st_mac)}
        self.assertFalse(mac_map["ports.postgres"]["active"])

        with self.assertRaises(schema.ConfigError) as ctx_mac:
            schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "megaui",
                    "ports.mega2_http": 15433,
                    "ports.postgres": 15433,
                },
                environ={},
            )
        self.assertEqual(ctx_mac.exception.code, "PORT_CONFLICT")

    def test_dl25_ssh_internal_and_gateway_separation_and_legacy_alias(self):
        # Local SSH enabled uses 2222 (or legacy MEGA2_SSH_PORT) directly on loopback
        st_local = schema.load_state(
            cli_values={"deployment.platform": "linux", "deployment.mode": "megaui"},
            environ={"MEGA2_SSH_ENABLED": "true", "MEGA2_SSH_PORT": "2322"},
        )
        loc_map = {b["key"]: b for b in schema.validate_port_bindings(st_local)}
        self.assertTrue(loc_map["ports.mega2_ssh"]["active"])
        self.assertFalse(loc_map["ports.gateway_ssh"]["active"])
        self.assertEqual(loc_map["ports.mega2_ssh"]["host_port"], 2322)
        self.assertEqual(loc_map["ports.mega2_ssh"]["bind_ip"], "127.0.0.1")

        # External SSH separates internal mega2_ssh to 12222 (or 12223 if gateway_ssh == 12222)
        st_ext = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "access.bind_ip": "127.0.0.1",
                "ssh.enabled": True,
            },
            environ={},
        )
        ext_map = {b["key"]: b for b in schema.validate_port_bindings(st_ext)}
        self.assertEqual(ext_map["ports.gateway_ssh"]["host_port"], 2222)
        self.assertEqual(ext_map["ports.mega2_ssh"]["host_port"], 12222)

        st_ext_12222 = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "access.bind_ip": "127.0.0.1",
                "ssh.enabled": True,
                "ports.gateway_ssh": 12222,
            },
            environ={},
        )
        ext_12222_map = {b["key"]: b for b in schema.validate_port_bindings(st_ext_12222)}
        self.assertEqual(ext_12222_map["ports.gateway_ssh"]["host_port"], 12222)
        self.assertEqual(ext_12222_map["ports.mega2_ssh"]["host_port"], 12223)

        # CLI ports.gateway_ssh overrides env MEGA2_SSH_PORT cleanly
        st_prec = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "access.bind_ip": "192.0.2.24",
                "ssh.enabled": True,
                "ports.gateway_ssh": 2444,
            },
            environ={"MEGA2_SSH_PORT": "2333"},
        )
        prec_map = {b["key"]: b for b in schema.validate_port_bindings(st_prec)}
        self.assertEqual(prec_map["ports.gateway_ssh"]["host_port"], 2444)

    def test_dl25_noninteractive_out_of_range_ports_exit_nonzero_pre_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tmp_dir.chmod(0o700)
            for idx, (key, bad_val) in enumerate(
                (
                    ("ports.postgres", "0"),
                    ("ports.redis", "-1"),
                    ("ports.mega2_http", "-999"),
                    ("ports.web", "80"),
                    ("ports.collab", "1023"),
                    ("ports.rustfs_api", "65536"),
                )
            ):
                with self.subTest(key=key, bad_val=bad_val):
                    dep_dir = tmp_dir / f"dep-{idx}"
                    ov_dest = tmp_dir / f"ov-{idx}.yml"
                    proc_sh = subprocess.run(
                        [
                            "bash",
                            str(SCRIPT),
                            "--non-interactive",
                            "--set",
                            f"deployment.deploy_dir={dep_dir}",
                            "--set",
                            f"{key}={bad_val}",
                        ],
                        env=_clean_env(tmp_dir),
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(proc_sh.returncode, 0, proc_sh.stderr)
                    self.assertEqual(proc_sh.returncode, 2)
                    self.assertFalse(dep_dir.exists())
                    self.assertEqual(json.loads(proc_sh.stderr)["error"]["code"], "INVALID_VALUE")

                    proc_cg = subprocess.run(
                        [
                            sys.executable,
                            "-I",
                            "-B",
                            str(COMPOSE_GEN_PY),
                            "ports-override",
                            "-",
                            str(ov_dest),
                            "--set",
                            f"{key}={bad_val}",
                        ],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(proc_cg.returncode, 2)
                    self.assertFalse(ov_dest.exists())
                    self.assertEqual(json.loads(proc_cg.stderr)["error"]["code"], "INVALID_VALUE")

    def test_dl25_performance_budget_under_40ms_and_root_templates_unmodified(self):
        state = schema.load_state(
            cli_values={
                "deployment.platform": "linux",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "access.bind_ip": "192.0.2.24",
                "ssh.enabled": True,
                "ports.mega2_http": 19000,
                "ports.mega2_ssh": 12222,
                "ports.web": 17001,
                "ports.collab": 17002,
                "ports.postgres": 25433,
                "ports.redis": 26380,
                "ports.rustfs_api": 39000,
                "ports.gateway_web": 18443,
                "ports.gateway_git": 19443,
                "ports.gateway_object": 20443,
                "ports.gateway_ssh": 2222,
            },
            environ={},
        )
        base_cfg = compose_gen._default_base_compose_config("linux", "megaui")
        compose_gen.render_ports_override(state, config=base_cfg, include_gateway=True)

        iterations = 20
        start = time.perf_counter()
        for _ in range(iterations):
            rendered = compose_gen.render_ports_override(state, config=base_cfg, include_gateway=True)
            self.assertIn("ports: !override", rendered)
        elapsed_ms = ((time.perf_counter() - start) / iterations) * 1000.0
        self.assertLess(elapsed_ms, 40.0, f"11-role matrix + !override render took {elapsed_ms:.2f}ms >= 40ms")

        for tpl_name in compose_gen.ROOT_COMPOSE_NAMES:
            with self.assertRaises(schema.ConfigError) as ctx:
                compose_gen.write_generated(STAGE / tpl_name, "services: {}\n")
            self.assertEqual(ctx.exception.code, "ROOT_COMPOSE_IMMUTABLE")

    def test_dl25_state_json_saved_format_and_ssh_precedence_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tmp_dir.chmod(0o700)

            # 1. Versioned save_state format (schema_version=1, no value_states/provenance)
            saved_path = tmp_dir / "deploy-state.json"
            saved_state = schema.load_state(
                cli_values={"deployment.platform": "linux", "ports.postgres": 25433},
                environ={},
            )
            schema.save_state(saved_state, saved_path)
            saved_raw = saved_path.read_text(encoding="utf-8")
            self.assertEqual(json.loads(saved_raw)["schema_version"], 1)

            for args in (
                ["validate-ports", "--state-json", str(saved_path), "--set", "ports.redis=25433"],
                ["validate-ports", "--state-json", "/dev/stdin", "--set", "ports.redis=25433"],
                ["ports-override", "-", str(tmp_dir / "no-write-1.yml"), "--state-json", str(saved_path), "--set", "ports.redis=25433"],
                ["ports-override", "-", str(tmp_dir / "no-write-2.yml"), "--state-json", "-", "--set", "ports.redis=25433"],
            ):
                st_idx = args.index("--state-json")
                stdin_payload = saved_raw if args[st_idx + 1] in ("/dev/stdin", "-") else None
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), *args],
                    input=stdin_payload,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                err_doc = json.loads(proc.stderr)["error"]
                self.assertEqual(err_doc["code"], "PORT_CONFLICT")
                self.assertIn("ports.postgres", err_doc["message"])
                self.assertIn("ports.redis", err_doc["message"])
            self.assertFalse((tmp_dir / "no-write-1.yml").exists())
            self.assertFalse((tmp_dir / "no-write-2.yml").exists())

            # Non-conflicting saved port is honored when rendering ports-override
            ok_ov = tmp_dir / "saved-ok.yml"
            proc_ok = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(COMPOSE_GEN_PY),
                    "ports-override",
                    "-",
                    str(ok_ov),
                    "--state-json",
                    str(saved_path),
                    "--set",
                    "ports.redis=26380",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)
            self.assertEqual(proc_ok.stdout.strip(), "changed")
            ov_txt = ok_ov.read_text(encoding="utf-8")
            self.assertIn('"127.0.0.1:25433:5432"', ov_txt)
            self.assertIn('"127.0.0.1:26380:6379"', ov_txt)

            # 2. Invalid --state-json documents rejected pre-write with ConfigError JSON
            bad_cases = (
                ("bad-json.json", "{not-json", "INVALID_SAVED_STATE"),
                ("bad-list.json", "[1, 2]", "INVALID_SAVED_STATE"),
                ("bad-ver.json", '{"schema_version": 2, "values": {}}', "INVALID_SAVED_STATE"),
                ("bad-extra.json", '{"schema_version": 1, "values": {}, "extra": 1}', "INVALID_SAVED_STATE"),
                ("bad-unknown.json", '{"schema_version": 1, "values": {"unknown.port": 9000}}', "UNKNOWN_SAVED_OPTION"),
                ("bad-nonpersist.json", '{"schema_version": 1, "values": {"deployment.dry_run": true}}', "UNKNOWN_SAVED_OPTION"),
                ("bad-doc-meta.json", '{"values": {}, "value_states": "invalid"}', "INVALID_SAVED_STATE"),
            )
            for fname, payload, exp_code in bad_cases:
                bad_p = tmp_dir / fname
                bad_p.write_text(payload, encoding="utf-8")
                no_dest = tmp_dir / f"nope-{fname}.yml"
                proc_bad = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", "-", str(no_dest), "--state-json", str(bad_p)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc_bad.returncode, 2, fname)
                self.assertFalse(no_dest.exists(), fname)
                self.assertEqual(json.loads(proc_bad.stderr)["error"]["code"], exp_code)

            # 3. Full state_document round-trip preserves local and external SSH alias precedence
            st_local = schema.load_state(
                config_values={"ports.mega2_ssh": 3333},
                cli_values={"ssh.enabled": True, "ssh.port": 4444},
                environ={},
            )
            doc_local = schema.state_document(st_local, redact=True)
            doc_local_p = tmp_dir / "doc-local.json"
            doc_local_p.write_text(json.dumps(doc_local), encoding="utf-8")

            p_loc = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--state-json", str(doc_local_p)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_loc.returncode, 0, p_loc.stderr)
            loc_map = {item["key"]: item for item in json.loads(p_loc.stdout)["bindings"]}
            self.assertEqual(loc_map["ports.mega2_ssh"]["host_port"], 4444)

            # New CLI override beats imported higher-provenance alias
            p_loc_cli = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--state-json", str(doc_local_p), "--set", "ports.mega2_ssh=5555"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_loc_cli.returncode, 0, p_loc_cli.stderr)
            loc_cli_map = {item["key"]: item for item in json.loads(p_loc_cli.stdout)["bindings"]}
            self.assertEqual(loc_cli_map["ports.mega2_ssh"]["host_port"], 5555)

            st_ext = schema.load_state(
                config_values={"access.scope": "external", "access.bind_ip": "192.0.2.24", "ports.gateway_ssh": 2333},
                cli_values={"ssh.enabled": True, "ssh.port": 2444},
                environ={},
            )
            doc_ext = schema.state_document(st_ext, redact=True)
            doc_ext_p = tmp_dir / "doc-ext.json"
            doc_ext_p.write_text(json.dumps(doc_ext), encoding="utf-8")

            p_ext = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--state-json", str(doc_ext_p)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_ext.returncode, 0, p_ext.stderr)
            ext_map = {item["key"]: item for item in json.loads(p_ext.stdout)["bindings"]}
            self.assertEqual(ext_map["ports.gateway_ssh"]["host_port"], 2444)
            self.assertEqual(ext_map["ports.mega2_ssh"]["host_port"], 12222)

            p_ext_cli = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--state-json", str(doc_ext_p), "--set", "ports.gateway_ssh=2555"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_ext_cli.returncode, 0, p_ext_cli.stderr)
            ext_cli_map = {item["key"]: item for item in json.loads(p_ext_cli.stdout)["bindings"]}
            self.assertEqual(ext_cli_map["ports.gateway_ssh"]["host_port"], 2555)

            # 4. Partial or incoherent metadata rejected fail-closed even alongside a valid --set change
            partial_cases = (
                ("partial-prov.json", '{"values": {"ports.postgres": 0}, "provenance": {}}'),
                ("partial-vstates.json", '{"values": {"ports.postgres": 25433, "ports.redis": 25433}, "value_states": {}}'),
                ("mismatch-keys.json", '{"values": {"ports.postgres": 25433}, "value_states": {}, "provenance": {}}'),
                ("auto-bad-val.json", '{"values": {"ports.postgres": 0}, "value_states": {"ports.postgres": "auto"}, "provenance": {"ports.postgres": "default"}}'),
                ("auto-bad-prov.json", '{"values": {"ports.postgres": 25433}, "value_states": {"ports.postgres": "auto"}, "provenance": {"ports.postgres": "cli"}}'),
                ("values-extra-key.json", '{"values": {"ports.postgres": 25433}, "extra": 1}'),
            )
            for fname, payload in partial_cases:
                p_file = tmp_dir / fname
                p_file.write_text(payload, encoding="utf-8")
                no_dest = tmp_dir / f"no-{fname}.yml"
                p_val = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--state-json", str(p_file), "--platform", "linux", "--set", "ports.web=17001"],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_val.returncode, 2, fname)
                self.assertEqual(json.loads(p_val.stderr)["error"]["code"], "INVALID_SAVED_STATE" if "auto-bad-val" not in fname else "INVALID_VALUE")
                p_ov = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", "-", str(no_dest), "--state-json", str(p_file), "--platform", "linux", "--set", "ports.web=17001"],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_ov.returncode, 2, fname)
                self.assertFalse(no_dest.exists(), fname)

            # 5. Versioned v1 save_state/reload preserves SSH precedence in both scopes and both directions
            v1_cases = (
                ("local", {"ports.mega2_ssh": 3333}, {"ssh.enabled": True, "ssh.port": 4444}, "ports.mega2_ssh", 4444, "ports.mega2_ssh", 5555),
                ("local", {"ssh.port": 4444}, {"ssh.enabled": True, "ports.mega2_ssh": 3333}, "ports.mega2_ssh", 3333, "ssh.port", 5556),
                ("external", {"access.scope": "external", "access.bind_ip": "192.0.2.24", "ports.gateway_ssh": 2333, "ports.mega2_ssh": 12224}, {"ssh.enabled": True, "ssh.port": 2444}, "ports.gateway_ssh", 2444, "ports.gateway_ssh", 2555),
                ("external", {"access.scope": "external", "access.bind_ip": "192.0.2.24", "ssh.port": 2444}, {"ssh.enabled": True, "ports.gateway_ssh": 2333}, "ports.gateway_ssh", 2333, "ssh.port", 2556),
            )
            for idx, (scope_val, cfg_vals, cli_vals, target_k, exp_port, override_k, override_port) in enumerate(v1_cases):
                v1_st = schema.load_state(config_values=cfg_vals, cli_values=cli_vals, environ={})
                v1_path = tmp_dir / f"v1-ssh-{idx}.json"
                schema.save_state(v1_st, v1_path)
                reloaded = schema.load_state(saved_path=v1_path, environ={})
                r_map = {b["key"]: b for b in schema.validate_port_bindings(reloaded)}
                self.assertEqual(r_map[target_k]["host_port"], exp_port, f"case {idx} reload")

                p_v1 = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--state-json", str(v1_path)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_v1.returncode, 0, p_v1.stderr)
                s_map = {b["key"]: b for b in json.loads(p_v1.stdout)["bindings"]}
                self.assertEqual(s_map[target_k]["host_port"], exp_port, f"case {idx} cli")

                p_v1_ov = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--state-json", str(v1_path), "--set", f"{override_k}={override_port}"],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_v1_ov.returncode, 0, p_v1_ov.stderr)
                ov_map = {b["key"]: b for b in json.loads(p_v1_ov.stdout)["bindings"]}
                self.assertEqual(ov_map[target_k]["host_port"], override_port, f"case {idx} override")

    def test_dl25_disabling_last_published_role_clears_ports_and_releases_port(self):
        has_docker = _compose_available()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            mac_tpl = STAGE / "macos-orbstack-megaui-compose.yml"
            base = _compose_config_json(mac_tpl) if has_docker else compose_gen._default_base_compose_config("macos", "megaui")

            # Step 1: local scope publishes rustfs console on 39001
            st1 = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "megaui",
                    "access.scope": "local",
                    "ports.rustfs_console": 39001,
                },
                environ={},
            )
            ov1 = tmp_dir / "ov1.yml"
            ov1.write_text(compose_gen.render_ports_override(st1, config=base), encoding="utf-8")
            if has_docker:
                merged1 = _compose_config_json(mac_tpl, ov1)
            else:
                merged1 = _offline_apply_override(base, compose_gen.ports_override_model(st1, config=base))
            self.assertEqual(
                merged1["services"]["rustfs"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 9001, "published": "39001", "protocol": "tcp"}],
            )

            # Step 2: external scope disables rustfs console (no rustfs bindings left) and reuses 39001 on mega2
            st2 = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "megaui",
                    "access.scope": "external",
                    "ports.mega2_http": 39001,
                },
                environ={},
            )
            ov2_txt = compose_gen.render_ports_override(st2, config=merged1)
            self.assertIn("ports: !override []", ov2_txt)
            ov2 = tmp_dir / "ov2.yml"
            ov2.write_text(ov2_txt, encoding="utf-8")
            if has_docker:
                merged2 = _compose_config_json(mac_tpl, ov1, ov2)
            else:
                merged2 = _offline_apply_override(merged1, compose_gen.ports_override_model(st2, config=merged1))
            self.assertIsNone(merged2["services"]["rustfs"].get("ports"))
            self.assertEqual(
                merged2["services"]["mega2"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "39001", "protocol": "tcp"}],
            )

            # Step 2b: Target-only rustfs publication ("9001") is cleared cleanly under external scope
            target_only_rustfs = {
                "services": {
                    "rustfs": {"ports": [{"mode": "ingress", "target": 9001, "protocol": "tcp"}]},
                    "mega2": merged1["services"]["mega2"],
                    "megaui-next": merged1["services"]["megaui-next"],
                    "megaui-collab": merged1["services"]["megaui-collab"],
                }
            }
            if has_docker:
                t_only_file = tmp_dir / "target-only-rustfs.yml"
                t_only_file.write_text("services:\n  rustfs:\n    ports:\n      - \"9001\"\n", encoding="utf-8")
                t_only_base = _compose_config_json(mac_tpl, t_only_file)
                ov_t_txt = compose_gen.render_ports_override(st2, config=t_only_base)
                self.assertIn("ports: !override []", ov_t_txt)
                ov_t = tmp_dir / "ov-target-only.yml"
                ov_t.write_text(ov_t_txt, encoding="utf-8")
                merged_t = _compose_config_json(mac_tpl, t_only_file, ov_t)
                self.assertIsNone(merged_t["services"]["rustfs"].get("ports"))
            else:
                self.assertIn("ports: !override []", compose_gen.render_ports_override(st2, config=target_only_rustfs))

            # Unrelated custom port target (9999) on rustfs is preserved while managed target 9001 is cleared
            merged_custom = {
                "services": {
                    "rustfs": {
                        "ports": [
                            {"host_ip": "127.0.0.1", "published": "39001", "target": 9001},
                            {"host_ip": "127.0.0.1", "published": "9999", "target": 9999},
                        ]
                    },
                    "mega2": merged1["services"]["mega2"],
                    "megaui-next": merged1["services"]["megaui-next"],
                    "megaui-collab": merged1["services"]["megaui-collab"],
                }
            }
            ov_custom_txt = compose_gen.render_ports_override(st2, config=merged_custom)
            self.assertIn('- "127.0.0.1:9999:9999"', ov_custom_txt)
            self.assertNotIn("39001:9001", ov_custom_txt)

            # Raw integer port entry [9001] equals normalized long-syntax/string and clears to !override [] via CLI
            raw_int_base = {"services": {"rustfs": {"image": "rustfs/rustfs", "ports": [9001]}}}
            long_base = {"services": {"rustfs": {"ports": [{"mode": "ingress", "target": 9001, "protocol": "tcp"}]}}}
            str_int_base = {"services": {"rustfs": {"ports": ["9001"]}}}
            self.assertEqual(
                compose_gen.ports_override_model(st2, config=raw_int_base),
                compose_gen.ports_override_model(st2, config=long_base),
            )
            self.assertEqual(
                compose_gen.ports_override_model(st2, config=raw_int_base),
                compose_gen.ports_override_model(st2, config=str_int_base),
            )
            raw_int_p = tmp_dir / "raw-int-rustfs.json"
            raw_int_out = tmp_dir / "raw-int-ov.yml"
            raw_int_p.write_text(json.dumps(raw_int_base), encoding="utf-8")
            p_raw_int = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(raw_int_p), str(raw_int_out), "--platform", "macos", "--scope", "external"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_raw_int.returncode, 0, p_raw_int.stderr)
            self.assertEqual(p_raw_int.stdout, "changed\n")
            self.assertIn("ports: !override []", raw_int_out.read_text(encoding="utf-8"))

            # Unrelated raw integer target 9999 is preserved while managed 9001 is cleared; [9999] alone is unchanged
            raw_int_mixed = {"services": {"rustfs": {"ports": [9001, 9999]}}}
            ov_mixed_txt = compose_gen.render_ports_override(st2, config=raw_int_mixed)
            self.assertIn("ports: !override", ov_mixed_txt)
            self.assertIn("target: 9999", ov_mixed_txt)
            self.assertIn('protocol: "tcp"', ov_mixed_txt)
            self.assertIn('mode: "ingress"', ov_mixed_txt)
            self.assertNotIn("9001", ov_mixed_txt)
            self.assertEqual(
                compose_gen.render_ports_override(st2, config={"services": {"rustfs": {"ports": [9999]}}}),
                "",
            )

            # Step 3: SSH transition True -> False on macOS clears 2222 and reverts mega2 command
            st_ssh_on = schema.load_state(
                cli_values={"deployment.platform": "macos", "deployment.mode": "megaui", "ssh.enabled": True},
                environ={},
            )
            ov_ssh_on = tmp_dir / "ssh-on.yml"
            ov_ssh_on.write_text(compose_gen.render_ports_override(st_ssh_on, config=base), encoding="utf-8")
            if has_docker:
                merged_ssh_on = _compose_config_json(mac_tpl, ov_ssh_on)
            else:
                merged_ssh_on = _offline_apply_override(base, compose_gen.ports_override_model(st_ssh_on, config=base))

            st_ssh_off = schema.load_state(
                cli_values={"deployment.platform": "macos", "deployment.mode": "megaui", "ssh.enabled": False},
                environ={},
            )
            ov_ssh_off = tmp_dir / "ssh-off.yml"
            ov_ssh_off_txt = compose_gen.render_ports_override(st_ssh_off, config=merged_ssh_on)
            self.assertIn("ports: !override", ov_ssh_off_txt)
            ov_ssh_off.write_text(ov_ssh_off_txt, encoding="utf-8")
            if has_docker:
                merged_ssh_off = _compose_config_json(mac_tpl, ov_ssh_on, ov_ssh_off)
            else:
                merged_ssh_off = _offline_apply_override(
                    merged_ssh_on, compose_gen.ports_override_model(st_ssh_off, config=merged_ssh_on)
                )
            self.assertEqual(
                merged_ssh_off["services"]["mega2"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "9000", "protocol": "tcp"}],
            )
            self.assertEqual(
                merged_ssh_off["services"]["mega2"]["command"],
                ["service", "http", "--host", "0.0.0.0", "-p", "8000"],
            )

            # Step 4: Unmanaged port shape sweep (UDP, no host_ip, ephemeral target-only, IPv6, long-syntax)
            lin_tpl = STAGE / "linux-megaui-compose.yml"
            st_pg = schema.load_state(
                cli_values={"deployment.platform": "linux", "deployment.mode": "megaui", "ports.postgres": 25433},
                environ={},
            )
            if has_docker:
                shapes_extra = tmp_dir / "shapes-extra.yml"
                shapes_extra.write_text(
                    "services:\n"
                    "  postgres:\n"
                    "    ports:\n"
                    "      - \"127.0.0.1:9999:9999/udp\"\n"
                    "      - \"127.0.0.1:5432:5432/udp\"\n"
                    "      - \"8080:80\"\n"
                    "      - \"5999\"\n"
                    "      - \"127.0.0.1::5555\"\n"
                    "      - \"[::]:7777:7777\"\n"
                    "      - target: 6667\n"
                    "        published: \"6667\"\n"
                    "        name: web\n"
                    "        app_protocol: http\n",
                    encoding="utf-8",
                )
                lin_shapes_base = _compose_config_json(lin_tpl, shapes_extra)
                ov_pg_txt = compose_gen.render_ports_override(st_pg, config=lin_shapes_base)
                ov_pg = tmp_dir / "ov-pg-shapes.yml"
                ov_pg.write_text(ov_pg_txt, encoding="utf-8")
                merged_pg = _compose_config_json(lin_tpl, shapes_extra, ov_pg)["services"]["postgres"]["ports"]
                self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "25433", "protocol": "tcp"}, merged_pg)
                self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 9999, "published": "9999", "protocol": "udp"}, merged_pg)
                self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "5432", "protocol": "udp"}, merged_pg)
                self.assertIn({"mode": "ingress", "target": 80, "published": "8080", "protocol": "tcp"}, merged_pg)
                self.assertIn({"mode": "ingress", "target": 5999, "protocol": "tcp"}, merged_pg)
                self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5555, "protocol": "tcp"}, merged_pg)
                self.assertIn({"mode": "ingress", "host_ip": "::", "target": 7777, "published": "7777", "protocol": "tcp"}, merged_pg)
                self.assertIn({"name": "web", "mode": "ingress", "target": 6667, "published": "6667", "protocol": "tcp", "app_protocol": "http"}, merged_pg)

            # Direct string-form and dict-form model preservation (split to prevent masking; also verifies offline/IG-6 hosts)
            str_base_cfg = {
                "services": {
                    "postgres": {
                        "ports": [
                            "127.0.0.1:15433:5432",
                            "8080:80",
                            "5999/udp",
                            "127.0.0.1:9998:9998/udp",
                            "127.0.0.1::5555",
                            "[::1]:7778:7778",
                            "127.0.0.1:6670-6672:6670",
                            "6200-6201",
                            "127.0.0.1::5000-5001/udp",
                        ]
                    }
                }
            }
            ov_str_txt = compose_gen.render_ports_override(st_pg, config=str_base_cfg)
            self.assertIn('- "127.0.0.1:25433:5432"', ov_str_txt)
            self.assertIn('- "8080:80"', ov_str_txt)
            self.assertIn('- "127.0.0.1:9998:9998/udp"', ov_str_txt)
            self.assertIn('- "[::1]:7778:7778"', ov_str_txt)
            self.assertIn('- "127.0.0.1:6670-6672:6670"', ov_str_txt)
            self.assertIn('- target: 5999\n        protocol: "udp"', ov_str_txt)
            self.assertIn('- target: 5555\n        host_ip: "127.0.0.1"\n        protocol: "tcp"\n        mode: "ingress"', ov_str_txt)
            self.assertIn('- target: 6200\n        protocol: "tcp"\n        mode: "ingress"', ov_str_txt)
            self.assertIn('- target: 6201\n        protocol: "tcp"\n        mode: "ingress"', ov_str_txt)
            self.assertIn('- target: 5000\n        host_ip: "127.0.0.1"\n        protocol: "udp"\n        mode: "ingress"', ov_str_txt)
            self.assertIn('- target: 5001\n        host_ip: "127.0.0.1"\n        protocol: "udp"\n        mode: "ingress"', ov_str_txt)
            self.assertNotIn("0.0.0.0", ov_str_txt)

            dict_base_cfg = {
                "services": {
                    "postgres": {
                        "ports": [
                            {"target": 5432, "published": "15433", "host_ip": "127.0.0.1"},
                            {"target": 80, "published": "8080"},
                            {"target": 5999},
                            {"target": 5556, "host_ip": "127.0.0.2"},
                            {"target": 9999, "published": "9999", "protocol": "udp", "host_ip": "127.0.0.1"},
                            {"target": 6668, "published": "6668", "mode": "host"},
                            {"target": 6667, "published": "6667", "name": "web", "app_protocol": "http"},
                            {"target": 6671, "published": "6671-6673"},
                            {"target": 9999, "published": "19999", "host_ip": "::1"},
                        ]
                    }
                }
            }
            ov_dict_txt = compose_gen.render_ports_override(st_pg, config=dict_base_cfg)
            self.assertIn('- "127.0.0.1:25433:5432"', ov_dict_txt)
            self.assertIn('- "8080:80"', ov_dict_txt)
            self.assertIn('- "6671-6673:6671"', ov_dict_txt)
            self.assertIn('- "127.0.0.1:9999:9999/udp"', ov_dict_txt)
            self.assertIn('- "[::1]:19999:9999"', ov_dict_txt)
            self.assertIn('- target: 5999\n        protocol: "tcp"\n        mode: "ingress"\n', ov_dict_txt)
            self.assertIn('- target: 5556\n        host_ip: "127.0.0.2"\n        protocol: "tcp"\n        mode: "ingress"', ov_dict_txt)
            self.assertIn('- target: 6668\n        published: "6668"\n        protocol: "tcp"\n        mode: "host"', ov_dict_txt)
            self.assertIn('name: "web"\n        app_protocol: "http"', ov_dict_txt)
            self.assertNotIn("0.0.0.0", ov_dict_txt)

            # Paired range expansion & valid dynamic single-target range handling (real compose config when available)
            range_pg_base = {
                "services": {
                    "postgres": {
                        "image": "postgres:17",
                        "ports": [
                            "127.0.0.1:15433-15434:5432-5433",
                            "127.0.0.1:15435-15436:5432-5433/udp",
                        ],
                    }
                }
            }
            range_pg_p = tmp_dir / "range-pg-base.json"
            range_pg_out = tmp_dir / "range-pg-ov.yml"
            range_pg_p.write_text(json.dumps(range_pg_base), encoding="utf-8")
            p_rng_pg = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(range_pg_p), str(range_pg_out), "--platform", "linux", "--set", "ports.postgres=25433"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_rng_pg.returncode, 0, p_rng_pg.stderr)
            self.assertEqual(p_rng_pg.stdout, "changed\n")
            if has_docker:
                merged_rng_pg = _compose_config_json(range_pg_p, range_pg_out)["services"]["postgres"]["ports"]
            else:
                merged_rng_pg = _offline_apply_override(
                    range_pg_base, compose_gen.ports_override_model(st_pg, config=range_pg_base)
                )["services"]["postgres"]["ports"]
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "25433", "protocol": "tcp"}, merged_rng_pg)
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5433, "published": "15434", "protocol": "tcp"}, merged_rng_pg)
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15435", "protocol": "udp"}, merged_rng_pg)
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5433, "published": "15436", "protocol": "udp"}, merged_rng_pg)
            self.assertNotIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}, merged_rng_pg)

            # Disabling a role whose base uses paired ranges clears managed targets and keeps unrelated ones
            range_rfs_base = {"services": {"rustfs": {"image": "rustfs/rustfs", "ports": ["127.0.0.1:29000-29001:9000-9001"]}}}
            range_rfs_p = tmp_dir / "range-rfs-base.json"
            range_rfs_out = tmp_dir / "range-rfs-ov.yml"
            range_rfs_p.write_text(json.dumps(range_rfs_base), encoding="utf-8")
            p_rng_rfs = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(range_rfs_p), str(range_rfs_out), "--platform", "macos", "--scope", "external"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_rng_rfs.returncode, 0, p_rng_rfs.stderr)
            self.assertEqual(p_rng_rfs.stdout, "changed\n")
            self.assertIn("ports: !override []", range_rfs_out.read_text(encoding="utf-8"))
            if has_docker:
                self.assertIsNone(_compose_config_json(range_rfs_p, range_rfs_out)["services"]["rustfs"].get("ports"))

            ov_rfs_partial = compose_gen.render_ports_override(
                st2,
                config={"services": {"rustfs": {"image": "rustfs/rustfs", "ports": ["127.0.0.1:29000-29002:9000-9002"]}}},
            )
            self.assertIn('- "127.0.0.1:29002:9002"', ov_rfs_partial)
            self.assertNotIn("29000:9000", ov_rfs_partial)
            self.assertNotIn("29001:9001", ov_rfs_partial)

            # Valid dynamic host port range on single container target (managed 5432 replaced, unmanaged 6670 preserved)
            ov_dyn_host = compose_gen.render_ports_override(
                st_pg,
                config={"services": {"postgres": {"ports": ["127.0.0.1:15433-15435:5432", "127.0.0.1:6670-6672:6670"]}}},
            )
            self.assertIn('- "127.0.0.1:25433:5432"', ov_dyn_host)
            self.assertIn('- "127.0.0.1:6670-6672:6670"', ov_dyn_host)
            self.assertNotIn("15433-15435", ov_dyn_host)

            # Direct Python API call rejects invalid base config fail-closed with INVALID_CONFIG
            with self.assertRaises(schema.ConfigError) as direct_api_err:
                compose_gen.ports_override_model(st_pg, config={"services": {}})
            self.assertEqual(direct_api_err.exception.code, "INVALID_CONFIG")

            # Omitted --platform / --mode on macOS base resolves platform/mode cleanly and keeps data services unpublished
            mac_megaui_tpl = STAGE / "macos-orbstack-megaui-compose.yml"
            mac_sto_tpl = STAGE / "macos-orbstack-storage-only-compose.yml"
            lin_megaui_tpl = STAGE / "linux-megaui-compose.yml"
            mac_omit_base = (
                _compose_config_json(mac_megaui_tpl)
                if has_docker
                else compose_gen._default_base_compose_config("macos", "megaui")
            )
            mac_sto_base = (
                _compose_config_json(mac_sto_tpl)
                if has_docker
                else compose_gen._default_base_compose_config("macos", "storage-only")
            )
            lin_full_base = (
                _compose_config_json(lin_megaui_tpl)
                if has_docker
                else compose_gen._default_base_compose_config("linux", "megaui")
            )
            mac_omit_p = tmp_dir / "mac-omit-base.json"
            mac_omit_out = tmp_dir / "mac-omit-ov.yml"
            mac_omit_p.write_text(json.dumps(mac_omit_base), encoding="utf-8")
            p_mac_omit = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(mac_omit_p), str(mac_omit_out), "--set", "ports.mega2_http=19000"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_mac_omit.returncode, 0, p_mac_omit.stderr)
            self.assertEqual(p_mac_omit.stdout, "changed\n")
            if has_docker:
                merged_omit = _compose_config_json(mac_megaui_tpl, mac_omit_out)
            else:
                merged_omit = _offline_apply_override(
                    mac_omit_base,
                    compose_gen.ports_override_model(schema.load_state(cli_values={"ports.mega2_http": 19000}, environ={}), config=mac_omit_base),
                )
            self.assertEqual(
                merged_omit["services"]["mega2"]["ports"],
                [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "19000", "protocol": "tcp"}],
            )
            self.assertEqual(merged_omit["services"]["mega2"]["command"], ["service", "http", "--host", "0.0.0.0", "-p", "8000"])
            self.assertFalse(merged_omit["services"]["postgres"].get("ports"))
            self.assertFalse(merged_omit["services"]["redis"].get("ports"))
            self.assertFalse(merged_omit["services"]["rustfs"].get("ports"))

            mac_omit_15433_out = tmp_dir / "mac-omit-15433-ov.yml"
            p_mac_15433 = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(mac_omit_p), str(mac_omit_15433_out), "--set", "ports.mega2_http=15433"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_mac_15433.returncode, 0, p_mac_15433.stderr)
            self.assertIn("127.0.0.1:15433:8000", mac_omit_15433_out.read_text(encoding="utf-8"))

            mac_sto_p = tmp_dir / "mac-sto-base.json"
            mac_sto_out = tmp_dir / "mac-sto-ov.yml"
            mac_sto_p.write_text(json.dumps(mac_sto_base), encoding="utf-8")
            p_mac_sto = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(mac_sto_p), str(mac_sto_out), "--set", "ports.mega2_http=7001"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_mac_sto.returncode, 0, p_mac_sto.stderr)
            self.assertIn("127.0.0.1:7001:8000", mac_sto_out.read_text(encoding="utf-8"))

            direct_omit_txt = compose_gen.render_ports_override(
                schema.load_state(cli_values={"ports.mega2_http": 19000}, environ={}),
                config=mac_omit_base,
            )
            self.assertIn("127.0.0.1:19000:8000", direct_omit_txt)
            self.assertNotIn("postgres", direct_omit_txt)

            # Contradictory --platform / --mode, ambiguous base without --platform, and mixed host/bridge bases fail closed
            lin_full_p = tmp_dir / "lin-full-base.json"
            lin_full_p.write_text(json.dumps(lin_full_base), encoding="utf-8")
            ambig_p = tmp_dir / "ambig-base.json"
            ambig_p.write_text(json.dumps({"services": {"postgres": {"image": "postgres", "ports": ["127.0.0.1:15433:5432"]}}}), encoding="utf-8")
            mixed_net_p = tmp_dir / "mixed-net-base.json"
            mixed_net_p.write_text(
                json.dumps({"services": {"mega2": {"network_mode": "host"}, "megaui-next": {"ports": ["127.0.0.1:7001:7001"]}}}),
                encoding="utf-8",
            )
            for idx, (cfg_path, bad_flags) in enumerate((
                (mac_omit_p, ["--platform", "linux", "--set", "ports.mega2_http=19000"]),
                (lin_full_p, ["--platform", "macos", "--set", "ports.mega2_http=19000"]),
                (mac_omit_p, ["--platform", "macos", "--mode", "storage-only", "--set", "ports.mega2_http=19000"]),
                (mac_sto_p, ["--platform", "macos", "--mode", "megaui", "--set", "ports.mega2_http=19000"]),
                (ambig_p, ["--set", "ports.postgres=25433"]),
                (mixed_net_p, ["--platform", "linux", "--set", "ports.mega2_http=19000"]),
            )):
                no_c_out = tmp_dir / f"no-compat-{idx}.yml"
                keep_c_out = tmp_dir / f"keep-compat-{idx}.yml"
                keep_c_out.write_text("# keep-existing\n", encoding="utf-8")
                p_bad_c = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(cfg_path), str(no_c_out)] + bad_flags,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_bad_c.returncode, 2, (cfg_path, bad_flags))
                self.assertFalse(no_c_out.exists(), (cfg_path, bad_flags))
                self.assertEqual(json.loads(p_bad_c.stderr)["error"]["code"], "INVALID_CONFIG")

                p_keep_c = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(cfg_path), str(keep_c_out)] + bad_flags,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_keep_c.returncode, 2, (cfg_path, bad_flags))
                self.assertEqual(keep_c_out.read_text(encoding="utf-8"), "# keep-existing\n")
                self.assertEqual(json.loads(p_keep_c.stderr)["error"]["code"], "INVALID_CONFIG")

            with self.assertRaises(schema.ConfigError) as mismatch_err:
                compose_gen.ports_override_model(st_pg, config=mac_omit_base)
            self.assertEqual(mismatch_err.exception.code, "INVALID_CONFIG")

            # Unmanaged UDP ports on nginx are preserved in both local and external scopes while managed TCP ports are reconciled
            st_ng_local = schema.load_state(
                cli_values={"deployment.platform": "macos", "access.scope": "local", "ports.postgres": 25433},
                environ={},
            )
            ov_ng_local_noop = compose_gen.render_ports_override(
                st_ng_local,
                config={"services": {"postgres": {"ports": ["127.0.0.1:15433:5432"]}, "nginx": {"ports": ["127.0.0.1:17123:7123/udp"]}}},
            )
            self.assertIn('- "127.0.0.1:25433:5432"', ov_ng_local_noop)
            self.assertNotIn("nginx:", ov_ng_local_noop)
            self.assertNotIn("!override []", ov_ng_local_noop)

            ov_ng_local_mixed = compose_gen.render_ports_override(
                st_ng_local,
                config={
                    "services": {
                        "nginx": {
                            "ports": [
                                "192.0.2.24:8443:8443",
                                "192.0.2.24:9443:9443",
                                "127.0.0.1:17123:7123/udp",
                                "127.0.0.1:8443:8443/udp",
                            ]
                        }
                    }
                },
            )
            self.assertNotIn("192.0.2.24:8443:8443", ov_ng_local_mixed)
            self.assertNotIn("192.0.2.24:9443:9443", ov_ng_local_mixed)
            self.assertIn('- "127.0.0.1:17123:7123/udp"', ov_ng_local_mixed)
            self.assertIn('- "127.0.0.1:8443:8443/udp"', ov_ng_local_mixed)

            st_ng_ext = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "access.scope": "external",
                    "access.bind_ip": "192.0.2.24",
                    "ports.gateway_web": 18443,
                },
                environ={},
            )
            ov_ng_ext = compose_gen.render_ports_override(
                st_ng_ext,
                config={
                    "services": {
                        "nginx": {
                            "ports": [
                                "192.0.2.24:8443:8443",
                                "127.0.0.1:17123:7123/udp",
                                "127.0.0.1:8443:8443/udp",
                            ]
                        }
                    }
                },
                include_gateway=True,
            )
            self.assertIn('published: "18443"\n        host_ip: "192.0.2.24"\n        protocol: "tcp"\n        mode: "ingress"\n        name: "mega2-gateway-web"', ov_ng_ext)
            self.assertNotIn("192.0.2.24:8443:8443", ov_ng_ext)
            self.assertIn('- "127.0.0.1:17123:7123/udp"', ov_ng_ext)
            self.assertIn('- "127.0.0.1:8443:8443/udp"', ov_ng_ext)

            # Custom-to-custom and custom-to-local nginx gateway round trips through Compose config
            ng_rt_base_doc = {
                "services": {
                    "nginx": {
                        "image": "nginx:stable-alpine",
                        "ports": [
                            "127.0.0.1:17123:7123/udp",
                            "127.0.0.1:18080:80",
                            {"target": 18081, "published": "18081", "host_ip": "127.0.0.1", "name": "custom-metrics"},
                        ],
                    }
                }
            }
            ng_rt_base_p = tmp_dir / "ng-rt-base.json"
            ng_rt_base_p.write_text(json.dumps(ng_rt_base_doc), encoding="utf-8")
            st_gw1 = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "access.scope": "external",
                    "access.bind_ip": "192.0.2.24",
                    "ports.gateway_web": 18443,
                },
                environ={},
            )
            ov_gw1_txt = compose_gen.render_ports_override(st_gw1, config=ng_rt_base_doc, include_gateway=True)
            ov_gw1_p = tmp_dir / "ng-rt-ov1.yml"
            ov_gw1_p.write_text(ov_gw1_txt, encoding="utf-8")
            if has_docker:
                base_gw1 = _compose_config_json(ng_rt_base_p, ov_gw1_p)
            else:
                base_gw1 = _offline_apply_override(
                    ng_rt_base_doc,
                    compose_gen.ports_override_model(st_gw1, config=ng_rt_base_doc, include_gateway=True),
                )
            gw1_ports = base_gw1["services"]["nginx"]["ports"]
            self.assertIn({"name": "mega2-gateway-web", "mode": "ingress", "host_ip": "192.0.2.24", "target": 18443, "published": "18443", "protocol": "tcp"}, gw1_ports)
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 7123, "published": "17123", "protocol": "udp"}, gw1_ports)
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 80, "published": "18080", "protocol": "tcp"}, gw1_ports)
            self.assertIn({"name": "custom-metrics", "mode": "ingress", "host_ip": "127.0.0.1", "target": 18081, "published": "18081", "protocol": "tcp"}, gw1_ports)
            self.assertEqual(compose_gen.render_ports_override(st_gw1, config=base_gw1, include_gateway=True), "")

            st_gw2 = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "access.scope": "external",
                    "access.bind_ip": "192.0.2.24",
                    "ports.gateway_web": 28443,
                },
                environ={},
            )
            ov_gw2_p = tmp_dir / "ng-rt-ov2.yml"
            ov_gw2_p.write_text(compose_gen.render_ports_override(st_gw2, config=base_gw1, include_gateway=True), encoding="utf-8")
            if has_docker:
                merged_gw2 = _compose_config_json(ng_rt_base_p, ov_gw1_p, ov_gw2_p)["services"]["nginx"]["ports"]
            else:
                merged_gw2 = _offline_apply_override(
                    base_gw1,
                    compose_gen.ports_override_model(st_gw2, config=base_gw1, include_gateway=True),
                )["services"]["nginx"]["ports"]
            self.assertIn({"name": "mega2-gateway-web", "mode": "ingress", "host_ip": "192.0.2.24", "target": 28443, "published": "28443", "protocol": "tcp"}, merged_gw2)
            self.assertNotIn({"name": "mega2-gateway-web", "mode": "ingress", "host_ip": "192.0.2.24", "target": 18443, "published": "18443", "protocol": "tcp"}, merged_gw2)
            self.assertFalse(any(p.get("target") == 18443 for p in merged_gw2))
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 7123, "published": "17123", "protocol": "udp"}, merged_gw2)
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 80, "published": "18080", "protocol": "tcp"}, merged_gw2)
            self.assertIn({"name": "custom-metrics", "mode": "ingress", "host_ip": "127.0.0.1", "target": 18081, "published": "18081", "protocol": "tcp"}, merged_gw2)

            st_gw_loc = schema.load_state(
                cli_values={"deployment.platform": "macos", "access.scope": "local", "access.bind_ip": "127.0.0.1"},
                environ={},
            )
            ov_gw_loc_p = tmp_dir / "ng-rt-loc.yml"
            ov_gw_loc_p.write_text(compose_gen.render_ports_override(st_gw_loc, config=base_gw1, include_gateway=True), encoding="utf-8")
            if has_docker:
                merged_gw_loc = _compose_config_json(ng_rt_base_p, ov_gw1_p, ov_gw_loc_p)["services"]["nginx"]["ports"]
            else:
                merged_gw_loc = _offline_apply_override(
                    base_gw1,
                    compose_gen.ports_override_model(st_gw_loc, config=base_gw1, include_gateway=True),
                )["services"]["nginx"]["ports"]
            self.assertFalse(any(p.get("host_ip") == "192.0.2.24" for p in merged_gw_loc))
            self.assertFalse(any(p.get("target") in (18443, 9443, 10443) for p in merged_gw_loc))
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 7123, "published": "17123", "protocol": "udp"}, merged_gw_loc)
            self.assertIn({"mode": "ingress", "host_ip": "127.0.0.1", "target": 80, "published": "18080", "protocol": "tcp"}, merged_gw_loc)
            self.assertIn({"name": "custom-metrics", "mode": "ingress", "host_ip": "127.0.0.1", "target": 18081, "published": "18081", "protocol": "tcp"}, merged_gw_loc)

            # Custom-to-local on pure gateway nginx emits !override [] and leaves no published ports
            pure_gw_base = {"services": {"nginx": {"image": "nginx:stable-alpine", "ports": []}}}
            pure_gw_p = tmp_dir / "pure-gw.json"
            pure_gw_p.write_text(json.dumps(pure_gw_base), encoding="utf-8")
            ov_pure1 = tmp_dir / "pure-gw-ov1.yml"
            ov_pure1.write_text(compose_gen.render_ports_override(st_gw1, config=pure_gw_base, include_gateway=True), encoding="utf-8")
            pure_base1 = (
                _compose_config_json(pure_gw_p, ov_pure1)
                if has_docker
                else _offline_apply_override(pure_gw_base, compose_gen.ports_override_model(st_gw1, config=pure_gw_base, include_gateway=True))
            )
            ov_pure_loc_txt = compose_gen.render_ports_override(st_gw_loc, config=pure_base1, include_gateway=True)
            self.assertIn("ports: !override []", ov_pure_loc_txt)
            ov_pure2 = tmp_dir / "pure-gw-ov2.yml"
            ov_pure2.write_text(ov_pure_loc_txt, encoding="utf-8")
            if has_docker:
                self.assertIsNone(_compose_config_json(pure_gw_p, ov_pure1, ov_pure2)["services"]["nginx"].get("ports"))

            # Ambiguous unnamed symmetric high-port TCP on nginx fails closed unless disambiguated via --prior-state-json
            ambig_ng_p = tmp_dir / "ambig-ng.json"
            ambig_ng_p.write_text(
                json.dumps({"services": {"nginx": {"image": "nginx:stable-alpine", "ports": ["192.0.2.24:18443:18443", "127.0.0.1:17123:7123/udp"]}}}),
                encoding="utf-8",
            )
            ambig_no_out = tmp_dir / "ambig-ng-no.yml"
            ambig_keep_out = tmp_dir / "ambig-ng-keep.yml"
            ambig_keep_out.write_text("# keep-existing\n", encoding="utf-8")
            for dest_p in (ambig_no_out, ambig_keep_out):
                p_amb = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(ambig_ng_p), str(dest_p), "--platform", "macos", "--scope", "local"],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_amb.returncode, 2)
                self.assertEqual(json.loads(p_amb.stderr)["error"]["code"], "INVALID_CONFIG")
            self.assertFalse(ambig_no_out.exists())
            self.assertEqual(ambig_keep_out.read_text(encoding="utf-8"), "# keep-existing\n")

            prior_ng_p = tmp_dir / "prior-ng-state.json"
            prior_ng_p.write_text(
                json.dumps({
                    "deployment.platform": "macos",
                    "access.scope": "external",
                    "access.bind_ip": "192.0.2.24",
                    "ports.gateway_web": 18443,
                }),
                encoding="utf-8",
            )
            ambig_ok_out = tmp_dir / "ambig-ng-ok.yml"
            p_amb_ok = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(ambig_ng_p), str(ambig_ok_out),
                    "--platform", "macos", "--scope", "local",
                    "--prior-state-json", str(prior_ng_p),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_amb_ok.returncode, 0, p_amb_ok.stderr)
            self.assertEqual(p_amb_ok.stdout, "changed\n")
            ambig_ok_txt = ambig_ok_out.read_text(encoding="utf-8")
            self.assertIn('- "127.0.0.1:17123:7123/udp"', ambig_ok_txt)
            self.assertNotIn("18443", ambig_ok_txt)

            # Linux megaui-next / megaui-collab wildcard 0.0.0.0 bind is forced back to 127.0.0.1 even when port is unchanged
            wildcard_lin_base = compose_gen._default_base_compose_config("linux", "megaui")
            wildcard_lin_base["services"]["megaui-next"]["environment"]["HOSTNAME"] = "0.0.0.0"
            wildcard_lin_base["services"]["megaui-collab"]["environment"]["MEGA_COLLAB_BIND"] = "0.0.0.0"
            st_lin_gw_overlap = schema.load_state(
                cli_values={
                    "deployment.platform": "linux",
                    "deployment.mode": "megaui",
                    "access.scope": "external",
                    "access.bind_ip": "192.0.2.24",
                    "ports.gateway_web": 7001,
                    "ports.gateway_git": 7002,
                },
                environ={},
            )
            ov_lin_wild_ext = compose_gen.render_ports_override(st_lin_gw_overlap, config=wildcard_lin_base, include_gateway=True)
            self.assertIn('HOSTNAME: "127.0.0.1"', ov_lin_wild_ext)
            self.assertIn('MEGA_COLLAB_BIND: "127.0.0.1"', ov_lin_wild_ext)
            ov_lin_wild_loc = compose_gen.render_ports_override(
                schema.load_state(cli_values={"deployment.platform": "linux", "deployment.mode": "megaui"}, environ={}),
                config=wildcard_lin_base,
            )
            self.assertIn('HOSTNAME: "127.0.0.1"', ov_lin_wild_loc)
            self.assertIn('MEGA_COLLAB_BIND: "127.0.0.1"', ov_lin_wild_loc)

            # Bridge-only services (postgres, redis, rustfs) with network_mode="host" fail closed with INVALID_CONFIG
            for b_idx, bridge_svc in enumerate(("postgres", "redis", "rustfs")):
                bad_host_base = compose_gen._default_base_compose_config("linux", "megaui")
                bad_host_base["services"][bridge_svc] = {"network_mode": "host"}
                bad_host_p = tmp_dir / f"bad-hostnet-{bridge_svc}-{b_idx}.json"
                bad_host_out = tmp_dir / f"no-hostnet-{bridge_svc}.yml"
                keep_host_out = tmp_dir / f"keep-hostnet-{bridge_svc}.yml"
                bad_host_p.write_text(json.dumps(bad_host_base), encoding="utf-8")
                keep_host_out.write_text("# keep-existing\n", encoding="utf-8")
                for dest_p in (bad_host_out, keep_host_out):
                    p_bh = subprocess.run(
                        [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(bad_host_p), str(dest_p), "--platform", "linux", "--set", "ports.postgres=25433"],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(p_bh.returncode, 2, bridge_svc)
                    self.assertEqual(json.loads(p_bh.stderr)["error"]["code"], "INVALID_CONFIG")
                self.assertFalse(bad_host_out.exists(), bridge_svc)
                self.assertEqual(keep_host_out.read_text(encoding="utf-8"), "# keep-existing\n")
                with self.assertRaises(schema.ConfigError) as bh_err:
                    compose_gen.ports_override_model(st_pg, config=bad_host_base)
                self.assertEqual(bh_err.exception.code, "INVALID_CONFIG")

            # Prior gateway state works across mode change (megaui -> storage-only) via stdin, and boundary/CLI checks
            sto_mode_chg_base = {
                "services": {
                    "mega2": {"ports": ["127.0.0.1:9000:8000"]},
                    "nginx": {"image": "nginx:stable-alpine", "ports": ["192.0.2.1:18443:18443", "127.0.0.1:17123:7123/udp"]},
                }
            }
            sto_mode_chg_p = tmp_dir / "sto-mode-chg.json"
            sto_mode_chg_out = tmp_dir / "sto-mode-chg-ov.yml"
            sto_mode_chg_p.write_text(json.dumps(sto_mode_chg_base), encoding="utf-8")
            prior_megaui_stdin = json.dumps({
                "deployment.platform": "macos",
                "deployment.mode": "megaui",
                "access.scope": "external",
                "access.bind_ip": "192.0.2.1",
                "ports.gateway_web": 18443,
            })
            p_mode_chg = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(sto_mode_chg_p), str(sto_mode_chg_out),
                    "--platform", "macos", "--mode", "storage-only", "--scope", "local", "--prior-state-json", "-",
                ],
                input=prior_megaui_stdin,
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_mode_chg.returncode, 0, p_mode_chg.stderr)
            self.assertEqual(p_mode_chg.stdout, "changed\n")
            mode_chg_txt = sto_mode_chg_out.read_text(encoding="utf-8")
            self.assertIn('- "127.0.0.1:17123:7123/udp"', mode_chg_txt)
            self.assertNotIn("18443", mode_chg_txt)

            # Nginx boundary / CLI disambiguation edge cases
            p_dual_stdin = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", "-", str(tmp_dir / "no-stdin.yml"), "--state-json", "-", "--prior-state-json", "-"],
                input="{}",
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_dual_stdin.returncode, 2)
            self.assertEqual(json.loads(p_dual_stdin.stderr)["error"]["code"], "INVALID_VALUE")

            p_val_prior = subprocess.run(
                [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "validate-ports", "--prior-state-json", str(prior_ng_p)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_val_prior.returncode, 2)
            self.assertEqual(json.loads(p_val_prior.stderr)["error"]["code"], "INVALID_VALUE")

            ov_ng_boundary = compose_gen.render_ports_override(
                st_ng_local,
                config={"services": {"nginx": {"ports": ["127.0.0.1:1023:1023", "127.0.0.1:28081:18081"]}}},
            )
            self.assertEqual(ov_ng_boundary, "")

            with self.assertRaises(schema.ConfigError) as bnd_1024_err:
                compose_gen.ports_override_model(
                    st_ng_local,
                    config={"services": {"nginx": {"ports": ["127.0.0.1:1024:1024"]}}},
                )
            self.assertEqual(bnd_1024_err.exception.code, "INVALID_CONFIG")

            inactive_prior = schema.load_state(
                cli_values={"access.scope": "local", "ports.gateway_web": 18443},
                environ={},
            )
            with self.assertRaises(schema.ConfigError) as inact_prior_err:
                compose_gen.ports_override_model(
                    st_ng_local,
                    config={"services": {"nginx": {"ports": ["192.0.2.24:18443:18443"]}}},
                    prior_state=inactive_prior,
                )
            self.assertEqual(inact_prior_err.exception.code, "INVALID_CONFIG")

            # Codex R10 P1: Re-running ports-override with default settings clears stale generated output on same path.
            has_docker_r10 = _compose_available()
            mac_megaui_tpl = STAGE / "macos-orbstack-megaui-compose.yml"
            lin_megaui_tpl = STAGE / "linux-megaui-compose.yml"
            mac_base_r10 = (
                _compose_config_json(mac_megaui_tpl)
                if has_docker_r10
                else compose_gen._default_base_compose_config("macos", "megaui")
            )
            mac_base_r10_p = tmp_dir / "r10_mac_base.json"
            mac_base_r10_p.write_text(json.dumps(mac_base_r10), encoding="utf-8")
            ov_mac_same = tmp_dir / "r10_mac_same.yml"
            res_mac_ssh_on = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(mac_base_r10_p), str(ov_mac_same),
                    "--platform", "macos", "--scope", "local", "--set", "ssh.enabled=true",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_mac_ssh_on.returncode, 0, res_mac_ssh_on.stderr)
            self.assertEqual(res_mac_ssh_on.stdout.strip(), "changed")
            self.assertIn("2222", ov_mac_same.read_text(encoding="utf-8"))

            res_mac_ssh_off = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(mac_base_r10_p), str(ov_mac_same),
                    "--platform", "macos", "--scope", "local", "--set", "ssh.enabled=false",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_mac_ssh_off.returncode, 0, res_mac_ssh_off.stderr)
            self.assertEqual(res_mac_ssh_off.stdout.strip(), "changed")
            self.assertEqual(ov_mac_same.read_text(encoding="utf-8"), compose_gen._EMPTY_PORTS_OVERRIDE)
            if has_docker_r10:
                merged_mac_cleared = _compose_config_json(mac_megaui_tpl, ov_mac_same)["services"]
                self.assertNotIn("multi", merged_mac_cleared["mega2"].get("command", []))
                mac_m2_pubs = [str(p.get("published")) for p in (merged_mac_cleared["mega2"].get("ports") or []) if isinstance(p, dict)]
                self.assertNotIn("2222", mac_m2_pubs)

            res_mac_idem = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(mac_base_r10_p), str(ov_mac_same),
                    "--platform", "macos", "--scope", "local", "--set", "ssh.enabled=false",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_mac_idem.returncode, 0, res_mac_idem.stderr)
            self.assertEqual(res_mac_idem.stdout.strip(), "unchanged")
            self.assertEqual(ov_mac_same.read_text(encoding="utf-8"), compose_gen._EMPTY_PORTS_OVERRIDE)

            lin_base_r10 = (
                _compose_config_json(lin_megaui_tpl)
                if has_docker_r10
                else compose_gen._default_base_compose_config("linux", "megaui")
            )
            lin_base_r10_p = tmp_dir / "r10_lin_base.json"
            lin_base_r10_p.write_text(json.dumps(lin_base_r10), encoding="utf-8")
            ov_lin_same = tmp_dir / "r10_lin_same.yml"
            res_lin_pg_custom = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(lin_base_r10_p), str(ov_lin_same),
                    "--platform", "linux", "--scope", "local", "--set", "ports.postgres=25433",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_lin_pg_custom.returncode, 0, res_lin_pg_custom.stderr)
            self.assertEqual(res_lin_pg_custom.stdout.strip(), "changed")
            self.assertIn("25433", ov_lin_same.read_text(encoding="utf-8"))

            res_lin_pg_default = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(lin_base_r10_p), str(ov_lin_same),
                    "--platform", "linux", "--scope", "local", "--set", "ports.postgres=15433",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_lin_pg_default.returncode, 0, res_lin_pg_default.stderr)
            self.assertEqual(res_lin_pg_default.stdout.strip(), "changed")
            self.assertEqual(ov_lin_same.read_text(encoding="utf-8"), compose_gen._EMPTY_PORTS_OVERRIDE)
            if has_docker_r10:
                merged_lin_cleared = _compose_config_json(lin_megaui_tpl, ov_lin_same)["services"]
                pg_pubs = [str(p.get("published")) for p in (merged_lin_cleared["postgres"].get("ports") or []) if isinstance(p, dict)]
                self.assertEqual(pg_pubs, ["15433"])

            unrelated_file = tmp_dir / "r10_unrelated.yml"
            unrelated_file.write_text("# unrelated user file\n", encoding="utf-8")
            res_unrelated = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(lin_base_r10_p), str(unrelated_file),
                    "--platform", "linux", "--scope", "local",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_unrelated.returncode, 0, res_unrelated.stderr)
            self.assertEqual(res_unrelated.stdout.strip(), "unchanged")
            self.assertEqual(unrelated_file.read_text(encoding="utf-8"), "# unrelated user file\n")

            # Codex R11 P2-1: ports-override must refuse to overwrite labels-override / orb-isolation overrides while upgrading legacy ports files.
            labels_auth = tmp_dir / "secrets" / "dl25demo"
            labels_out = tmp_dir / "r11_labels.yml"
            res_lbl = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "labels-override",
                    str(lin_base_r10_p), "dl25demo", str(labels_auth), str(labels_out), "--platform", "linux",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_lbl.returncode, 0, res_lbl.stderr)
            labels_bytes = labels_out.read_bytes()
            self.assertIn(b"com.mega2.authority_root", labels_bytes)

            for extra_args in ([], ["--set", "ports.postgres=25433"]):
                res_lbl_clobber = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                        str(lin_base_r10_p), str(labels_out), "--platform", "linux",
                    ] + extra_args,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_lbl_clobber.returncode, 2)
                self.assertIn("INVALID_CONFIG", res_lbl_clobber.stderr)
                self.assertEqual(labels_out.read_bytes(), labels_bytes)

            legacy_ports_file = tmp_dir / "r11_legacy_ports.yml"
            legacy_ports_file.write_text(
                compose_gen._GENERATED_OVERRIDE_HEADER
                + "services:\n"
                + "  postgres:\n"
                + "    ports: !override\n"
                + '      - "127.0.0.1:25433:5432"\n',
                encoding="utf-8",
            )
            res_legacy_clear = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(lin_base_r10_p), str(legacy_ports_file), "--platform", "linux",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_legacy_clear.returncode, 0, res_legacy_clear.stderr)
            self.assertEqual(res_legacy_clear.stdout.strip(), "changed")
            self.assertEqual(legacy_ports_file.read_text(encoding="utf-8"), compose_gen._EMPTY_PORTS_OVERRIDE)

            res_legacy_idem = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(lin_base_r10_p), str(legacy_ports_file), "--platform", "linux",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_legacy_idem.returncode, 0, res_legacy_idem.stderr)
            self.assertEqual(res_legacy_idem.stdout.strip(), "unchanged")
            self.assertEqual(legacy_ports_file.read_text(encoding="utf-8"), compose_gen._EMPTY_PORTS_OVERRIDE)

            orb_file = tmp_dir / "r11_orb_only.yml"
            orb_text = (
                compose_gen._GENERATED_OVERRIDE_HEADER
                + "# mega2-orb-project: mega2\n"
                + "services:\n"
                + "  rustfs:\n"
                + '    container_name: "mega2-macos-rustfs"\n'
            )
            orb_file.write_text(orb_text, encoding="utf-8")
            res_orb_refuse = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(lin_base_r10_p), str(orb_file), "--platform", "linux",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_orb_refuse.returncode, 2)
            self.assertIn("INVALID_CONFIG", res_orb_refuse.stderr)
            self.assertEqual(orb_file.read_text(encoding="utf-8"), orb_text)

            # Codex R10 P2: Retained custom/unmanaged port publications colliding with active managed roles fail closed pre-write.
            pg_ret_cfg = {"services": {"postgres": {"ports": ["127.0.0.1:15433:5432", "127.0.0.1:25433:9999"]}}}
            pg_ret_p = tmp_dir / "r10_pg_ret.json"
            pg_ret_p.write_text(json.dumps(pg_ret_cfg), encoding="utf-8")
            ret_keep = tmp_dir / "r10_ret_keep.yml"
            ret_keep.write_text("keep-me\n", encoding="utf-8")
            ret_none = tmp_dir / "r10_ret_none.yml"
            for ret_dest in (ret_none, ret_keep):
                res_ret_coll = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                        str(pg_ret_p), str(ret_dest),
                        "--platform", "linux", "--set", "ports.postgres=25433",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_ret_coll.returncode, 2)
                self.assertIn("PORT_CONFLICT", res_ret_coll.stderr)
                self.assertIn("ports.postgres", res_ret_coll.stderr)
                self.assertIn("postgres", res_ret_coll.stderr)
                self.assertIn("9999", res_ret_coll.stderr)
            self.assertFalse(ret_none.exists())
            self.assertEqual(ret_keep.read_text(encoding="utf-8"), "keep-me\n")

            st_pg_coll = schema.load_state(
                cli_values={"deployment.platform": "linux", "access.scope": "local", "ports.postgres": 25433},
                environ={},
            )
            for wild_spec in ("0.0.0.0:25433:9999", "25433:9999"):
                with self.assertRaises(schema.ConfigError) as wild_coll_err:
                    compose_gen.ports_override_model(
                        st_pg_coll,
                        config={"services": {"postgres": {"ports": ["127.0.0.1:15433:5432", wild_spec]}}},
                    )
                self.assertEqual(wild_coll_err.exception.code, "PORT_CONFLICT")
                self.assertIn("ports.postgres", str(wild_coll_err.exception))

            with self.assertRaises(schema.ConfigError) as sidecar_coll_err:
                compose_gen.ports_override_model(
                    st_pg_coll,
                    config={
                        "services": {
                            "postgres": {"ports": ["127.0.0.1:15433:5432"]},
                            "sidecar": {"ports": ["127.0.0.1:25433:8080"]},
                        }
                    },
                )
            self.assertEqual(sidecar_coll_err.exception.code, "PORT_CONFLICT")
            self.assertIn("ports.postgres", str(sidecar_coll_err.exception))
            self.assertIn("sidecar", str(sidecar_coll_err.exception))
            self.assertIn("8080", str(sidecar_coll_err.exception))

            pg_udp_cfg = {"services": {"postgres": {"ports": ["127.0.0.1:15433:5432", "127.0.0.1:25433:9999/udp"]}}}
            pg_udp_p = tmp_dir / "r10_pg_udp.json"
            pg_udp_p.write_text(json.dumps(pg_udp_cfg), encoding="utf-8")
            pg_udp_out = tmp_dir / "r10_pg_udp.yml"
            res_pg_udp = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(pg_udp_p), str(pg_udp_out),
                    "--platform", "linux", "--set", "ports.postgres=25433",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_pg_udp.returncode, 0, res_pg_udp.stderr)
            self.assertEqual(res_pg_udp.stdout.strip(), "changed")
            pg_udp_txt = pg_udp_out.read_text(encoding="utf-8")
            self.assertIn("127.0.0.1:25433:5432", pg_udp_txt)
            self.assertIn("127.0.0.1:25433:9999/udp", pg_udp_txt)

            # Claude Code R10 N1: prior_state omitting deployment.platform infers platform from base without false PORT_CONFLICT.
            mac_sto_omit_cfg = {
                "services": {
                    "rustfs": {},
                    "mega2": {"ports": ["127.0.0.1:9000:8000"]},
                    "nginx": {"ports": ["127.0.0.1:15433:15433"]},
                }
            }
            cur_mac_sto_loc = schema.load_state(
                cli_values={"deployment.platform": "macos", "deployment.mode": "storage-only", "access.scope": "local"},
                environ={},
            )
            prior_omit_gw_git = {"access.scope": "external", "ports.gateway_git": 15433}
            prior_omit_gw_git_state = schema._blank_state()
            schema.apply_mapping(prior_omit_gw_git_state, prior_omit_gw_git, "saved", environ={})
            ov_omit_model = compose_gen.ports_override_model(
                cur_mac_sto_loc,
                config=mac_sto_omit_cfg,
                prior_state=prior_omit_gw_git_state,
            )
            self.assertEqual(ov_omit_model, {"services": {"nginx": {"ports_override": []}}})
            prior_explicit_linux = schema._blank_state()
            schema.apply_mapping(
                prior_explicit_linux,
                {"deployment.platform": "linux", "access.scope": "external", "ports.gateway_git": 15433},
                "cli",
                environ={},
            )
            with self.assertRaises(schema.ConfigError) as exp_lin_err:
                compose_gen.ports_override_model(cur_mac_sto_loc, config=mac_sto_omit_cfg, prior_state=prior_explicit_linux)
            self.assertEqual(exp_lin_err.exception.code, "PORT_CONFLICT")

            mac_sto_omit_p = tmp_dir / "r10_mac_sto_omit.json"
            mac_sto_omit_p.write_text(json.dumps(mac_sto_omit_cfg), encoding="utf-8")
            cur_mac_sto_p = tmp_dir / "r10_cur_mac_sto.json"
            cur_mac_sto_p.write_text(json.dumps({"deployment.mode": "storage-only", "access.scope": "local"}), encoding="utf-8")
            prior_omit_p = tmp_dir / "r10_prior_omit.json"
            prior_omit_p.write_text(
                json.dumps({"access.scope": "external", "access.bind_ip": "192.0.2.24", "ports.gateway_web": 18443, "ports.mega2_http": 15433}),
                encoding="utf-8",
            )
            mac_mega_omit_cfg = {
                "services": {
                    "rustfs": {},
                    "mega2": {"ports": ["127.0.0.1:9000:8000"]},
                    "nginx": {"ports": ["192.0.2.24:18443:18443"]},
                }
            }
            mac_mega_omit_p = tmp_dir / "r10_mac_mega_omit.json"
            mac_mega_omit_p.write_text(json.dumps(mac_mega_omit_cfg), encoding="utf-8")
            ov_prior_omit_out = tmp_dir / "r10_prior_omit_out.yml"
            res_prior_omit_cli = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(mac_mega_omit_p), str(ov_prior_omit_out),
                    "--state-json", str(cur_mac_sto_p),
                    "--prior-state-json", str(prior_omit_p),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_prior_omit_cli.returncode, 0, res_prior_omit_cli.stderr)
            self.assertEqual(res_prior_omit_cli.stdout.strip(), "changed")
            self.assertIn("ports: !override []", ov_prior_omit_out.read_text(encoding="utf-8"))

            prior_omit_git_p = tmp_dir / "r10_prior_omit_git.json"
            prior_omit_git_p.write_text(json.dumps(prior_omit_gw_git), encoding="utf-8")
            ov_prior_git_out = tmp_dir / "r10_prior_git_out.yml"
            res_prior_git_cli = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(mac_sto_omit_p), str(ov_prior_git_out),
                    "--state-json", str(cur_mac_sto_p),
                    "--prior-state-json", str(prior_omit_git_p),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_prior_git_cli.returncode, 0, res_prior_git_cli.stderr)
            self.assertEqual(res_prior_git_cli.stdout.strip(), "changed")
            self.assertIn("ports: !override []", ov_prior_git_out.read_text(encoding="utf-8"))

            # Codex R12 P2: scalar healthcheck strings must rewrite to ["CMD-SHELL", replaced], preserve array types, and support scalar command strings.
            st_lin_m2_scalar = schema.load_state(
                cli_values={
                    "deployment.platform": "linux",
                    "deployment.mode": "storage-only",
                    "access.scope": "local",
                    "ports.mega2_http": 19000,
                },
                environ={},
            )
            scalar_hc_cfg = {
                "services": {
                    "mega2": {
                        "image": "example",
                        "network_mode": "host",
                        "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"],
                        "healthcheck": {"test": "curl http://127.0.0.1:9000/health"},
                    }
                }
            }
            scalar_hc_model = compose_gen.ports_override_model(st_lin_m2_scalar, config=scalar_hc_cfg)
            self.assertEqual(
                scalar_hc_model["services"]["mega2"]["healthcheck_test"],
                ["CMD-SHELL", "curl http://127.0.0.1:19000/health"],
            )
            scalar_ov_txt = compose_gen.render_ports_override(st_lin_m2_scalar, config=scalar_hc_cfg)
            self.assertTrue(scalar_ov_txt.startswith(compose_gen._PORTS_OVERRIDE_HEADER))
            scalar_base_yml = tmp_dir / "r12_scalar_hc_base.yml"
            scalar_base_yml.write_text(
                "services:\n"
                "  mega2:\n"
                "    image: example\n"
                "    network_mode: host\n"
                '    command: ["service", "http", "--host", "127.0.0.1", "-p", "9000"]\n'
                "    healthcheck:\n"
                '      test: "curl http://127.0.0.1:9000/health"\n',
                encoding="utf-8",
            )
            scalar_ov_yml = tmp_dir / "r12_scalar_hc_ov.yml"
            scalar_ov_yml.write_text(scalar_ov_txt, encoding="utf-8")
            if _compose_available():
                merged_scalar_hc = _compose_config_json(scalar_base_yml, scalar_ov_yml)["services"]
                self.assertEqual(
                    merged_scalar_hc["mega2"]["healthcheck"]["test"],
                    ["CMD-SHELL", "curl http://127.0.0.1:19000/health"],
                )

            cmd_hc_cfg = {
                "services": {
                    "mega2": {
                        "image": "example",
                        "network_mode": "host",
                        "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"],
                        "healthcheck": {"test": ["CMD", "curl", "-f", "http://127.0.0.1:9000/health"]},
                    }
                }
            }
            cmd_hc_model = compose_gen.ports_override_model(st_lin_m2_scalar, config=cmd_hc_cfg)
            self.assertEqual(
                cmd_hc_model["services"]["mega2"]["healthcheck_test"],
                ["CMD", "curl", "-f", "http://127.0.0.1:19000/health"],
            )

            scalar_cmd_cfg = {
                "services": {
                    "mega2": {
                        "image": "example",
                        "network_mode": "host",
                        "command": "mega service http --host 127.0.0.1 -p 9000",
                    }
                }
            }
            scalar_cmd_model = compose_gen.ports_override_model(st_lin_m2_scalar, config=scalar_cmd_cfg)
            self.assertEqual(
                scalar_cmd_model["services"]["mega2"]["command"],
                ["mega", "service", "http", "--host", "127.0.0.1", "-p", "19000"],
            )

            # Codex R13 P1: bridge services with custom listener targets align managed_targets, desired_specs, and command.
            mac_custom_m2_cfg = {
                "services": {
                    "mega2": {
                        "image": "example/mega2",
                        "command": ["service", "http", "--host", "0.0.0.0", "-p", "8100"],
                        "ports": ["127.0.0.1:9000:8100", "127.0.0.1:18080:9999"],
                    }
                }
            }
            st_mac_custom_m2 = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "storage-only",
                    "access.scope": "local",
                    "ports.mega2_http": 19000,
                },
                environ={},
            )
            mac_custom_m2_model = compose_gen.ports_override_model(st_mac_custom_m2, config=mac_custom_m2_cfg)
            self.assertEqual(
                mac_custom_m2_model["services"]["mega2"]["ports_override"],
                ["127.0.0.1:19000:8100", "127.0.0.1:18080:9999"],
            )
            self.assertNotIn("command", mac_custom_m2_model["services"]["mega2"])
            if _compose_available():
                custom_m2_base_yml = tmp_dir / "r13_custom_m2_base.yml"
                custom_m2_base_yml.write_text(
                    "services:\n"
                    "  mega2:\n"
                    "    image: example/mega2\n"
                    '    command: ["service", "http", "--host", "0.0.0.0", "-p", "8100"]\n'
                    "    ports:\n"
                    '      - "127.0.0.1:9000:8100"\n'
                    '      - "127.0.0.1:18080:9999"\n',
                    encoding="utf-8",
                )
                custom_m2_ov_yml = tmp_dir / "r13_custom_m2_ov.yml"
                custom_m2_ov_yml.write_text(
                    compose_gen.render_ports_override(st_mac_custom_m2, config=mac_custom_m2_cfg),
                    encoding="utf-8",
                )
                merged_custom_m2 = _compose_config_json(custom_m2_base_yml, custom_m2_ov_yml)["services"]["mega2"]
                m2_port_pairs = [
                    (str(p.get("published")), int(p.get("target")))
                    for p in (merged_custom_m2.get("ports") or [])
                    if isinstance(p, dict)
                ]
                self.assertEqual(m2_port_pairs, [("19000", 8100), ("18080", 9999)])

            mac_custom_ssh_off_cfg = {
                "services": {
                    "mega2": {
                        "image": "example/mega2",
                        "command": ["service", "multi", "http", "ssh", "--host", "0.0.0.0", "-p", "8100", "--ssh-port", "3222"],
                        "ports": ["127.0.0.1:9000:8100", "127.0.0.1:3222:3222", "127.0.0.1:18080:9999"],
                    }
                }
            }
            st_mac_ssh_off = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "storage-only",
                    "access.scope": "local",
                    "ssh.enabled": False,
                },
                environ={},
            )
            mac_ssh_off_model = compose_gen.ports_override_model(st_mac_ssh_off, config=mac_custom_ssh_off_cfg)
            self.assertEqual(
                mac_ssh_off_model["services"]["mega2"]["command"],
                ["service", "http", "--host", "0.0.0.0", "-p", "8100"],
            )
            self.assertEqual(
                mac_ssh_off_model["services"]["mega2"]["ports_override"],
                ["127.0.0.1:9000:8100", "127.0.0.1:18080:9999"],
            )

            mac_str_cmd_cfg = {
                "services": {
                    "mega2": {
                        "image": "example/mega2",
                        "command": "mega service http --host 0.0.0.0 -p 8100",
                        "ports": ["127.0.0.1:9000:8100"],
                    }
                }
            }
            st_mac_ssh_on = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "storage-only",
                    "access.scope": "local",
                    "ssh.enabled": True,
                },
                environ={},
            )
            mac_str_cmd_model = compose_gen.ports_override_model(st_mac_ssh_on, config=mac_str_cmd_cfg)
            self.assertEqual(
                mac_str_cmd_model["services"]["mega2"]["command"],
                ["mega", "service", "multi", "http", "ssh", "--host", "0.0.0.0", "-p", "8100", "--ssh-port", "2222"],
            )
            self.assertEqual(
                mac_str_cmd_model["services"]["mega2"]["ports_override"],
                ["127.0.0.1:9000:8100", "127.0.0.1:2222:2222"],
            )

            mac_custom_web_cfg = {
                "services": {
                    "megaui-next": {
                        "image": "example/web",
                        "environment": {"PORT": "7100"},
                        "ports": ["127.0.0.1:7001:7100", "127.0.0.1:18081:9998"],
                    }
                }
            }
            st_mac_web = schema.load_state(
                cli_values={
                    "deployment.platform": "macos",
                    "deployment.mode": "megaui",
                    "access.scope": "local",
                    "ports.web": 17001,
                },
                environ={},
            )
            mac_web_model = compose_gen.ports_override_model(st_mac_web, config=mac_custom_web_cfg)
            self.assertEqual(
                mac_web_model["services"]["megaui-next"]["ports_override"],
                ["127.0.0.1:17001:7100", "127.0.0.1:18081:9998"],
            )

            for bad_cmd in (123, "mega 'unterminated"):
                with self.assertRaises(schema.ConfigError) as bad_cmd_err:
                    compose_gen.ports_override_model(
                        st_lin_m2_scalar,
                        config={"services": {"mega2": {"image": "example", "network_mode": "host", "command": bad_cmd}}},
                    )
                self.assertEqual(bad_cmd_err.exception.code, "INVALID_CONFIG")

            non_dict_hc_model = compose_gen.ports_override_model(
                st_lin_m2_scalar,
                config={"services": {"mega2": {"image": "example", "network_mode": "host", "healthcheck": ["bad"]}}},
            )
            self.assertNotIn("healthcheck_test", non_dict_hc_model["services"]["mega2"])

            if os.geteuid() != 0:
                unreadable_dest = tmp_dir / "r13_unreadable.yml"
                unreadable_dest.write_text("# prior\n", encoding="utf-8")
                os.chmod(unreadable_dest, 0o000)
                try:
                    res_unreadable = subprocess.run(
                        [
                            sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                            str(lin_base_r10_p), str(unreadable_dest),
                            "--platform", "linux", "--set", "ports.postgres=25433",
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(res_unreadable.returncode, 2)
                    self.assertIn("BIND_PATH_UNCREATABLE", res_unreadable.stderr)
                finally:
                    os.chmod(unreadable_dest, 0o600)

            # Codex R14 P1 & P2: all 5 Clap HTTP port flag forms aligned on bridge mega2 and Linux host-net healthcheck updates.
            for idx, http_flag_args in enumerate(
                (["-p", "8100"], ["-p=8100"], ["-p8100"], ["--port", "8100"], ["--port=8100"])
            ):
                bridge_flag_cfg = {
                    "services": {
                        "mega2": {
                            "image": "example/mega2",
                            "command": ["service", "http", "--host", "0.0.0.0", *http_flag_args],
                            "ports": ["127.0.0.1:9000:8100"],
                        }
                    }
                }
                bridge_flag_model = compose_gen.ports_override_model(st_mac_custom_m2, config=bridge_flag_cfg)
                self.assertEqual(
                    bridge_flag_model["services"]["mega2"]["ports_override"],
                    ["127.0.0.1:19000:8100"],
                    f"flag form {http_flag_args!r} case {idx}",
                )
                self.assertNotIn("command", bridge_flag_model["services"]["mega2"])

            for flag_idx, lin_flag_args in enumerate(
                (["--port", "9100"], ["--port=9100"], ["-p", "9100"], ["-p=9100"], ["-p9100"])
            ):
                lin_flag_cfg = {
                    "services": {
                        "mega2": {
                            "image": "example/mega2",
                            "network_mode": "host",
                            "command": ["service", "http", "--host", "127.0.0.1", *lin_flag_args],
                            "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://127.0.0.1:9100/api/openapi.json"]},
                        }
                    }
                }
                lin_flag_model = compose_gen.ports_override_model(st_lin_m2_scalar, config=lin_flag_cfg)
                self.assertEqual(
                    lin_flag_model["services"]["mega2"]["command"],
                    ["service", "http", "--host", "127.0.0.1", "-p", "19000"],
                    f"linux flag form {lin_flag_args!r} case {flag_idx}",
                )
                self.assertEqual(
                    lin_flag_model["services"]["mega2"]["healthcheck_test"],
                    ["CMD", "curl", "-fsS", "http://127.0.0.1:19000/api/openapi.json"],
                    f"linux healthcheck flag form {lin_flag_args!r} case {flag_idx}",
                )
                if _compose_available() and lin_flag_args in (["--port", "9100"], ["-p9100"]):
                    rendered_flags = ", ".join(f'"{tok}"' for tok in lin_flag_args)
                    lin_flag_base_yml = tmp_dir / f"r14_lin_hc_{flag_idx}.yml"
                    lin_flag_base_yml.write_text(
                        "services:\n"
                        "  mega2:\n"
                        "    image: example/mega2\n"
                        "    network_mode: host\n"
                        f'    command: ["service", "http", "--host", "127.0.0.1", {rendered_flags}]\n'
                        "    healthcheck:\n"
                        '      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:9100/api/openapi.json"]\n',
                        encoding="utf-8",
                    )
                    lin_flag_ov_yml = tmp_dir / f"r14_lin_hc_ov_{flag_idx}.yml"
                    lin_flag_ov_yml.write_text(
                        compose_gen.render_ports_override(st_lin_m2_scalar, config=lin_flag_cfg),
                        encoding="utf-8",
                    )
                    merged_lin_hc = _compose_config_json(lin_flag_base_yml, lin_flag_ov_yml)["services"]["mega2"]
                    self.assertEqual(
                        merged_lin_hc["healthcheck"]["test"],
                        ["CMD", "curl", "-fsS", "http://127.0.0.1:19000/api/openapi.json"],
                    )

            # Codex R15 P1: mixed --unset/--set must validate persisted projection pre-write without persisting transient overrides.
            dep_unset_conflict = tmp_dir / "r15_unset_conflict"
            st_unset_init = schema.load_state(
                cli_values={"deployment.platform": "linux", "ports.postgres": 25433, "ports.redis": 15433},
                environ={},
            )
            saved_unset_conflict = dep_unset_conflict / "deploy-state.json"
            schema.save_state(st_unset_init, saved_unset_conflict, environ={})
            before_unset_bytes = saved_unset_conflict.read_bytes()

            res_sh_unset_conflict = subprocess.run(
                [
                    "bash",
                    str(SCRIPT),
                    "--non-interactive",
                    "--set", f"deployment.deploy_dir={dep_unset_conflict}",
                    "--unset", "ports.postgres",
                    "--set", "ports.redis=26380",
                ],
                env=_clean_env(tmp_dir),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_sh_unset_conflict.returncode, 2)
            self.assertIn("PORT_CONFLICT", res_sh_unset_conflict.stderr)
            self.assertIn("ports.postgres", res_sh_unset_conflict.stderr)
            self.assertIn("ports.redis", res_sh_unset_conflict.stderr)
            self.assertEqual(saved_unset_conflict.read_bytes(), before_unset_bytes)

            err_buf_unset = io.StringIO()
            rc_app_conflict = app.cli_main(
                [
                    "--non-interactive",
                    "--set", f"deployment.deploy_dir={dep_unset_conflict}",
                    "--unset", "ports.postgres",
                    "--set", "ports.redis=26380",
                ],
                environ={"HOME": str(tmp_dir)},
                stdout=io.StringIO(),
                stderr=err_buf_unset,
            )
            self.assertEqual(rc_app_conflict, 2)
            self.assertIn("PORT_CONFLICT", err_buf_unset.getvalue())
            self.assertIn("ports.postgres", err_buf_unset.getvalue())
            self.assertIn("ports.redis", err_buf_unset.getvalue())
            self.assertEqual(saved_unset_conflict.read_bytes(), before_unset_bytes)

            dep_unset_ok = tmp_dir / "r15_unset_ok"
            st_unset_ok = schema.load_state(
                cli_values={"deployment.platform": "linux", "ports.postgres": 25433, "ports.redis": 26380},
                environ={},
            )
            saved_unset_ok = dep_unset_ok / "deploy-state.json"
            schema.save_state(st_unset_ok, saved_unset_ok, environ={})
            err_buf_ok = io.StringIO()
            rc_app_ok = app.cli_main(
                [
                    "--non-interactive",
                    "--set", f"deployment.deploy_dir={dep_unset_ok}",
                    "--unset", "ports.postgres",
                    "--set", "ports.redis=26381",
                ],
                environ={"HOME": str(tmp_dir)},
                stdout=io.StringIO(),
                stderr=err_buf_ok,
            )
            self.assertEqual(rc_app_ok, 0, err_buf_ok.getvalue())
            saved_after_ok = schema.read_saved_values(saved_unset_ok, environ={})
            self.assertNotIn("ports.postgres", saved_after_ok)
            self.assertEqual(saved_after_ok.get("ports.redis"), 26380)
            reloaded_ok = schema.load_state(saved_path=saved_unset_ok, environ={})
            self.assertEqual(reloaded_ok["values"]["ports.postgres"], 15433)
            self.assertEqual(reloaded_ok["values"]["ports.redis"], 26380)

            bad_save_st = schema._blank_state()
            schema.apply_mapping(bad_save_st, {"deployment.platform": "linux", "ports.redis": 15433}, "saved", environ={})
            never_r15_dir = tmp_dir / "r15_never_dir"
            with self.assertRaises(schema.ConfigError) as save_coll_err:
                schema.save_state(bad_save_st, never_r15_dir / "deploy-state.json", environ={})
            self.assertEqual(save_coll_err.exception.code, "PORT_CONFLICT")
            self.assertIn("ports.postgres", str(save_coll_err.exception))
            self.assertIn("ports.redis", str(save_coll_err.exception))
            self.assertFalse(never_r15_dir.exists())

            # Codex R16 P1: refuse input-aliasing destinations and unrecognized existing files pre-write.
            r16_base_p = tmp_dir / "r16_base.json"
            r16_base_p.write_text(json.dumps(lin_base_r10), encoding="utf-8")
            r16_state_p = tmp_dir / "r16_state.json"
            r16_state_p.write_text(json.dumps({"deployment.platform": "linux", "ports.postgres": 25433}), encoding="utf-8")
            r16_prior_p = tmp_dir / "r16_prior.json"
            r16_prior_p.write_text(json.dumps({"deployment.platform": "linux", "ports.postgres": 15433}), encoding="utf-8")

            alias_cases = (
                (r16_base_p, [str(r16_base_p), str(r16_base_p), "--platform", "linux", "--set", "ports.postgres=25433"]),
                (r16_base_p, [str(r16_base_p), str(r16_base_p), "--platform", "linux"]),
                (r16_state_p, ["-", str(r16_state_p), "--state-json", str(r16_state_p)]),
                (r16_state_p, ["-", str(r16_state_p), "--state-json", str(r16_state_p), "--set", "ports.postgres=15433"]),
                (r16_prior_p, [str(r16_base_p), str(r16_prior_p), "--platform", "linux", "--set", "ports.postgres=25433", "--prior-state-json", str(r16_prior_p)]),
                (r16_prior_p, [str(r16_base_p), str(r16_prior_p), "--platform", "linux", "--prior-state-json", str(r16_prior_p)]),
            )
            for alias_target, cli_rest in alias_cases:
                orig_alias_bytes = alias_target.read_bytes()
                res_alias = subprocess.run(
                    [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override"] + cli_rest,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_alias.returncode, 2, cli_rest)
                self.assertIn("INVALID_CONFIG", res_alias.stderr)
                self.assertEqual(alias_target.read_bytes(), orig_alias_bytes)

            for fname, payload in (
                ("r16_unmarked.json", b'{"schema_version": 1, "values": {"ports.postgres": 25433}}'),
                ("r16_user.yml", b"# unrelated user file\n"),
                ("r16_nonutf8.bin", b"\x80\x81\x82"),
            ):
                unrec_p = tmp_dir / fname
                unrec_p.write_bytes(payload)
                res_unrec = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                        str(r16_base_p), str(unrec_p),
                        "--platform", "linux", "--set", "ports.postgres=25433",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_unrec.returncode, 2, fname)
                self.assertIn("INVALID_CONFIG", res_unrec.stderr)
                self.assertEqual(unrec_p.read_bytes(), payload)

            zero_byte_dest = tmp_dir / "r16_empty.yml"
            zero_byte_dest.write_bytes(b"")
            res_zero_dest = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(r16_base_p), str(zero_byte_dest),
                    "--platform", "linux", "--set", "ports.postgres=25433",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_zero_dest.returncode, 0, res_zero_dest.stderr)
            self.assertEqual(res_zero_dest.stdout.strip(), "changed")
            self.assertTrue(zero_byte_dest.read_text(encoding="utf-8").startswith(compose_gen._PORTS_OVERRIDE_HEADER))

            # Codex R16 P2: Linux host-network service command without -p/--port uses mega2 CLI default 8000 for healthcheck updates.
            lin_omit_port_cfg = {
                "services": {
                    "mega2": {
                        "image": "example/mega2",
                        "network_mode": "host",
                        "command": ["service", "http", "--host", "127.0.0.1"],
                        "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/openapi.json"]},
                    }
                }
            }
            lin_omit_model = compose_gen.ports_override_model(st_lin_m2_scalar, config=lin_omit_port_cfg)
            self.assertEqual(
                lin_omit_model["services"]["mega2"]["command"],
                ["service", "http", "--host", "127.0.0.1", "-p", "19000"],
            )
            self.assertEqual(
                lin_omit_model["services"]["mega2"]["healthcheck_test"],
                ["CMD", "curl", "-fsS", "http://127.0.0.1:19000/api/openapi.json"],
            )
            if _compose_available():
                lin_omit_base_yml = tmp_dir / "r16_lin_omit_base.yml"
                lin_omit_base_yml.write_text(
                    "services:\n"
                    "  mega2:\n"
                    "    image: example/mega2\n"
                    "    network_mode: host\n"
                    '    command: ["service", "http", "--host", "127.0.0.1"]\n'
                    "    healthcheck:\n"
                    '      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/openapi.json"]\n',
                    encoding="utf-8",
                )
                lin_omit_ov_yml = tmp_dir / "r16_lin_omit_ov.yml"
                lin_omit_ov_yml.write_text(
                    compose_gen.render_ports_override(st_lin_m2_scalar, config=lin_omit_port_cfg),
                    encoding="utf-8",
                )
                merged_lin_omit = _compose_config_json(lin_omit_base_yml, lin_omit_ov_yml)["services"]["mega2"]
                self.assertEqual(
                    merged_lin_omit["command"],
                    ["service", "http", "--host", "127.0.0.1", "-p", "19000"],
                )
                self.assertEqual(
                    merged_lin_omit["healthcheck"]["test"],
                    ["CMD", "curl", "-fsS", "http://127.0.0.1:19000/api/openapi.json"],
                )

            # Claude R17 P2-1: commandless host-network mega2 defaults to Dockerfile CMD port 8000 for healthcheck updates.
            lin_nocmd_cfg = {
                "services": {
                    "mega2": {
                        "image": "example/mega2",
                        "network_mode": "host",
                        "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/openapi.json"]},
                    }
                }
            }
            st_lin_m2_default = schema.load_state(
                cli_values={"deployment.platform": "linux", "deployment.mode": "storage-only", "access.scope": "local"},
                environ={},
            )
            for http_port_val, st_cur in ((9000, st_lin_m2_default), (19000, st_lin_m2_scalar)):
                nocmd_model = compose_gen.ports_override_model(st_cur, config=lin_nocmd_cfg)
                self.assertEqual(
                    nocmd_model["services"]["mega2"]["command"],
                    ["service", "http", "--host", "127.0.0.1", "-p", str(http_port_val)],
                )
                self.assertEqual(
                    nocmd_model["services"]["mega2"]["healthcheck_test"],
                    ["CMD", "curl", "-fsS", f"http://127.0.0.1:{http_port_val}/api/openapi.json"],
                )
                if _compose_available():
                    nocmd_base_yml = tmp_dir / f"r17_nocmd_base_{http_port_val}.yml"
                    nocmd_base_yml.write_text(
                        "services:\n"
                        "  mega2:\n"
                        "    image: example/mega2\n"
                        "    network_mode: host\n"
                        "    healthcheck:\n"
                        '      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/openapi.json"]\n',
                        encoding="utf-8",
                    )
                    nocmd_ov_yml = tmp_dir / f"r17_nocmd_ov_{http_port_val}.yml"
                    nocmd_ov_yml.write_text(
                        compose_gen.render_ports_override(st_cur, config=lin_nocmd_cfg),
                        encoding="utf-8",
                    )
                    merged_nocmd = _compose_config_json(nocmd_base_yml, nocmd_ov_yml)["services"]["mega2"]
                    self.assertEqual(
                        merged_nocmd["command"],
                        ["service", "http", "--host", "127.0.0.1", "-p", str(http_port_val)],
                    )
                    self.assertEqual(
                        merged_nocmd["healthcheck"]["test"],
                        ["CMD", "curl", "-fsS", f"http://127.0.0.1:{http_port_val}/api/openapi.json"],
                    )

            # Codex R17 P1: non-regular FIFO destinations are rejected pre-write on both empty and non-empty renders.
            fifo_dest = tmp_dir / "r17_dest.fifo"
            os.mkfifo(fifo_dest)
            fifo_ino = os.lstat(fifo_dest).st_ino
            for fifo_extra in (["--set", "ports.postgres=25433"], []):
                res_fifo = subprocess.run(
                    [
                        sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                        str(r16_base_p), str(fifo_dest), "--platform", "linux",
                    ] + fifo_extra,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(res_fifo.returncode, 2, fifo_extra)
                self.assertIn("INVALID_CONFIG", res_fifo.stderr)
                fifo_st = os.lstat(fifo_dest)
                self.assertTrue(stat.S_ISFIFO(fifo_st.st_mode))
                self.assertEqual(fifo_st.st_ino, fifo_ino)

            # Codex R17 P2 & Claude R17 N1/N2: absent parent no-op creates nothing; absent-parent publication uses directory flock; hardlink/dual-flag/0300 fail closed.
            absent_noop_dir = tmp_dir / "r17_absent_noop"
            res_absent_noop = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(r16_base_p), str(absent_noop_dir / "ov.yml"), "--platform", "linux",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_absent_noop.returncode, 0, res_absent_noop.stderr)
            self.assertEqual(res_absent_noop.stdout.strip(), "unchanged")
            self.assertFalse(absent_noop_dir.exists())

            absent_race_dir = tmp_dir / "r17_absent_race"
            absent_race_dest = absent_race_dir / "ov.yml"
            race_procs = [
                subprocess.Popen(
                    [
                        sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                        str(r16_base_p), str(absent_race_dest),
                        "--platform", "linux", "--set", f"ports.postgres={25433 + idx}",
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for idx in range(2)
            ]
            for race_p in race_procs:
                r_out, r_err = race_p.communicate(timeout=30)
                self.assertEqual(race_p.returncode, 0, r_err)
                self.assertEqual(r_out.strip(), "changed")
            self.assertTrue(absent_race_dest.read_text(encoding="utf-8").startswith(compose_gen._PORTS_OVERRIDE_HEADER))
            self.assertEqual([p.name for p in absent_race_dir.iterdir()], ["ov.yml"])

            flock_dir = tmp_dir / "r17_flock_dir"
            flock_dir.mkdir(mode=0o700)
            flock_dest = flock_dir / "ov.yml"
            held_fd = os.open(flock_dir, os.O_RDONLY)
            try:
                fcntl.flock(held_fd, fcntl.LOCK_EX)
                wait_proc = subprocess.Popen(
                    [
                        sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                        str(r16_base_p), str(flock_dest),
                        "--platform", "linux", "--set", "ports.postgres=25433",
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                time.sleep(0.25)
                self.assertIsNone(wait_proc.poll())
                self.assertFalse(flock_dest.exists())
                fcntl.flock(held_fd, fcntl.LOCK_UN)
                w_out, w_err = wait_proc.communicate(timeout=30)
                self.assertEqual(wait_proc.returncode, 0, w_err)
                self.assertEqual(w_out.strip(), "changed")
                self.assertTrue(flock_dest.read_text(encoding="utf-8").startswith(compose_gen._PORTS_OVERRIDE_HEADER))
            finally:
                try:
                    fcntl.flock(held_fd, fcntl.LOCK_UN)
                finally:
                    os.close(held_fd)

            hardlink_base = tmp_dir / "r17_hardlink.json"
            os.link(r16_base_p, hardlink_base)
            hardlink_orig = hardlink_base.read_bytes()
            res_hardlink = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(r16_base_p), str(hardlink_base),
                    "--platform", "linux", "--set", "ports.postgres=25433",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_hardlink.returncode, 2)
            self.assertIn("INVALID_CONFIG", res_hardlink.stderr)
            self.assertEqual(hardlink_base.read_bytes(), hardlink_orig)

            prior_alias_orig = r16_prior_p.read_bytes()
            res_dual_flag_alias = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                    str(r16_base_p), str(r16_prior_p),
                    "--platform", "linux",
                    "--state-json", str(r16_state_p),
                    "--prior-state-json", str(r16_prior_p),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res_dual_flag_alias.returncode, 2)
            self.assertIn("INVALID_CONFIG", res_dual_flag_alias.stderr)
            self.assertEqual(r16_prior_p.read_bytes(), prior_alias_orig)

            if os.geteuid() != 0:
                dir_0300 = tmp_dir / "r17_dir_0300"
                dir_0300.mkdir(mode=0o700)
                os.chmod(dir_0300, 0o300)
                try:
                    res_0300 = subprocess.run(
                        [
                            sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override",
                            str(r16_base_p), str(dir_0300 / "ov.yml"),
                            "--platform", "linux", "--set", "ports.postgres=25433",
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(res_0300.returncode, 2)
                    self.assertIn("BIND_PATH_UNCREATABLE", res_0300.stderr)
                finally:
                    os.chmod(dir_0300, 0o700)

            # Step 5: Direct test of bundled wizard helper dl25_validate_ports (storage mapping & gateway SSH conflict)
            p_wiz_ok = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                    'PLATFORM=linux; MODE=storage; ACCESS=local; SSH_ENABLED=false; PORT_MEGA2=7001; PORT_WEB=7001; dl25_validate_ports',
                    "bash",
                    str(SCRIPT),
                ],
                env=_clean_env(tmp_dir),
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_wiz_ok.returncode, 0, p_wiz_ok.stderr)

            p_wiz_bad = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; '
                    'PLATFORM=linux; MODE=megaui; ACCESS=external; BIND_IP=192.0.2.24; SSH_ENABLED=true; PORT_SSH=12222; '
                    'GW_WEB=8443; GW_GIT=9443; GW_S3=10443; GW_SSH=9443; dl25_validate_ports',
                    "bash",
                    str(SCRIPT),
                ],
                env=_clean_env(tmp_dir),
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_wiz_bad.returncode, 2)
            wiz_err = json.loads(p_wiz_bad.stderr)["error"]
            self.assertEqual(wiz_err["code"], "PORT_CONFLICT")
            self.assertIn("ports.gateway_git", wiz_err["message"])
            self.assertIn("ports.gateway_ssh", wiz_err["message"])

            # Step 6: Invalid base Compose documents fail closed with INVALID_CONFIG and preserve existing output
            bad_payloads = (
                "{}",
                "null",
                "[]",
                '{"services": {}}',
                '{"services": {"postgres": "bad"}}',
                '{"services": {"postgres": {"ports": "bad"}}}',
                '{"services": {"rustfs": {"ports": [null]}}}',
                '{"services": {"rustfs": {"ports": [true]}}}',
                '{"services": {"rustfs": {"ports": [0]}}}',
                '{"services": {"rustfs": {"ports": [65536]}}}',
                '{"services": {"rustfs": {"ports": [{"published": "39001"}]}}}',
                '{"services": {"rustfs": {"ports": [{"target": true}]}}}',
                '{"services": {"rustfs": {"ports": [""]}}}',
                '{"services": {"rustfs": {"ports": ["8080/invalid"]}}}',
                '{"services": {"postgres": {"ports": ["\\u00b2"]}}}',
                '{"services": {"postgres": {"ports": ["1\\u00b2-3:5432"]}}}',
                '{"services": {"postgres": {"ports": [{"target": 5432, "protocol": "foo"}]}}}',
                '{"services": {"postgres": {"ports": ["[::1:80"]}}}',
                '{"services": {"postgres": {"ports": ["1:2:3:4"]}}}',
                '{"services": {"postgres": {"ports": ["10-5"]}}}',
                '{"services": {"postgres": {"ports": [{"target": 5432, "published": "0"}]}}}',
                '{"services": {"rustfs": {"ports": []}, "custom": {"ports": ["10-5"]}}}',
                '{"services": {"postgres": {"ports": ["127.0.0.1:15433:5432-5433"]}}}',
                '{"services": {"postgres": {"ports": ["127.0.0.1:15433-15435:5432-5433"]}}}',
                '{"services": {"postgres": {"ports": [{"target": "5432-5433", "published": "15433-15434"}]}}}',
                '{"services": {"postgres": {"ports": [{"target": "5432-5433", "published": "15433"}]}}}',
                '{"services": {"postgres": {"ports": ["127.0.0.1:15433:5432", {"target": 9999, "published": "19999", "host_ip": "[]"}]}}}',
                '{"services": {"postgres": {"ports": [{"target": 9999, "published": "19999", "host_ip": "["}]}}}',
                '{"services": {"postgres": {"ports": [{"target": 9999, "published": "19999", "host_ip": ""}]}}}',
                '{"services": {"postgres": {"ports": [{"target": 9999, "published": "19999", "host_ip": "   "}]}}}',
                '{"services": {"postgres": {"ports": [{"target": 9999, "published": "19999", "host_ip": "[::1]"}]}}}',
                '{"services": {"postgres": {"ports": [{"target": 9999, "published": "19999", "host_ip": "not-an-ip"}]}}}',
                '{"services": {"postgres": {"ports": ["[]:19999:9999"]}}}',
                '{"services": {"postgres": {"ports": ["[::1:19999:9999"]}}}',
                '{"services": {"postgres": {"ports": ["[not-an-ip]:19999:9999"]}}}',
                '{"services": {"postgres": {"ports": ["not-an-ip:19999:9999"]}}}',
                '{"services": {"postgres": {"ports": ["   :19999:9999"]}}}',
            )
            for idx, bad_payload in enumerate(bad_payloads):
                bad_base_p = tmp_dir / f"bad-base-{idx}.json"
                no_out_p = tmp_dir / f"no-out-{idx}.yml"
                keep_out_p = tmp_dir / f"keep-out-{idx}.yml"
                keep_out_p.write_text("# keep-existing\n", encoding="utf-8")
                bad_base_p.write_text(bad_payload, encoding="utf-8")
                for cli_args in (
                    ["--platform", "linux", "--set", "ports.postgres=25433"],
                    ["--platform", "macos", "--scope", "external", "--set", "ports.rustfs_api=39000"],
                ):
                    p_bad_base = subprocess.run(
                        [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(bad_base_p), str(no_out_p)] + cli_args,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(p_bad_base.returncode, 2, (bad_payload, cli_args))
                    self.assertFalse(no_out_p.exists(), (bad_payload, cli_args))
                    self.assertEqual(json.loads(p_bad_base.stderr)["error"]["code"], "INVALID_CONFIG")

                    p_bad_keep = subprocess.run(
                        [sys.executable, "-I", "-B", str(COMPOSE_GEN_PY), "ports-override", str(bad_base_p), str(keep_out_p)] + cli_args,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(p_bad_keep.returncode, 2, (bad_payload, cli_args))
                    self.assertEqual(keep_out_p.read_text(encoding="utf-8"), "# keep-existing\n")
                    self.assertEqual(json.loads(p_bad_keep.stderr)["error"]["code"], "INVALID_CONFIG")


if __name__ == "__main__":
    unittest.main()
