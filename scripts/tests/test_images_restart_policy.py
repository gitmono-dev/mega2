"""DL-26 image references, pull policy, and restart policy."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import compose_gen
from deploy_local.py import options_schema


STAGE = Path(__file__).resolve().parents[2]
SCRIPT = STAGE / "deploy-local.sh"


def _state(mode="megaui", platform="linux", deploy_dir="/tmp/mega2-images"):
    state = options_schema.initial_state()
    options_schema.apply_value(state, "deployment.deploy_dir", deploy_dir, "cli")
    options_schema.apply_value(state, "deployment.mode", mode, "cli")
    options_schema.apply_value(state, "deployment.platform", platform, "cli")
    return state


def _block(text, name):
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line == f"  {name}:":
            start = index
            break
    if start is None:
        raise AssertionError(f"missing service block: {name}")
    body = []
    for line in lines[start + 1 :]:
        if line and not line.startswith(" "):
            break
        if line.startswith("  ") and not line.startswith("    ") and line.endswith(":"):
            break
        body.append(line)
    return "\n".join(body)


def _free_ports():
    ports = {}
    socks = []
    for env_name in (
        "DL_PORT_MEGA2",
        "DL_PORT_WEB",
        "DL_PORT_COLLAB",
        "DL_PORT_POSTGRES",
        "DL_PORT_REDIS",
        "DL_PORT_RUSTFS",
        "DL_PORT_SSH",
    ):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        ports[env_name] = str(sock.getsockname()[1])
        socks.append(sock)
    for sock in socks:
        sock.close()
    return ports


def _plant_private(path, payload):
    path.write_bytes(payload)
    path.chmod(0o600)


def _write_dl_volumes_stub(bin_dir):
    stub = Path(bin_dir) / "dl-volumes-stub"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "req = json.load(sys.stdin)\n"
        "rows = []\n"
        "services = req.get(\"services\") or {}\n"
        "if isinstance(services, dict):\n"
        "    for role, svc in services.items():\n"
        "        if not isinstance(svc, dict):\n"
        "            continue\n"
        "        for mount in svc.get(\"volumes\") or []:\n"
        "            if not isinstance(mount, dict) or mount.get(\"type\") != \"bind\":\n"
        "                continue\n"
        "            target = mount.get(\"target\")\n"
        "            source = mount.get(\"source\")\n"
        "            if not isinstance(target, str) or not target.startswith(\"/\") or not isinstance(source, str):\n"
        "                continue\n"
        "            suffix = \":ro\" if mount.get(\"read_only\") is True else \"\"\n"
        "            path = str(Path(source).resolve())\n"
        "            rows.append({\n"
        "                \"role\": role,\n"
        "                \"target\": target,\n"
        "                \"suffix\": suffix,\n"
        "                \"mount\": path + \":\" + target + suffix,\n"
        "            })\n"
        "print(json.dumps(rows))\n",
        encoding="utf-8",
    )
    stub.chmod(0o700)


def _write_apply_stack_fake_docker(bin_dir, tmp_path, docker_log, project):
    bin_dir = Path(bin_dir)
    tmp_path = Path(tmp_path)
    merger = bin_dir / "dl-config-json"
    merger.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "import sys\n"
        "\n"
        f"doc = json.load(open({str(tmp_path / 'base.json')!r}, encoding='utf-8'))\n"
        "if sys.argv[1] == '1':\n"
        "    lbl = {\n"
        f"        'com.mega2.project': {project!r},\n"
        f"        'com.mega2.authority_root': {str(tmp_path / 'state' / 'secrets' / project)!r},\n"
        "    }\n"
        "    for sec in ('services', 'networks', 'volumes'):\n"
        "        for value in doc.get(sec, {}).values():\n"
        "            value.setdefault('labels', {}).update(lbl)\n"
        "for fpath in sys.argv[2:]:\n"
        "    try:\n"
        "        with open(fpath, encoding='utf-8') as handle:\n"
        "            extra = json.load(handle)\n"
        "    except (OSError, ValueError, UnicodeDecodeError):\n"
        "        continue\n"
        "    if not isinstance(extra, dict):\n"
        "        continue\n"
        "    nginx = (extra.get('services') or {}).get('nginx')\n"
        "    if not isinstance(nginx, dict):\n"
        "        continue\n"
        "    volumes = nginx.get('volumes')\n"
        "    if isinstance(volumes, list):\n"
        "        doc.setdefault('services', {}).setdefault('nginx', {})['volumes'] = volumes\n"
        "print(json.dumps(doc))\n",
        encoding="utf-8",
    )
    merger.chmod(0o700)
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
        "has_fmt=0; has_config=0; has_labels=0\n"
        "f_files=()\n"
        'prev=""\n'
        'for a in "$@"; do\n'
        '  if [[ "$prev" == "-f" ]]; then f_files+=("$a"); prev=""; fi\n'
        '  [[ "$a" == "-f" ]] && prev="-f"\n'
        '  [[ "$a" == "config" ]] && has_config=1\n'
        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
        "done\n"
        'if [[ "$has_fmt" == 1 && "$has_config" == 1 ]]; then\n'
        f'  "{merger}" "$has_labels" "${{f_files[@]}}"\n'
        "  exit $?\n"
        "fi\n"
        'if [[ "${1:-}" == "volume" && "${2:-}" == "ls" ]]; then exit 0; fi\n'
        'if [[ "${1:-}" == "ps" ]]; then exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o700)
    _write_dl_volumes_stub(bin_dir)


class ImageTests(unittest.TestCase):
    def test_dl26_schema_images_match_templates(self):
        fresh = options_schema.load_root_images()
        self.assertEqual(options_schema.ROOT_IMAGES, fresh)
        self.assertEqual(options_schema._ROOT_IMAGE_DEFAULTS, options_schema.load_root_images(STAGE))
        self.assertEqual(len(options_schema.IMAGE_KEYS), 9)
        for service, key in options_schema.SERVICE_IMAGE_KEYS:
            self.assertEqual(options_schema.OPTIONS[key]["default"], fresh[service])
        self.assertTrue(options_schema.OPTIONS["images.mega2"]["default"].endswith("genedna/mega2:latest"))
        self.assertEqual(options_schema.OPTIONS["images.nginx"]["default"], "nginx:stable-alpine")
        self.assertIn("@sha256", options_schema.OPTIONS["images.rustfs"]["default"])
        before = {
            name: hashlib.sha256((STAGE / name).read_bytes()).hexdigest()
            for name in options_schema.ROOT_COMPOSE_NAMES
        }
        with tempfile.TemporaryDirectory() as tmp:
            compose_gen.render_state(_state(deploy_dir=tmp))
        after = {
            name: hashlib.sha256((STAGE / name).read_bytes()).hexdigest()
            for name in options_schema.ROOT_COMPOSE_NAMES
        }
        self.assertEqual(before, after)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            for name in options_schema.ROOT_COMPOSE_NAMES:
                (tmp_path / name).write_text((STAGE / name).read_text(encoding="utf-8"), encoding="utf-8")
            drifted = tmp_path / options_schema.ROOT_COMPOSE_NAMES[1]
            drifted.write_text(
                drifted.read_text(encoding="utf-8").replace("postgres:18.7-alpine3.24", "postgres:18.9-alpine3.24"),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                options_schema.load_root_images(tmp_path)

    def test_dl26_pull_policy_reaches_render(self):
        services = (
            "postgres",
            "redis",
            "rustfs",
            "rustfs-init",
            "mega2",
            "website-db-init",
            "megaui-collab",
            "megaui-next",
        )
        for policy in ("always", "missing", "never"):
            with self.subTest(policy=policy):
                with tempfile.TemporaryDirectory() as tmp:
                    state = _state(deploy_dir=tmp)
                    options_schema.apply_value(state, "images.pull_policy", policy, "cli")
                    text = compose_gen.render_state(state)
                for svc in services:
                    self.assertIn(f"pull_policy: {policy}", _block(text, svc))

    def test_dl26_global_tag_keeps_registry_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = _state(deploy_dir=tmp)
            options_schema.apply_value(state, "images.mega2", "registry.example:5000/team/mega2:latest", "cli")
            options_schema.apply_value(state, "images.tag", "rc1", "cli")
            text = compose_gen.render_state(state)
        self.assertIn("registry.example:5000/team/mega2:rc1", _block(text, "mega2"))
        self.assertIn("rustfs/rustfs:rc1", _block(text, "rustfs"))
        self.assertIn("rustfs/rc:rc1", _block(text, "rustfs-init"))
        self.assertNotIn("@sha256", text)

    def test_dl26_long_running_services_get_restart_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = compose_gen.render_state(_state(deploy_dir=tmp))
            for svc in ("postgres", "redis", "rustfs", "rustfs-init", "mega2", "megaui-collab", "megaui-next"):
                self.assertIn("restart: unless-stopped", _block(text, svc))
            self.assertIn('restart: "no"', _block(text, "website-db-init"))
            changed = _state(deploy_dir=tmp)
            options_schema.apply_value(changed, "runtime.restart_policy", "on-failure", "cli")
            rendered = compose_gen.render_state(changed)
            no_state = _state(deploy_dir=tmp)
            options_schema.apply_value(no_state, "runtime.restart_policy", "no", "cli")
            rendered_no = compose_gen.render_state(no_state)
        for svc in ("postgres", "redis", "rustfs", "rustfs-init", "mega2", "megaui-collab", "megaui-next"):
            self.assertIn("restart: on-failure", _block(rendered, svc))
            self.assertIn('restart: "no"', _block(rendered_no, svc))
        self.assertIn('restart: "no"', _block(rendered, "website-db-init"))

    def test_dl26_website_db_init_restart_stays_no(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = _state(deploy_dir=tmp)
            options_schema.apply_value(state, "runtime.restart_policy", "always", "cli")
            text = compose_gen.render_state(state)
            block = _block(text, "website-db-init")
        self.assertIn('restart: "no"', block)
        self.assertNotIn("restart: always", block)
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(
                os.environ,
                TMPDIR=tmp,
                HOME=tmp,
                DL_MODE="megaui",
                DL_PLATFORM="linux",
                DL_PROJECT="oneshot",
                DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                DL_RESTART_POLICY="always",
                **ports,
            )
            proc = subprocess.run(
                ["bash", "-c", 'source "$1"; TMP_DIR="$2"; dlwb_prepare_override --no-probe', "bash", str(SCRIPT), tmp],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            override_text = (Path(tmp) / "dlwb-override.yml").read_text(encoding="utf-8")
            init_block = _block(override_text, "website-db-init")
            self.assertIn('restart: "no"', init_block)
            self.assertNotIn("restart: always", init_block)
            self.assertIn("restart: always", _block(override_text, "mega2"))

    def test_dl26_storage_only_omits_megaui_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = compose_gen.render_state(_state(mode="storage-only", deploy_dir=tmp))
            for name in ("megaui-next", "megaui-collab", "website-db-init"):
                self.assertNotIn(name, text)
            self.assertNotIn("genedna/megaui", text)
            self.assertIn("genedna/mega2:latest", text)

            # Unexported MODE=storage / PLATFORM=linux into dlwb_prepare_override must also omit UI images.
            ports = _free_ports()
            env = dict(
                os.environ,
                TMPDIR=tmp,
                HOME=tmp,
                DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                **ports,
            )
            for stale in ("DL_MODE", "DL_PLATFORM", "DL_IMAGE_WEB", "DL_IMAGE_DBINIT", "DL_IMAGE_COLLAB"):
                env.pop(stale, None)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; MODE=storage; PLATFORM=linux; PROJECT=sto; '
                    'AUTHORITY_ROOT="$2/state/secrets/sto"; DEPLOY_DIR="$2/state"; '
                    'IMAGE_WEB="genedna/megaui:stale"; '
                    'dlwb_prepare_override',
                    "bash",
                    str(SCRIPT),
                    tmp,
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            override_text = (Path(tmp) / "dlwb-override.yml").read_text(encoding="utf-8")
            for name in ("megaui-next", "megaui-collab", "website-db-init"):
                self.assertNotIn(name, override_text)
            self.assertNotIn("genedna/megaui", override_text)

    def test_dl26_image_refs_reject_control_characters(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "overlay.yml"
            state = _state(deploy_dir=tmp)
            rc, err = compose_gen.commit_images(
                state,
                dest,
                updates=[("images.mega2", "genedna/mega2:latest\n")],
            )
            self.assertEqual(rc, 2)
            self.assertFalse(dest.exists())
            self.assertIn("Control", err.message)

    def test_dl26_wizard_images_and_pull_policy_reach_override_without_clobber(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir(mode=0o700)
            fake_docker = bin_dir / "docker"
            fake_docker.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*"\n', encoding="utf-8")
            fake_docker.chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=tmp,
                HOME=tmp,
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                **ports,
            )
            for k in ("DL_MODE", "DL_PLATFORM", "DL_IMAGE_MEGA2", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY"):
                env.pop(k, None)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; make_py_runtime; '
                    'MODE=megaui; PLATFORM=linux; PROJECT=wiz; DEPLOY_DIR="$2/state"; '
                    'AUTHORITY_ROOT="$2/state/secrets/wiz"; '
                    'IMAGE_MEGA2="registry.example:5000/team/mega2:rc1"; '
                    'IMAGE_WEB="registry.example:5000/team/megaui:rc1"; '
                    'IMAGE_DBINIT="registry.example:5000/team/megaui-db-init:rc1"; '
                    'IMAGE_COLLAB="registry.example:5000/team/megaui-collab:rc1"; '
                    'DEPLOY_PULL_POLICY="never"; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'SSH_ENABLED=false; '
                    'printf \'{"services":{"mega2":{"image":"genedna/mega2:latest"},"megaui-next":{"image":"genedna/megaui:latest"},"website-db-init":{"image":"genedna/megaui-db-init:latest"},"megaui-collab":{"image":"genedna/megaui-collab:latest"}}}\' >"$TMP_DIR/config.json"; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_WEB="${DL_PORT_WEB}"; PORT_COLLAB="${DL_PORT_COLLAB}"; '
                    'PORT_POSTGRES="${DL_PORT_POSTGRES}"; PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'reset_builder_env; '
                    'res=$(run_builder "$TMP_DIR/config.json" "$TMP_DIR/override.yml"); '
                    '[[ "$res" == changed ]] || exit 11; '
                    'dlwb_prepare_override; '
                    'EXTRA_COMPOSE_FILE="$TMP_DIR/override.yml"; '
                    'ACTIVE_GATEWAY="$TMP_DIR/gateway.json"; : >"$ACTIVE_GATEWAY"; '
                    'COMPOSE_DIR="$2"; COMPOSE_FILE="$2/base.yml"; '
                    'docker_compose config --quiet',
                    "bash",
                    str(SCRIPT),
                    tmp,
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            override_text = (Path(tmp) / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('image: "registry.example:5000/team/mega2:rc1"', _block(override_text, "mega2"))
            self.assertIn("pull_policy: never", _block(override_text, "mega2"))
            self.assertIn('image: "registry.example:5000/team/megaui:rc1"', _block(override_text, "megaui-next"))
            self.assertIn('image: "registry.example:5000/team/megaui-db-init:rc1"', _block(override_text, "website-db-init"))
            self.assertIn('image: "registry.example:5000/team/megaui-collab:rc1"', _block(override_text, "megaui-collab"))
            self.assertNotIn('image: "genedna/mega2:latest"', override_text)
            # DLWB_OVERRIDE_FILE must be loaded AFTER EXTRA_COMPOSE_FILE and ACTIVE_GATEWAY.
            line = proc.stdout.strip()
            self.assertLess(line.index("override.yml"), line.index("gateway.json"))
            self.assertLess(line.index("gateway.json"), line.index("dlwb-override.yml"))

    def test_dl26_apply_stack_preserves_saved_and_configured_images(self):
        ports = _free_ports()
        for source_kind in ("saved", "config"):
            with self.subTest(source_kind=source_kind):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp)
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    extra_flag = ""
                    extra_arg = ""
                    if source_kind == "saved":
                        (state_dir / "deploy-state.json").write_text(
                            json.dumps(
                                {
                                    "schema_version": 1,
                                    "values": {
                                        "deployment.project_name": "clob",
                                        "images.mega2": "registry.example:5000/team/mega2:pinned",
                                        "images.megaui_next": "registry.example:5000/team/megaui:pinned",
                                        "images.website_db_init": "registry.example:5000/team/megaui-db-init:pinned",
                                        "images.megaui_collab": "registry.example:5000/team/megaui-collab:pinned",
                                        "images.pull_policy": "never",
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                    else:
                        cfg_file = tmp_path / "cfg.json"
                        cfg_file.write_text(
                            json.dumps(
                                {
                                    "deployment": {"project_name": "clob"},
                                    "images": {
                                        "mega2": "registry.example:5000/team/mega2:pinned",
                                        "megaui_next": "registry.example:5000/team/megaui:pinned",
                                        "website_db_init": "registry.example:5000/team/megaui-db-init:pinned",
                                        "megaui_collab": "registry.example:5000/team/megaui-collab:pinned",
                                        "pull_policy": "never",
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                        extra_flag = 'DL_CONFIG_FILE="$3"; export DL_CONFIG_FILE; '
                        extra_arg = str(cfg_file)
                    env = dict(
                        os.environ,
                        TMPDIR=tmp,
                        HOME=tmp,
                        DL_DEPLOY_DIR_CLI=str(state_dir),
                        **ports,
                    )
                    for k in ("DL_MODE", "DL_PLATFORM", "DL_IMAGE_MEGA2", "DL_IMAGE_WEB", "DL_IMAGE_DBINIT", "DL_IMAGE_COLLAB", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY", "DL_CONFIG_FILE", "MEGA2_CONFIG"):
                        env.pop(k, None)
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; TMP_DIR="$2"; make_py_runtime; '
                            + extra_flag
                            + 'MODE=megaui; PLATFORM=linux; PROJECT=clob; DEPLOY_DIR="$2/state"; '
                            'AUTHORITY_ROOT="$2/state/secrets/clob"; '
                            'IMAGE_MEGA2="genedna/mega2:latest"; '
                            'IMAGE_WEB="genedna/megaui:latest"; '
                            'IMAGE_DBINIT="genedna/megaui-db-init:latest"; '
                            'IMAGE_COLLAB="genedna/megaui-collab:latest"; '
                            'DEPLOY_PULL_POLICY="always"; '
                            'DL26_WIZARD_IMAGE_MEGA2_EDITED=0; DL26_WIZARD_IMAGE_WEB_EDITED=0; '
                            'DL26_WIZARD_IMAGE_DBINIT_EDITED=0; DL26_WIZARD_IMAGE_COLLAB_EDITED=0; '
                            'DL26_WIZARD_PULL_EDITED=0; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; SSH_ENABLED=false; '
                            'reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe; '
                            'printf "PULL=%s\\n" "$DEPLOY_PULL_POLICY"',
                            "bash",
                            str(SCRIPT),
                            tmp,
                            extra_arg,
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertIn("PULL=never", proc.stdout)
                    override_text = (tmp_path / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn('image: "registry.example:5000/team/mega2:pinned"', _block(override_text, "mega2"))
                    self.assertIn('image: "registry.example:5000/team/megaui:pinned"', _block(override_text, "megaui-next"))
                    self.assertIn('image: "registry.example:5000/team/megaui-db-init:pinned"', _block(override_text, "website-db-init"))
                    self.assertIn('image: "registry.example:5000/team/megaui-collab:pinned"', _block(override_text, "megaui-collab"))
                    self.assertIn("pull_policy: never", _block(override_text, "mega2"))

                    # Editing images.mega2 must keep the untouched MegaUI pins.
                    proc_edit = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; TMP_DIR="$2"; make_py_runtime; '
                            + extra_flag
                            + 'MODE=megaui; PLATFORM=linux; PROJECT=clob; DEPLOY_DIR="$2/state"; '
                            'AUTHORITY_ROOT="$2/state/secrets/clob"; '
                            'IMAGE_MEGA2="registry.example:5000/team/mega2:edited"; '
                            'IMAGE_WEB="genedna/megaui:latest"; '
                            'IMAGE_DBINIT="genedna/megaui-db-init:latest"; '
                            'IMAGE_COLLAB="genedna/megaui-collab:latest"; '
                            'DEPLOY_PULL_POLICY="always"; '
                            'DL26_WIZARD_IMAGE_MEGA2_EDITED=1; DL26_WIZARD_IMAGE_WEB_EDITED=0; '
                            'DL26_WIZARD_IMAGE_DBINIT_EDITED=0; DL26_WIZARD_IMAGE_COLLAB_EDITED=0; '
                            'DL26_WIZARD_PULL_EDITED=0; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; SSH_ENABLED=false; '
                            'reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe',
                            "bash",
                            str(SCRIPT),
                            tmp,
                            extra_arg,
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc_edit.returncode, 0, proc_edit.stdout + proc_edit.stderr)
                    edited_text = (tmp_path / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn('image: "registry.example:5000/team/mega2:edited"', _block(edited_text, "mega2"))
                    self.assertIn('image: "registry.example:5000/team/megaui:pinned"', _block(edited_text, "megaui-next"))
                    self.assertIn('image: "registry.example:5000/team/megaui-db-init:pinned"', _block(edited_text, "website-db-init"))
                    self.assertIn('image: "registry.example:5000/team/megaui-collab:pinned"', _block(edited_text, "megaui-collab"))

                    # Reverse: editing the MegaUI group must keep the untouched mega2 pin.
                    proc_rev = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; TMP_DIR="$2"; make_py_runtime; '
                            + extra_flag
                            + 'MODE=megaui; PLATFORM=linux; PROJECT=clob; DEPLOY_DIR="$2/state"; '
                            'AUTHORITY_ROOT="$2/state/secrets/clob"; '
                            'IMAGE_MEGA2="genedna/mega2:latest"; '
                            'IMAGE_WEB="registry.example:5000/team/megaui:edited"; '
                            'IMAGE_DBINIT="genedna/megaui-db-init:latest"; '
                            'IMAGE_COLLAB="genedna/megaui-collab:latest"; '
                            'DEPLOY_PULL_POLICY="always"; '
                            'DL26_WIZARD_IMAGE_MEGA2_EDITED=0; DL26_WIZARD_IMAGE_WEB_EDITED=1; '
                            'DL26_WIZARD_IMAGE_DBINIT_EDITED=1; DL26_WIZARD_IMAGE_COLLAB_EDITED=1; '
                            'DL26_WIZARD_PULL_EDITED=0; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; SSH_ENABLED=false; '
                            'reset_builder_env; '
                            'dlwb_prepare_override --from-apply-stack --no-probe',
                            "bash",
                            str(SCRIPT),
                            tmp,
                            extra_arg,
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc_rev.returncode, 0, proc_rev.stdout + proc_rev.stderr)
                    rev_text = (tmp_path / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn('image: "registry.example:5000/team/mega2:pinned"', _block(rev_text, "mega2"))
                    self.assertIn('image: "registry.example:5000/team/megaui:edited"', _block(rev_text, "megaui-next"))

    def test_dl26_apply_stack_pull_policy_syncs_startup_and_ancillary_argv(self):
        for source_kind in ("dl_pull_env", "dl_config_file"):
            for policy in ("always", "missing", "never"):
                with self.subTest(source_kind=source_kind, policy=policy):
                    ports = _free_ports()
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_path = Path(tmp).resolve()
                        tmp = str(tmp_path)
                        bin_dir = tmp_path / "bin"
                        bin_dir.mkdir(mode=0o700)
                        docker_log = tmp_path / "docker.log"
                        base_json = json.dumps(
                            {
                                "services": {
                                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                                    "mega2": {"image": "genedna/mega2:latest", "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"}},
                                    "nginx": {"image": "nginx:stable-alpine", "environment": {}},
                                },
                                "networks": {"default": {}},
                                "volumes": {"pg_data": {}, "redis_data": {}, "rustfs_data": {}, "mega2_data": {}},
                            }
                        )
                        (tmp_path / "base.json").write_text(base_json, encoding="utf-8")
                        _write_apply_stack_fake_docker(bin_dir, tmp_path, docker_log, "pcheck")
                        fake_curl = bin_dir / "curl"
                        fake_curl.write_text(
                            "#!/usr/bin/env bash\n"
                            'printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n',
                            encoding="utf-8",
                        )
                        fake_curl.chmod(0o700)
                        compose_src = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
                        (tmp_path / "linux-storage-only-compose.yml").write_text(compose_src, encoding="utf-8")
                        cfg_arg = ""
                        setup_src = ""
                        env = dict(
                            os.environ,
                            TMPDIR=tmp,
                            HOME=tmp,
                            PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                            MEGA2_DEPLOY_LANG="en",
                            NO_COLOR="1",
                            DL_DEPLOY_DIR_CLI=str(tmp_path / "state"),
                            **ports,
                        )
                        for k in ("DL_MODE", "DL_PLATFORM", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY", "DL_CONFIG_FILE", "MEGA2_CONFIG", "DL_IMAGE_MEGA2"):
                            env.pop(k, None)
                        if source_kind == "dl_pull_env":
                            env["DL_PULL_POLICY"] = policy
                        else:
                            cfg_file = tmp_path / "pull.json"
                            cfg_file.write_text(json.dumps({"images": {"pull_policy": policy}}), encoding="utf-8")
                            cfg_arg = str(cfg_file)
                            setup_src = 'export DL_CONFIG_FILE="$3"; '

                        rustfs_dir = tmp_path / "rustfs-data"
                        rustfs_dir.mkdir(mode=0o700)
                        proc = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                                'exec 4>&2; tui_init; '
                                + setup_src
                                + 'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT=pcheck; '
                                'DEPLOY_DIR="$2/state"; STATE_DIR="$2/state"; '
                                'AUTHORITY_ROOT="$2/state/secrets/pcheck"; '
                                'GATEWAY_DIR="$AUTHORITY_ROOT"; '
                                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                                'COMPOSE_DIR="$2"; COMPOSE_FILE="$2/linux-storage-only-compose.yml"; '
                                'DISPLAY_COMPOSE_FILE="$COMPOSE_FILE"; '
                                'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN="workspace.mega2.internal"; '
                                'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                                'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                                'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                                'SSH_ENABLED=false; PORT_SSH=""; '
                                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                                'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                                'VOLUME_ACTION=create; VOL_DIR_RUSTFS="$2/rustfs-data"; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                                'IMAGE_MEGA2=genedna/mega2:latest; '
                                'DEPLOY_PULL_POLICY=${MEGA2_DEPLOY_PULL_POLICY:-always}; '
                                'DL26_WIZARD_IMAGE_MEGA2_EDITED=0; DL26_WIZARD_IMAGE_WEB_EDITED=0; '
                                'DL26_WIZARD_IMAGE_DBINIT_EDITED=0; DL26_WIZARD_IMAGE_COLLAB_EDITED=0; '
                                'DL26_WIZARD_PULL_EDITED=0; '
                                'cp "$TMP_DIR/../base.json" "$TMP_DIR/config.json" 2>/dev/null || cp "$2/base.json" "$TMP_DIR/config.json"; '
                                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { dl-volumes-stub; }; apply_stack',
                                "bash",
                                str(SCRIPT),
                                tmp,
                                cfg_arg,
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        override_yml = (tmp_path / "state" / "secrets" / "pcheck" / "dlwb-override.yml").read_text(encoding="utf-8")
                        self.assertIn(f"pull_policy: {policy}", _block(override_yml, "mega2"))
                        self.assertIn(f"pull_policy: {policy}", _block(override_yml, "nginx"))
                        docker_calls = docker_log.read_text(encoding="utf-8").splitlines()
                        self.assertTrue(
                            any(f"up -d --wait --pull {policy} " in line for line in docker_calls),
                            (policy, source_kind, docker_calls),
                        )
                        self.assertTrue(
                            any(f"run --rm --no-deps --pull {policy} -T nginx nginx -t" in line for line in docker_calls),
                            (policy, source_kind, docker_calls),
                        )

    def test_dl26_config_and_set_reach_dlwb_override(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "deploy.json"
            cfg.write_text(
                json.dumps(
                    {
                        "deployment": {"mode": "megaui", "platform": "linux", "project_name": "cfgproj"},
                        "images": {
                            "mega2": "registry.example:5000/team/mega2:latest",
                            "nginx": "registry.example:5000/team/nginx:latest",
                            "tag": "v2",
                            "pull_policy": "missing",
                        },
                        "runtime": {"restart_policy": "always"},
                        "access": {"scope": "external"},
                    }
                ),
                encoding="utf-8",
            )
            env = dict(
                os.environ,
                TMPDIR=tmp,
                HOME=tmp,
                DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                **ports,
            )
            for k in ("DL_MODE", "DL_PLATFORM", "DL_RESTART_POLICY", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY", "DL_IMAGE_NGINX", "DL_IMAGE_GATEWAY", "GATEWAY_IMAGE"):
                env.pop(k, None)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; '
                    'GATEWAY_IMAGE="nginx:stable-alpine"; '
                    'dlwb_prepare_override --config "$3" --set images.tag=rc1 --set images.pull_policy=never --set runtime.restart_policy=on-failure',
                    "bash",
                    str(SCRIPT),
                    tmp,
                    str(cfg),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text = (Path(tmp) / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('image: "registry.example:5000/team/mega2:rc1"', _block(text, "mega2"))
            self.assertIn('image: "registry.example:5000/team/nginx:rc1"', _block(text, "nginx"))
            self.assertIn("pull_policy: never", _block(text, "mega2"))
            self.assertIn("pull_policy: never", _block(text, "nginx"))
            self.assertIn("restart: on-failure", _block(text, "mega2"))
            self.assertIn("restart: on-failure", _block(text, "nginx"))
            self.assertIn('restart: "no"', _block(text, "website-db-init"))

    def test_dl26_active_gateway_nginx_with_and_without_ssh(self):
        for platform in ("linux", "macos"):
            for ssh_enabled in (False, True):
                with self.subTest(platform=platform, ssh_enabled=ssh_enabled):
                    with tempfile.TemporaryDirectory() as tmp:
                        state = _state(mode="megaui", platform=platform, deploy_dir=tmp)
                        options_schema.apply_value(state, "access.scope", "external", "cli")
                        options_schema.apply_value(state, "ssh.enabled", ssh_enabled, "cli")
                        options_schema.apply_value(state, "images.nginx", "registry.example:5000/team/nginx:v1", "cli")
                        options_schema.apply_value(state, "images.tag", "rc1", "cli")
                        options_schema.apply_value(state, "images.pull_policy", "never", "cli")
                        options_schema.apply_value(state, "runtime.restart_policy", "on-failure", "cli")
                        text = compose_gen.render_state(state)
                    nginx_block = _block(text, "nginx")
                    self.assertIn('image: "registry.example:5000/team/nginx:rc1"', nginx_block)
                    self.assertIn("pull_policy: never", nginx_block)
                    self.assertIn("restart: on-failure", nginx_block)
                    if platform == "macos":
                        self.assertIn("ports: !override", nginx_block)

        with tempfile.TemporaryDirectory() as tmp:
            local_state = _state(mode="megaui", platform="linux", deploy_dir=tmp)
            options_schema.apply_value(local_state, "access.scope", "local", "cli")
            local_text = compose_gen.render_state(local_state)
            self.assertNotIn("\n  nginx:\n", local_text)

    def test_dl26_restart_gate_fails_closed_and_verifies_per_service(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(
                os.environ,
                TMPDIR=tmp,
                HOME=tmp,
                DL_MODE="megaui",
                DL_PLATFORM="linux",
                DL_PROJECT="team",
                DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                DL_RESTART_POLICY="bogus",
                **ports,
            )
            proc_bad = subprocess.run(
                ["bash", "-c", 'source "$1"; TMP_DIR="$2"; dlwb_prepare_override', "bash", str(SCRIPT), tmp],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, 2)
            self.assertIn("INVALID_VALUE", proc_bad.stderr)

            # DL_RESTART_POLICY=no must apply "no" to every service in megaui mode.
            env["DL_RESTART_POLICY"] = "no"
            proc_no = subprocess.run(
                ["bash", "-c", 'source "$1"; TMP_DIR="$2"; dlwb_prepare_override', "bash", str(SCRIPT), tmp],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_no.returncode, 0, proc_no.stderr)
            out_text = (Path(tmp) / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('restart: "no"', _block(out_text, "mega2"))
            self.assertIn('restart: "no"', _block(out_text, "website-db-init"))

            # Tampering one service block structurally fails verify_images_override even if another block has restart.
            state = compose_gen.load_state_document(Path(tmp) / "dlwb-state.json")
            tampered = Path(tmp) / "tampered.yml"
            tampered.write_text(
                out_text.replace('  mega2:\n    image: "genedna/mega2:latest"\n    pull_policy: always\n    restart: "no"',
                                 '  mega2:\n    image: "genedna/mega2:latest"\n    pull_policy: always\n    restart: always'),
                encoding="utf-8",
            )
            with self.assertRaises(options_schema.ConfigError) as caught:
                compose_gen.verify_images_override(state, tampered)
            self.assertEqual(caught.exception.code, "WAVE1B_RESTART_POLICY_MISSING")

    def test_dl26_legacy_image_and_restart_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = _state(mode="megaui", platform="linux", deploy_dir=tmp)
            options_schema.apply_value(state, "access.scope", "external", "cli")
            options_schema.apply_value(state, "images.megaui", "reg.example/web:pinned", "config")
            options_schema.apply_value(state, "images.megaui_db_init", "reg.example/init:pinned", "config")
            options_schema.apply_value(state, "images.gateway", "reg.example/gw:pinned", "config")
            options_schema.apply_value(state, "images.restart_policy", "always", "config")
            text = compose_gen.render_state(state)
            self.assertIn('image: "reg.example/web:pinned"', _block(text, "megaui-next"))
            self.assertIn('image: "reg.example/init:pinned"', _block(text, "website-db-init"))
            self.assertIn('image: "reg.example/gw:pinned"', _block(text, "nginx"))
            self.assertIn("restart: always", _block(text, "mega2"))
            self.assertIn("restart: always", _block(text, "nginx"))
            self.assertIn('restart: "no"', _block(text, "website-db-init"))

            # Canonical runtime.restart_policy overrides legacy images.restart_policy at equal/higher precedence.
            options_schema.apply_value(state, "runtime.restart_policy", "on-failure", "cli")
            overridden = compose_gen.render_state(state)
            self.assertIn("restart: on-failure", _block(overridden, "mega2"))

            # Reverse precedence round trip: config runtime.restart_policy=always vs cli images.restart_policy=no.
            rev = _state(mode="megaui", platform="linux", deploy_dir=tmp)
            options_schema.apply_value(rev, "runtime.restart_policy", "always", "config")
            options_schema.apply_value(rev, "images.restart_policy", "no", "cli")
            self.assertIn('restart: "no"', _block(compose_gen.render_state(rev), "mega2"))
            doc_path = Path(tmp) / "rev-state.json"
            doc_path.write_text(
                json.dumps(
                    {
                        "values": rev["values"],
                        "value_states": rev["value_states"],
                        "provenance": rev["provenance"],
                    }
                ),
                encoding="utf-8",
            )
            reloaded = compose_gen.load_state_document(doc_path)
            self.assertIn('restart: "no"', _block(compose_gen.render_state(reloaded), "mega2"))

            # Saved deploy-state.json containing legacy image keys loads cleanly.
            legacy_saved = Path(tmp) / "legacy-deploy-state.json"
            legacy_saved.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "values": {
                            "deployment.project_name": "leg",
                            "images.megaui": "reg.example/web:saved",
                            "images.megaui_db_init": "reg.example/init:saved",
                            "images.gateway": "reg.example/gw:saved",
                        },
                    }
                ),
                encoding="utf-8",
            )
            loaded_saved = options_schema.load_state(saved_path=legacy_saved, environ={"MEGA2_DEPLOY_DIR": tmp})
            self.assertEqual(loaded_saved["values"]["images.megaui_next"], "reg.example/web:saved")
            self.assertEqual(loaded_saved["values"]["images.website_db_init"], "reg.example/init:saved")
            self.assertEqual(loaded_saved["values"]["images.nginx"], "reg.example/gw:saved")
            doc_saved = compose_gen.load_state_document(legacy_saved)
            self.assertEqual(doc_saved["values"]["images.megaui_next"], "reg.example/web:saved")

        # Reverse precedence end-to-end through dlwb_prepare_override (--config runtime=always + --set images.restart_policy=no).
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "rev.json"
            cfg.write_text(
                json.dumps({"deployment": {"mode": "megaui", "platform": "linux"}, "runtime": {"restart_policy": "always"}}),
                encoding="utf-8",
            )
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"), **ports)
            env.pop("DL_RESTART_POLICY", None)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; '
                    'dlwb_prepare_override --no-probe --config "$3" --set images.restart_policy=no',
                    "bash",
                    str(SCRIPT),
                    tmp,
                    str(cfg),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            override_text = (Path(tmp) / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn('restart: "no"', _block(override_text, "mega2"))

    def test_dl26_wave1b_override_pipeline_from_wizard_env(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(
                os.environ,
                TMPDIR=tmp,
                HOME=tmp,
                DL_MODE="storage",
                DL_PLATFORM="linux",
                DL_PROJECT="team",
                DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                DL_SSH_ENABLED="false",
                **ports,
            )
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; dlwb_prepare_override; echo "OVERRIDE=$DLWB_OVERRIDE_FILE"',
                    "bash",
                    str(SCRIPT),
                    tmp,
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("OVERRIDE=" + tmp + "/dlwb-override.yml", proc.stdout)
            override = Path(tmp) / "dlwb-override.yml"
            text = override.read_text(encoding="utf-8")
            self.assertIn("ports: !override", text)
            self.assertIn("restart: unless-stopped", text)
            self.assertIn(str(ports["DL_PORT_POSTGRES"]), text)
            self.assertNotIn("15433", text)
            self.assertIn("com.mega2.project", text)

    def test_dl26_image_control_and_oci_tag_and_missing_keys(self):
        state = options_schema.initial_state()
        for bad in ("v1\tbad", "v1\x1b[31m", "v1\x7f", "v1\x01"):
            with self.subTest(bad=bad):
                with self.assertRaises(options_schema.ConfigError) as caught:
                    options_schema.coerce_value("images.mega2", bad)
                self.assertEqual(caught.exception.code, "CONTROL_CHARACTER")

        with tempfile.TemporaryDirectory() as tmp:
            never_written = Path(tmp) / "never-written.yml"
            for bad_tag in ("v1\tbad", "v1\x7f"):
                with self.subTest(bad_tag=bad_tag):
                    rc, error = compose_gen.commit_images(state, never_written, [("images.tag", bad_tag)])
                    self.assertEqual(rc, 2)
                    self.assertEqual(error.code, "CONTROL_CHARACTER")
                    self.assertFalse(never_written.exists())
            for invalid_oci_tag in ("bad/tag", "x:y", "a b", "@sha256:x", "-lead", ".dotlead", "a" * 129):
                with self.subTest(invalid_oci_tag=invalid_oci_tag):
                    rc, error = compose_gen.commit_images(state, never_written, [("images.tag", invalid_oci_tag)])
                    self.assertEqual(rc, 2)
                    self.assertEqual(error.code, "INVALID_VALUE")
                    self.assertFalse(never_written.exists())

            # Missing keys in apply_images must raise ConfigError instead of KeyError.
            incomplete = _state(deploy_dir=tmp)
            del incomplete["values"]["runtime.restart_policy"]
            with self.assertRaises(options_schema.ConfigError) as caught_missing:
                compose_gen.render_state(incomplete)
            self.assertEqual(caught_missing.exception.code, "INVALID_SAVED_STATE")
            self.assertEqual(caught_missing.exception.key, "runtime.restart_policy")

        # Shell env path must reject control characters before trimming.
        ports = _free_ports()
        for bad_env_img in ("registry.example/team/mega2:v1\t", "\t"):
            with self.subTest(bad_env_img=bad_env_img):
                with tempfile.TemporaryDirectory() as tmp:
                    env = dict(
                        os.environ,
                        TMPDIR=tmp,
                        HOME=tmp,
                        DL_MODE="storage",
                        DL_PLATFORM="linux",
                        DL_PROJECT="team",
                        DL_DEPLOY_DIR_CLI=str(Path(tmp) / "state"),
                        DL_IMAGE_MEGA2=bad_env_img,
                        **ports,
                    )
                    proc = subprocess.run(
                        ["bash", "-c", 'source "$1"; TMP_DIR="$2"; dlwb_prepare_override --no-probe', "bash", str(SCRIPT), tmp],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 2)
                    self.assertIn("CONTROL_CHARACTER", proc.stderr)
                    self.assertFalse((Path(tmp) / "dlwb-override.yml").exists())

    def test_dl26_standalone_defaults_ignore_tmpdir_ancestors(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            poison = "registry.example/team/postgres:fixture"
            for name in options_schema.ROOT_COMPOSE_NAMES:
                text = (STAGE / name).read_text(encoding="utf-8").replace("postgres:18.7-alpine3.24", poison)
                (tmp_path / name).write_text(text, encoding="utf-8")
            env = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), MEGA2_DEPLOY_LANG="en")
            proc = subprocess.run(
                [str(SCRIPT), "--print-config"],
                cwd=str(tmp_path),
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            document = json.loads(proc.stdout)
            self.assertEqual(document["values"]["images.postgres"], options_schema._ROOT_IMAGE_DEFAULTS["postgres"])
            self.assertNotEqual(document["values"]["images.postgres"], poison)
            self.assertEqual(
                options_schema._ROOT_IMAGE_DEFAULTS,
                options_schema.load_root_images(STAGE),
            )

    def test_dl26_restart_policy_save_load_round_trip(self):
        from deploy_local.py import config_loader

        with tempfile.TemporaryDirectory() as tmp:
            state = _state(mode="megaui", platform="linux", deploy_dir=tmp)
            options_schema.apply_value(state, "runtime.restart_policy", "always", "config")
            options_schema.apply_value(state, "images.restart_policy", "no", "cli")
            self.assertEqual(options_schema.resolve_restart_policy(state), "no")
            saved = Path(tmp) / "deploy-state.json"
            config_loader.save_explicit_state(state, saved, environ={"HOME": tmp, "MEGA2_DEPLOY_DIR": tmp})
            document = json.loads(saved.read_text(encoding="utf-8"))
            self.assertEqual(document["schema_version"], 1)
            self.assertEqual(document["values"]["runtime.restart_policy"], "no")
            self.assertNotIn("images.restart_policy", document["values"])
            reloaded = options_schema.load_state(saved_path=saved, environ={"HOME": tmp, "MEGA2_DEPLOY_DIR": tmp})
            self.assertEqual(options_schema.resolve_restart_policy(reloaded), "no")
            self.assertIn('restart: "no"', _block(compose_gen.render_state(reloaded), "mega2"))

    def test_dl26_macos_probe_uses_final_json_image_and_pull_policy(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            docker_log = tmp_path / "docker.log"
            fake_docker = bin_dir / "docker"
            fake_docker.write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                "exit 0\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o700)
            (tmp_path / "config.json").write_text(
                json.dumps({"services": {"redis": {"image": "redis:8.10.1-alpine3.23"}}}),
                encoding="utf-8",
            )
            (tmp_path / "final.json").write_text(
                json.dumps(
                    {
                        "services": {
                            "redis": {
                                "image": "registry.example/team/redis:mirror",
                                "pull_policy": "never",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                **ports,
            )
            env.pop("DL06_PROBE_IMAGE", None)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; PLATFORM=macos; RECREATE=0; PROJECT=probe1; '
                    'DEPLOY_PULL_POLICY=never; dl06_orb_dns_probe',
                    "bash",
                    str(SCRIPT),
                    str(tmp_path),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            docker_calls = docker_log.read_text(encoding="utf-8").splitlines()
            self.assertTrue(
                any(
                    "run --rm --pull never" in line and "registry.example/team/redis:mirror" in line
                    for line in docker_calls
                ),
                docker_calls,
            )
            self.assertFalse(
                any("redis:8.10.1-alpine3.23" in line for line in docker_calls),
                docker_calls,
            )

    def test_dl26_wizard_prepare_confirm_and_edit_images_keep_preserves_pins(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            (state_dir / "deploy-state.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "values": {
                            "deployment.project_name": "wizpin",
                            "images.mega2": "registry.example:5000/team/mega2:latest",
                            "images.megaui_next": "registry.example:5000/team/megaui:latest",
                            "images.website_db_init": "registry.example:5000/team/megaui-db-init:latest",
                            "images.megaui_collab": "registry.example:5000/team/megaui-collab:latest",
                            "images.nginx": "registry.example:5000/team/nginx:latest",
                            "images.tag": "rc1",
                            "images.pull_policy": "never",
                        },
                    }
                ),
                encoding="utf-8",
            )
            compose_src = (STAGE / "linux-megaui-compose.yml").read_text(encoding="utf-8")
            compose_file = tmp_path / "linux-megaui-compose.yml"
            compose_file.write_text(compose_src, encoding="utf-8")
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            (bin_dir / "docker").write_text(
                "#!/usr/bin/env bash\n"
                'has_fmt=0\n'
                'for a in "$@"; do\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                "  PYTHONDONTWRITEBYTECODE=1 python3 -I -B - <<'PY'\n"
                "import json\n"
                "print(json.dumps({\n"
                '  "name": "mega2-megaui-linux",\n'
                '  "services": {\n'
                '    "mega2": {"image": "genedna/mega2:latest", "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"}},\n'
                '    "megaui-next": {"image": "genedna/megaui:latest", "environment": {}},\n'
                '    "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},\n'
                '    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},\n'
                '    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},\n'
                '    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},\n'
                '    "rustfs": {"image": "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "environment": {}},\n'
                '    "rustfs-init": {"image": "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a"}\n'
                "  },\n"
                '  "x-mega-gateway": {"image": "nginx:stable-alpine", "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222}}\n'
                "}))\n"
                "PY\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_DIR=str(state_dir),
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
                **ports,
            )
            for k in ("DL_MODE", "DL_PLATFORM", "DL_IMAGE_MEGA2", "DL_IMAGE_WEB", "DL_IMAGE_DBINIT", "DL_IMAGE_COLLAB", "DL_IMAGE_NGINX", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY", "DL_CONFIG_FILE", "MEGA2_CONFIG"):
                env.pop(k, None)

            # 1) Stock prepare_deployment + edit_images Enter-keep on Mega2, MegaUI, and Pull policy.
            script_keep = (
                'set -euo pipefail; exec 4>&1; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'HOST_OS=linux; RECREATE=0; DEPLOY_PULL_POLICY=always; '
                'resolve_state_dir; prepare_deployment "$2"; '
                'printf "SEEDED:%s|%s|%s|%s|%s|%s\\n" "$IMAGE_MEGA2" "$IMAGE_WEB" "$IMAGE_DBINIT" "$IMAGE_COLLAB" "$GATEWAY_IMAGE" "$DEPLOY_PULL_POLICY"; '
                'MENU_SEQ=(2 3 4 3 1); MENU_IDX=0; '
                'setup_menu() { MENU_CHOICE=${MENU_SEQ[$MENU_IDX]}; MENU_IDX=$((MENU_IDX + 1)); }; '
                'prompt_line() { PROMPT_REPLY=""; }; '
                'prompt_default() { PROMPT_REPLY="$2"; }; '
                'edit_images; '
                'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN=workspace.mega2.internal; '
                'GW_WEB=8443; GW_GIT=9443; GW_S3=10443; GW_SSH=2222; '
                'print_details; '
                'printf "FLAGS:%s:%s:%s:%s:%s\\n" "$DL26_WIZARD_IMAGE_MEGA2_EDITED" "$DL26_WIZARD_IMAGE_WEB_EDITED" "$DL26_WIZARD_IMAGE_DBINIT_EDITED" "$DL26_WIZARD_IMAGE_COLLAB_EDITED" "$DL26_WIZARD_PULL_EDITED"; '
                'reset_builder_env; dlwb_prepare_override --from-apply-stack --no-probe; '
                'cp "$TMP_DIR/dlwb-override.yml" "$3"'
            )
            keep_out = tmp_path / "keep-override.yml"
            proc_keep = subprocess.run(
                ["bash", "-c", script_keep, "bash", str(SCRIPT), str(compose_file), str(keep_out)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_keep.returncode, 0, proc_keep.stdout + proc_keep.stderr)
            self.assertIn(
                "SEEDED:registry.example:5000/team/mega2:rc1|registry.example:5000/team/megaui:rc1|registry.example:5000/team/megaui-db-init:rc1|registry.example:5000/team/megaui-collab:rc1|registry.example:5000/team/nginx:rc1|never",
                proc_keep.stdout,
            )
            self.assertIn("FLAGS:0:0:0:0:0", proc_keep.stdout)
            self.assertIn("Gateway image", proc_keep.stdout)
            self.assertIn("registry.example:5000/team/nginx:rc1", proc_keep.stdout)
            self.assertNotIn("nginx:stable-alpine", proc_keep.stdout)
            keep_yml = keep_out.read_text(encoding="utf-8")
            self.assertIn('image: "registry.example:5000/team/mega2:rc1"', _block(keep_yml, "mega2"))
            self.assertIn('image: "registry.example:5000/team/megaui:rc1"', _block(keep_yml, "megaui-next"))
            self.assertIn('image: "registry.example:5000/team/megaui-db-init:rc1"', _block(keep_yml, "website-db-init"))
            self.assertIn('image: "registry.example:5000/team/megaui-collab:rc1"', _block(keep_yml, "megaui-collab"))
            self.assertIn('image: "registry.example:5000/team/nginx:rc1"', _block(keep_yml, "nginx"))
            self.assertIn("pull_policy: never", _block(keep_yml, "mega2"))

            # 2) Explicit edit back to stock genedna/mega2:latest and pull=missing must take effect while preserving untouched MegaUI pins.
            script_change = (
                'set -euo pipefail; exec 4>&1; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'HOST_OS=linux; RECREATE=0; DEPLOY_PULL_POLICY=always; '
                'resolve_state_dir; prepare_deployment "$2"; '
                'MENU_SEQ=(2 4 2 1); MENU_IDX=0; '
                'setup_menu() { MENU_CHOICE=${MENU_SEQ[$MENU_IDX]}; MENU_IDX=$((MENU_IDX + 1)); }; '
                'prompt_line() { PROMPT_REPLY=""; }; '
                'prompt_default() { PROMPT_REPLY="latest"; }; '
                'edit_images; '
                'printf "FLAGS:%s:%s:%s:%s:%s\\n" "$DL26_WIZARD_IMAGE_MEGA2_EDITED" "$DL26_WIZARD_IMAGE_WEB_EDITED" "$DL26_WIZARD_IMAGE_DBINIT_EDITED" "$DL26_WIZARD_IMAGE_COLLAB_EDITED" "$DL26_WIZARD_PULL_EDITED"; '
                'reset_builder_env; dlwb_prepare_override --from-apply-stack --no-probe; '
                'cp "$TMP_DIR/dlwb-override.yml" "$3"'
            )
            chg_out = tmp_path / "chg-override.yml"
            proc_chg = subprocess.run(
                ["bash", "-c", script_change, "bash", str(SCRIPT), str(compose_file), str(chg_out)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_chg.returncode, 0, proc_chg.stdout + proc_chg.stderr)
            self.assertIn("FLAGS:1:0:0:0:1", proc_chg.stdout)
            chg_yml = chg_out.read_text(encoding="utf-8")
            self.assertIn('image: "genedna/mega2:rc1"', _block(chg_yml, "mega2"))
            self.assertIn('image: "registry.example:5000/team/megaui:rc1"', _block(chg_yml, "megaui-next"))
            self.assertIn("pull_policy: missing", _block(chg_yml, "mega2"))

    def test_dl26_template_gateway_default_does_not_clobber_configured_nginx(self):
        ports = _free_ports()
        for source_kind in ("config", "saved"):
            with self.subTest(source_kind=source_kind):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    stock_json = tmp_path / "stock.json"
                    stock_json.write_text(
                        json.dumps(
                            {
                                "services": {
                                    "mega2": {"image": "genedna/mega2:latest", "environment": {}},
                                    "megaui-next": {"image": "genedna/megaui:latest", "environment": {}},
                                    "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},
                                    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},
                                },
                                "x-mega-gateway": {
                                    "image": "nginx:stable-alpine",
                                    "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222},
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                    extra_flag = ""
                    extra_arg = ""
                    if source_kind == "saved":
                        (state_dir / "deploy-state.json").write_text(
                            json.dumps(
                                {
                                    "schema_version": 1,
                                    "values": {
                                        "deployment.mode": "megaui",
                                        "deployment.platform": "linux",
                                        "deployment.project_name": "ngpin",
                                        "access.scope": "external",
                                        "images.nginx": "registry.example:5000/team/nginx:latest",
                                        "images.tag": "rc1",
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                    else:
                        cfg_file = tmp_path / "ngcfg.json"
                        cfg_file.write_text(
                            json.dumps(
                                {
                                    "deployment": {"mode": "megaui", "platform": "linux", "project_name": "ngpin"},
                                    "access": {"scope": "external"},
                                    "images": {
                                        "nginx": "registry.example:5000/team/nginx:latest",
                                        "tag": "rc1",
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                        extra_flag = '--config "$4"'
                        extra_arg = str(cfg_file)
                    env = dict(
                        os.environ,
                        TMPDIR=str(tmp_path),
                        HOME=str(tmp_path),
                        DL_DEPLOY_DIR_CLI=str(state_dir),
                        **ports,
                    )
                    for k in ("DL_IMAGE_NGINX", "DL_IMAGE_GATEWAY", "GATEWAY_IMAGE", "DL_CONFIG_FILE", "MEGA2_CONFIG"):
                        env.pop(k, None)
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; TMP_DIR="$2"; make_py_runtime; '
                            'run_py choices "$3" megaui >"$TMP_DIR/choices"; '
                            'while IFS= read -r -d "" k && IFS= read -r -d "" v; do printf -v "$k" "%s" "$v"; done <"$TMP_DIR/choices"; '
                            'export GATEWAY_IMAGE; '
                            f'dlwb_prepare_override --no-probe {extra_flag}',
                            "bash",
                            str(SCRIPT),
                            str(tmp_path),
                            str(stock_json),
                            extra_arg,
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    override_text = (tmp_path / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn('image: "registry.example:5000/team/nginx:rc1"', _block(override_text, "nginx"))
                    self.assertNotIn("nginx:rc1", override_text.replace("registry.example:5000/team/nginx:rc1", ""))

    def test_dl26_external_ssh_keeps_distinct_internal_and_gateway_ports(self):
        ports = _free_ports()
        ports["DL_PORT_SSH"] = "13222"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                DL_MODE="storage",
                DL_PLATFORM="linux",
                DL_PROJECT="extssh",
                DL_DEPLOY_DIR_CLI=str(tmp_path / "state"),
                DL_ACCESS="external",
                DL_BIND_IP="192.0.2.24",
                DL_SSH_ENABLED="true",
                DL_PORT_GW_WEB="18443",
                DL_PORT_GW_GIT="19443",
                DL_PORT_GW_OBJECT="20443",
                DL_PORT_GW_SSH="2222",
                **ports,
            )
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; dlwb_prepare_override --no-probe',
                    "bash",
                    str(SCRIPT),
                    str(tmp_path),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            state_doc = json.loads((tmp_path / "dlwb-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state_doc["values"]["ports.mega2_ssh"], 13222)
            self.assertEqual(state_doc["values"]["ports.gateway_ssh"], 2222)
            override_text = (tmp_path / "dlwb-override.yml").read_text(encoding="utf-8")
            mega2_block = _block(override_text, "mega2")
            self.assertIn('"--ssh-port"', mega2_block)
            self.assertIn('"13222"', mega2_block)
            self.assertNotIn('"12222"', mega2_block)
            nginx_block = _block(override_text, "nginx")
            self.assertIn("restart: unless-stopped", nginx_block)

            # Verify gateway overlay + dlwb-override preserve both 13222 (mega2) and 2222 (nginx).
            sys.path.insert(0, str(STAGE / "scripts"))
            from deploy_local.py import app as dl_app
            base_cfg = compose_gen._default_base_compose_config("linux", "storage-only")
            base_cfg["services"]["mega2"]["command"] = [
                "service", "multi", "http", "ssh",
                "--host", "127.0.0.1", "-p", str(ports["DL_PORT_MEGA2"]), "--ssh-port", "13222",
            ]
            eff_path = tmp_path / "effective.json"
            gw_path = tmp_path / "gateway.json"
            gw_dir = tmp_path / "state" / "secrets" / "extssh"
            gw_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            eff_path.write_text(json.dumps(base_cfg), encoding="utf-8")
            rc_gw = dl_app.gateway_overlay(
                str(eff_path), str(gw_path), str(gw_dir),
                "192.0.2.24", "workspace.mega2.internal", "", "19443", "20443", "2222",
            )
            self.assertIsNone(rc_gw)
            gw_doc = json.loads(gw_path.read_text(encoding="utf-8"))
            self.assertEqual(gw_doc["services"]["nginx"]["labels"]["ai.gitmega.ssh-port"], "2222")
            state_loaded = compose_gen.load_state_document(tmp_path / "dlwb-state.json")
            bindings = {b["key"]: b for b in options_schema.validate_port_bindings(state_loaded)}
            self.assertEqual(bindings["ports.mega2_ssh"]["host_port"], 13222)
            self.assertEqual(bindings["ports.gateway_ssh"]["host_port"], 2222)

    def test_dl26_incomplete_full_state_document_rejected_before_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            full_doc_path = tmp_path / "full-state.json"
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                DL_MODE="storage-only",
                DL_PLATFORM="linux",
                DL_PROJECT="incst",
                DL_DEPLOY_DIR_CLI=str(tmp_path / "state"),
                DL_PULL_POLICY="never",
            )
            compose_gen_py = STAGE / "scripts" / "deploy_local" / "py" / "compose_gen.py"
            proc_gen = subprocess.run(
                [sys.executable, "-I", "-B", str(compose_gen_py), "state-from-env", str(full_doc_path)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_gen.returncode, 0, proc_gen.stderr)
            doc = json.loads(full_doc_path.read_text(encoding="utf-8"))
            for section in ("values", "value_states", "provenance"):
                doc[section].pop("images.pull_policy")
            incomplete_path = tmp_path / "incomplete-state.json"
            incomplete_path.write_text(json.dumps(doc), encoding="utf-8")
            out_path = tmp_path / "never-created.yml"
            proc_prep = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(compose_gen_py),
                    "prepare-state",
                    str(incomplete_path),
                    str(out_path),
                    "--no-probe",
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_prep.returncode, 2)
            self.assertFalse(out_path.exists())
            err_doc = json.loads(proc_prep.stderr)["error"]
            self.assertEqual(err_doc["code"], "INVALID_SAVED_STATE")
            self.assertEqual(err_doc["key"], "images.pull_policy")

            # Sparse schema_version=1 saved state remains supported.
            sparse_saved = tmp_path / "deploy-state.json"
            sparse_saved.write_text(
                json.dumps({"schema_version": 1, "values": {"images.pull_policy": "never"}}),
                encoding="utf-8",
            )
            loaded = compose_gen.load_state_document(sparse_saved)
            self.assertEqual(loaded["values"]["images.pull_policy"], "never")

    def test_dl26_restart_policy_equal_precedence_tie_prefers_canonical(self):
        ports = _free_ports()
        for canon_val, legacy_val in (("on-failure", "always"), ("no", "always")):
            with self.subTest(canon_val=canon_val, legacy_val=legacy_val):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    cfg = tmp_path / "tie.json"
                    cfg.write_text(
                        json.dumps(
                            {
                                "deployment": {"mode": "megaui", "platform": "linux", "project_name": "tieproj"},
                                "images": {"restart_policy": legacy_val},
                                "runtime": {"restart_policy": canon_val},
                            }
                        ),
                        encoding="utf-8",
                    )
                    from deploy_local.py import config_loader
                    loaded = config_loader.load_state(config_path=cfg, environ={})
                    self.assertEqual(options_schema.resolve_restart_policy(loaded), canon_val)
                    env = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), DL_DEPLOY_DIR_CLI=str(tmp_path / "state"), **ports)
                    env.pop("DL_RESTART_POLICY", None)
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; TMP_DIR="$2"; dlwb_prepare_override --no-probe --config "$3"',
                            "bash",
                            str(SCRIPT),
                            str(tmp_path),
                            str(cfg),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    override_text = (tmp_path / "dlwb-override.yml").read_text(encoding="utf-8")
                    expected = 'restart: "no"' if canon_val == "no" else f"restart: {canon_val}"
                    self.assertIn(expected, _block(override_text, "mega2"))

    def test_dl26_public_cli_print_config_pull_policy_read_only(self):
        for policy in ("always", "missing", "never"):
            with self.subTest(policy=policy):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    cfg = tmp_path / "cfg.json"
                    cfg.write_text(json.dumps({"images": {"pull_policy": "missing"}}), encoding="utf-8")
                    env = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), MEGA2_DEPLOY_DIR=str(state_dir))
                    proc = subprocess.run(
                        [str(SCRIPT), "--config", str(cfg), "--set", f"images.pull_policy={policy}", "--print-config"],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    doc = json.loads(proc.stdout)
                    self.assertEqual(doc["values"]["images.pull_policy"], policy)
                    self.assertEqual(doc["provenance"]["images.pull_policy"], "cli")
                    self.assertFalse(state_dir.exists())

    def test_dl26_wizard_explicit_edit_beats_inherited_dl_image_env(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            (state_dir / "deploy-state.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "values": {
                            "deployment.project_name": "wizpin",
                            "images.mega2": "registry.example:5000/team/mega2:latest",
                            "images.megaui_next": "registry.example:5000/team/megaui:latest",
                            "images.website_db_init": "registry.example:5000/team/megaui-db-init:latest",
                            "images.megaui_collab": "registry.example:5000/team/megaui-collab:latest",
                            "images.nginx": "registry.example:5000/team/nginx:latest",
                            "images.tag": "rc1",
                            "images.pull_policy": "never",
                        },
                    }
                ),
                encoding="utf-8",
            )
            compose_src = (STAGE / "linux-megaui-compose.yml").read_text(encoding="utf-8")
            compose_file = tmp_path / "linux-megaui-compose.yml"
            compose_file.write_text(compose_src, encoding="utf-8")
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            (bin_dir / "docker").write_text(
                "#!/usr/bin/env bash\n"
                'has_fmt=0\n'
                'for a in "$@"; do\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                "  PYTHONDONTWRITEBYTECODE=1 python3 -I -B - <<'PY'\n"
                "import json\n"
                "print(json.dumps({\n"
                '  "name": "mega2-megaui-linux",\n'
                '  "services": {\n'
                '    "mega2": {"image": "genedna/mega2:latest", "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"}},\n'
                '    "megaui-next": {"image": "genedna/megaui:latest", "environment": {}},\n'
                '    "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},\n'
                '    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},\n'
                '    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},\n'
                '    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},\n'
                '    "rustfs": {"image": "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "environment": {}},\n'
                '    "rustfs-init": {"image": "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a"}\n'
                "  },\n"
                '  "x-mega-gateway": {"image": "nginx:stable-alpine", "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222}}\n'
                "}))\n"
                "PY\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_DIR=str(state_dir),
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
                DL_IMAGE_MEGA2="registry.example:5000/old/mega2:latest",
                **ports,
            )
            for k in ("DL_MODE", "DL_PLATFORM", "DL_IMAGE_WEB", "DL_IMAGE_DBINIT", "DL_IMAGE_COLLAB", "DL_IMAGE_NGINX", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY", "DL_CONFIG_FILE", "MEGA2_CONFIG"):
                env.pop(k, None)
            script = (
                'set -euo pipefail; exec 4>&1; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'HOST_OS=linux; RECREATE=0; DEPLOY_PULL_POLICY=always; '
                'resolve_state_dir; prepare_deployment "$2"; '
                'MENU_SEQ=(2 1); MENU_IDX=0; '
                'setup_menu() { MENU_CHOICE=${MENU_SEQ[$MENU_IDX]}; MENU_IDX=$((MENU_IDX + 1)); }; '
                'prompt_line() { PROMPT_REPLY=""; }; '
                'prompt_default() { PROMPT_REPLY="latest"; }; '
                'edit_images; '
                'printf "FLAGS:%s IMAGE:%s CALLER:%s\\n" "$DL26_WIZARD_IMAGE_MEGA2_EDITED" "$IMAGE_MEGA2" "${DL_IMAGE_MEGA2:-}"; '
                'reset_builder_env; dlwb_prepare_override --from-apply-stack --no-probe; '
                'cp "$TMP_DIR/dlwb-override.yml" "$3"'
            )
            out = tmp_path / "edit-override.yml"
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(SCRIPT), str(compose_file), str(out)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("FLAGS:1 IMAGE:genedna/mega2:latest", proc.stdout)
            text = out.read_text(encoding="utf-8")
            self.assertIn('image: "genedna/mega2:rc1"', _block(text, "mega2"))
            self.assertNotIn("registry.example:5000/old/mega2:rc1", text)
            self.assertIn('image: "registry.example:5000/team/megaui:rc1"', _block(text, "megaui-next"))

    def _apply_stack_storage_fixture(
        self,
        tmp_path,
        extra_env=None,
        fail_dlwb_mv=False,
        fail_gateway_rm=False,
        remove_meta_before_dlwb_fail=None,
    ):
        ports = _free_ports()
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir(mode=0o700)
        docker_log = tmp_path / "docker.log"
        base_json = json.dumps(
            {
                "services": {
                    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                    "rustfs": {"image": "rustfs/rustfs:1.0.7", "environment": {}},
                    "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                    "mega2": {"image": "genedna/mega2:latest", "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"}},
                    "nginx": {"image": "nginx:stable-alpine", "environment": {}},
                },
                "networks": {"default": {}},
                "volumes": {"pg_data": {}, "redis_data": {}, "rustfs_data": {}, "mega2_data": {}},
            }
        )
        (tmp_path / "base.json").write_text(base_json, encoding="utf-8")
        _write_apply_stack_fake_docker(bin_dir, tmp_path, docker_log, "pcheck")
        fake_curl = bin_dir / "curl"
        fake_curl.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n',
            encoding="utf-8",
        )
        fake_curl.chmod(0o700)
        if fail_dlwb_mv:
            rm_meta_hook = ""
            if remove_meta_before_dlwb_fail:
                rm_meta_hook = (
                    f'  if [[ -n "${{TMP_DIR:-}}" ]]; then /bin/rm -f "$TMP_DIR/dl26-override-snap/{remove_meta_before_dlwb_fail}"; fi\n'
                )
            fake_mv = bin_dir / "mv"
            fake_mv.write_text(
                "#!/usr/bin/env bash\n"
                'dest="${@: -1}"\n'
                'if [[ "$dest" == */dlwb-override.yml ]]; then\n'
                + rm_meta_hook
                + '  printf "%s\\n" "simulated mv failure for $dest" >&2\n'
                "  exit 1\n"
                "fi\n"
                'exec /bin/mv "$@"\n',
                encoding="utf-8",
            )
            fake_mv.chmod(0o700)
            # Current apply_stack publishes dlwb-override.yml through
            # dl08-publish-override, which does not call mv. Keep the mv hook
            # for the legacy publish branch and fail the live publish command.
            (bin_dir / "fail-dlwb-publish").write_text(
                remove_meta_before_dlwb_fail or "",
                encoding="utf-8",
            )
        if fail_gateway_rm:
            fake_rm = bin_dir / "rm"
            fake_rm.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do\n'
                '  if [[ "$arg" == */gateway.json ]]; then\n'
                '    printf "%s\\n" "simulated rm failure for $arg" >&2\n'
                "    exit 1\n"
                "  fi\n"
                "done\n"
                'exec /bin/rm "$@"\n',
                encoding="utf-8",
            )
            fake_rm.chmod(0o700)
        compose_src = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        (tmp_path / "linux-storage-only-compose.yml").write_text(compose_src, encoding="utf-8")
        rustfs_dir = tmp_path / "rustfs-data"
        rustfs_dir.mkdir(mode=0o700)
        env = dict(
            os.environ,
            TMPDIR=str(tmp_path),
            HOME=str(tmp_path),
            PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
            MEGA2_DEPLOY_LANG="en",
            NO_COLOR="1",
            DL_DEPLOY_DIR_CLI=str(tmp_path / "state"),
            **ports,
        )
        for k in ("DL_MODE", "DL_PLATFORM", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY", "DL_CONFIG_FILE", "MEGA2_CONFIG", "DL_IMAGE_MEGA2"):
            env.pop(k, None)
        if extra_env:
            env.update(extra_env)
        return env

    def _run_apply_stack(self, tmp_path, env, access="external"):
        bind_ip = "192.0.2.24" if access == "external" else "127.0.0.1"
        domain = "workspace.mega2.internal" if access == "external" else ""
        return subprocess.run(
            [
                "bash",
                "-c",
                'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                'exec 4>&2; tui_init; '
                'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT=pcheck; '
                'DEPLOY_DIR="$2/state"; STATE_DIR="$2/state"; '
                'AUTHORITY_ROOT="$2/state/secrets/pcheck"; '
                'GATEWAY_DIR="$AUTHORITY_ROOT"; '
                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                'COMPOSE_DIR="$2"; COMPOSE_FILE="$2/linux-storage-only-compose.yml"; '
                'DISPLAY_COMPOSE_FILE="$COMPOSE_FILE"; '
                f'ACCESS={access}; BIND_IP={bind_ip}; DOMAIN="{domain}"; '
                'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                'SSH_ENABLED=false; PORT_SSH=""; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                'VOLUME_ACTION=create; VOL_DIR_RUSTFS="$2/rustfs-data"; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                'IMAGE_MEGA2=genedna/mega2:latest; '
                'DEPLOY_PULL_POLICY=${MEGA2_DEPLOY_PULL_POLICY:-always}; '
                'DL26_WIZARD_IMAGE_MEGA2_EDITED=0; DL26_WIZARD_IMAGE_WEB_EDITED=0; '
                'DL26_WIZARD_IMAGE_DBINIT_EDITED=0; DL26_WIZARD_IMAGE_COLLAB_EDITED=0; '
                'DL26_WIZARD_PULL_EDITED=0; '
                'cp "$2/base.json" "$TMP_DIR/config.json"; '
                'export TMP_DIR; '
                'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { dl-volumes-stub; }; '
                'if [[ -f "$2/bin/fail-dlwb-publish" ]]; then '
                'DL59_FAIL_DLWB_MARKER="$2/bin/fail-dlwb-publish"; '
                'declare -f dl06_run_compose_gen >/dev/null || exit 97; '
                'eval "$(declare -f dl06_run_compose_gen | sed "1s/^dl06_run_compose_gen/dl06_run_compose_gen_unwrapped/")"; '
                'dl06_run_compose_gen() { '
                'if [[ "${1:-}" == "dl08-publish-override" ]]; then '
                'meta=$(cat "$DL59_FAIL_DLWB_MARKER"); '
                'if [[ -n "$meta" && -n "${TMP_DIR:-}" ]]; then /bin/rm -f "$TMP_DIR/dl26-override-snap/$meta"; fi; '
                'printf "%s\\n" "simulated dlwb publish failure" >&2; '
                'return 1; '
                'fi; '
                'dl06_run_compose_gen_unwrapped "$@"; '
                '}; '
                'fi; '
                'apply_stack',
                "bash",
                str(SCRIPT),
                str(tmp_path),
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_dl26_saved_state_env_and_set_reach_apply_stack_override(self):
        for channel in ("saved", "env", "set"):
            with self.subTest(channel=channel):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    extra_env = {}
                    policy = "never"
                    if channel == "saved":
                        (state_dir / "deploy-state.json").write_text(
                            json.dumps(
                                {
                                    "schema_version": 1,
                                    "values": {
                                        "deployment.project_name": "pcheck",
                                        "images.pull_policy": policy,
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                    elif channel == "env":
                        extra_env["MEGA2_DEPLOY_PULL_POLICY"] = policy
                    else:
                        proc_cli = subprocess.run(
                            [str(SCRIPT), "--set", f"images.pull_policy={policy}", "--print-config"],
                            env=dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), MEGA2_DEPLOY_DIR=str(state_dir)),
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(proc_cli.returncode, 0, proc_cli.stderr)
                        doc = json.loads(proc_cli.stdout)
                        self.assertEqual(doc["values"]["images.pull_policy"], policy)
                        self.assertFalse((state_dir / "deploy-state.json").exists())
                        (state_dir / "deploy-state.json").write_text(
                            json.dumps(
                                {
                                    "schema_version": 1,
                                    "values": {
                                        "deployment.project_name": "pcheck",
                                        "images.pull_policy": doc["values"]["images.pull_policy"],
                                    },
                                }
                            ),
                            encoding="utf-8",
                        )
                    env = self._apply_stack_storage_fixture(tmp_path, extra_env=extra_env)
                    proc = self._run_apply_stack(tmp_path, env)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    override_yml = (state_dir / "secrets" / "pcheck" / "dlwb-override.yml").read_text(encoding="utf-8")
                    self.assertIn(f"pull_policy: {policy}", _block(override_yml, "mega2"))
                    self.assertIn(f"pull_policy: {policy}", _block(override_yml, "nginx"))

    def test_dl26_failed_dlwb_publish_restores_previous_overrides(self):
        cases = (
            ("prior_present_external", True, "external", True, False),
            ("prior_absent_gateway_external", False, "external", True, False),
            ("external_to_local_dlwb_mv_fails", True, "local", True, False),
            ("external_to_local_gateway_rm_fails", True, "local", False, True),
        )
        for name, has_prior_gw, access, fail_mv, fail_rm in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    authority = state_dir / "secrets" / "pcheck"
                    authority.mkdir(mode=0o700, parents=True)
                    previous = {
                        authority / "deploy-local.compose.yml": b"PREVIOUS_OVERRIDE_BYTES\n",
                        authority / "scope-labels.yml": b"PREVIOUS_SCOPE_BYTES\n",
                        authority / "dlwb-override.yml": b"PREVIOUS_DLWB_BYTES\n",
                        authority / "override.yml": b"PREVIOUS_OVERRIDE_ALIAS_BYTES\n",
                        authority / "scope-override.yml": b"PREVIOUS_SCOPE_OVERRIDE_BYTES\n",
                    }
                    gw_path = authority / "gateway.json"
                    if has_prior_gw:
                        previous[gw_path] = b'{"services":{"nginx":{"image":"old-gw"}}}\n'
                    for path, payload in previous.items():
                        _plant_private(path, payload)
                    env = self._apply_stack_storage_fixture(
                        tmp_path,
                        extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"},
                        fail_dlwb_mv=fail_mv,
                        fail_gateway_rm=fail_rm,
                    )
                    proc = self._run_apply_stack(tmp_path, env, access=access)
                    self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    for path, payload in previous.items():
                        self.assertTrue(path.exists(), path)
                        self.assertEqual(path.read_bytes(), payload, path)
                    if not has_prior_gw:
                        self.assertFalse(gw_path.exists(), gw_path)

    def test_dl26_missing_staged_dlwb_override_mid_publish_rolls_back_under_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            authority = state_dir / "secrets" / "pcheck"
            authority.mkdir(mode=0o700, parents=True)
            previous = {
                authority / "deploy-local.compose.yml": b"PREVIOUS_OVERRIDE_BYTES\n",
                authority / "scope-labels.yml": b"PREVIOUS_SCOPE_BYTES\n",
                authority / "dlwb-override.yml": b"PREVIOUS_DLWB_BYTES\n",
                authority / "override.yml": b"PREVIOUS_OVERRIDE_ALIAS_BYTES\n",
                authority / "scope-override.yml": b"PREVIOUS_SCOPE_OVERRIDE_BYTES\n",
                authority / "gateway.json": b'{"services":{"nginx":{"image":"old-gw"}}}\n',
            }
            for path, payload in previous.items():
                _plant_private(path, payload)
            env = self._apply_stack_storage_fixture(
                tmp_path,
                extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"},
            )
            bin_dir = tmp_path / "bin"
            lock_probe = tmp_path / "lock-held-during-missing-dlwb-rollback"
            fake_mv = bin_dir / "mv"
            fake_mv.write_text(
                "#!/usr/bin/env bash\n"
                'dest="${@: -1}"\n'
                '/bin/mv "$@" || exit 1\n'
                'if [[ "$dest" == */gateway.json ]]; then\n'
                '  /bin/rm -f "$TMP_DIR/dlwb-override.yml"\n'
                "fi\n",
                encoding="utf-8",
            )
            fake_mv.chmod(0o700)
            fake_cp = bin_dir / "cp"
            fake_cp.write_text(
                "#!/usr/bin/env bash\n"
                'dest="${@: -1}"\n'
                'if [[ "$dest" == */.scope-labels.yml.restore.* ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'import fcntl, sys\n'
                'fd = open(sys.argv[1], "a")\n'
                'try:\n'
                '    fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                '    open(sys.argv[2], "w").write("UNLOCKED")\n'
                'except BlockingIOError:\n'
                '    open(sys.argv[2], "w").write("LOCKED")\n'
                f'\' "{authority / "install.lock"}" "{lock_probe}"\n'
                "fi\n"
                'exec /bin/cp "$@"\n',
                encoding="utf-8",
            )
            fake_cp.chmod(0o700)
            proc = self._run_apply_stack(tmp_path, env, access="external")
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(lock_probe.read_text(encoding="utf-8"), "LOCKED")
            docker_calls = (tmp_path / "docker.log").read_text(encoding="utf-8")
            self.assertNotIn(" up ", docker_calls)
            self.assertNotIn(" down ", docker_calls)
            self.assertEqual(list(authority.glob(".m2w.*")), [])
            for path, payload in previous.items():
                self.assertTrue(path.exists(), path)
                self.assertEqual(path.read_bytes(), payload, path)

    def test_dl26_missing_or_corrupt_meta_preserves_destination_and_surfaces_error(self):
        # End-to-end apply_stack fixture: deleting scope-labels.meta right before dlwb-override mv fails
        # must preserve the live scope-labels.yml intact instead of rm -f'ing it, restore all other files,
        # retain backup evidence, and surface the incomplete recovery error.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            authority = state_dir / "secrets" / "pcheck"
            authority.mkdir(mode=0o700, parents=True)
            scope_labels = authority / "scope-labels.yml"
            previous = {
                authority / "deploy-local.compose.yml": b"PREVIOUS_OVERRIDE_BYTES\n",
                scope_labels: b"PREVIOUS_SCOPE_BYTES\n",
                authority / "dlwb-override.yml": b"PREVIOUS_DLWB_BYTES\n",
                authority / "override.yml": b"PREVIOUS_OVERRIDE_ALIAS_BYTES\n",
                authority / "scope-override.yml": b"PREVIOUS_SCOPE_OVERRIDE_BYTES\n",
                authority / "gateway.json": b'{"services":{"nginx":{"image":"prior"}}}\n',
            }
            for path, payload in previous.items():
                _plant_private(path, payload)
            env = self._apply_stack_storage_fixture(
                tmp_path,
                extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"},
                fail_dlwb_mv=True,
                remove_meta_before_dlwb_fail="scope-labels.meta",
            )
            proc = self._run_apply_stack(tmp_path, env, access="external")
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(scope_labels.exists(), "missing .meta must never rm -f live scope-labels.yml")
            self.assertNotEqual(scope_labels.read_bytes(), b"", "live scope-labels.yml must remain intact")
            self.assertIn("Rollback was incomplete", proc.stderr)
            self.assertIn("dl26-rollback-backup.", proc.stderr)
            for path, payload in previous.items():
                if path == scope_labels:
                    continue
                self.assertTrue(path.exists(), path)
                self.assertEqual(path.read_bytes(), payload, path)
            backups = list(authority.glob("dl26-rollback-backup.*"))
            self.assertEqual(len(backups), 1, backups)
            self.assertEqual((backups[0] / "scope-labels").read_bytes(), b"PREVIOUS_SCOPE_BYTES\n")

        # Direct dl26_restore_published_file checks for missing and malformed markers.
        for bad_meta in (None, "", "unknown\n", "present\n\n", "present \n", "absent \n"):
            with self.subTest(bad_meta=bad_meta):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    dest = tmp_path / "scope-labels.yml"
                    snap = tmp_path / "scope-labels"
                    dest.write_bytes(b"LIVE_BYTES\n")
                    snap.write_bytes(b"SNAPSHOT_BYTES\n")
                    if bad_meta is not None:
                        (tmp_path / "scope-labels.meta").write_text(bad_meta, encoding="utf-8")
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; dl26_restore_published_file "$2" "$3"',
                            "bash",
                            str(SCRIPT),
                            str(dest),
                            str(snap),
                        ],
                        env=dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path)),
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertTrue(dest.exists())
                    self.assertEqual(dest.read_bytes(), b"LIVE_BYTES\n")

    def test_dl26_restore_io_failure_restores_other_files_and_surfaces_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            gateway_dir = tmp_path / "authority"
            gateway_dir.mkdir(mode=0o700)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            previous = {
                gateway_dir / "deploy-local.compose.yml": b"PREV_OVERRIDE\n",
                gateway_dir / "scope-labels.yml": b"PREV_LABELS\n",
                gateway_dir / "dlwb-override.yml": b"PREV_DLWB\n",
                gateway_dir / "override.yml": b"PREV_ALIAS\n",
                gateway_dir / "scope-override.yml": b"PREV_SCOPE_OVR\n",
                gateway_dir / "gateway.json": b'{"prev":true}\n',
            }
            for path, payload in previous.items():
                path.write_bytes(payload)
            # Fake cp fails ONLY when copying the scope-labels snapshot into a temp restore file.
            fake_cp = bin_dir / "cp"
            fake_cp.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do\n'
                '  if [[ "$arg" == */.scope-labels.yml.restore.* ]]; then\n'
                '    printf "%s\\n" "simulated cp I/O failure for $arg" >&2\n'
                "    exit 1\n"
                "  fi\n"
                "done\n"
                'exec /bin/cp "$@"\n',
                encoding="utf-8",
            )
            fake_cp.chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
            )
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; reset_runtime_state; make_tmp; tui_init; '
                    'GATEWAY_DIR="$2"; OVERRIDE_FILE="$2/deploy-local.compose.yml"; '
                    'dl26_snapshot_published_overrides; '
                    'printf "NEW_OVERRIDE\\n" >"$OVERRIDE_FILE"; '
                    'printf "NEW_LABELS\\n" >"$GATEWAY_DIR/scope-labels.yml"; '
                    'printf "NEW_DLWB\\n" >"$GATEWAY_DIR/dlwb-override.yml"; '
                    'printf "NEW_ALIAS\\n" >"$GATEWAY_DIR/override.yml"; '
                    'printf "NEW_SCOPE_OVR\\n" >"$GATEWAY_DIR/scope-override.yml"; '
                    'printf "{\\"new\\":true}\\n" >"$GATEWAY_DIR/gateway.json"; '
                    'dl26_die_after_override_restore "simulated publish failure"',
                    "bash",
                    str(SCRIPT),
                    str(gateway_dir),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Rollback was incomplete", proc.stderr)
            self.assertIn("dl26 rollback incomplete for:", proc.stderr)
            self.assertIn("dl26-rollback-backup.", proc.stderr)
            # Failed file was NOT partially overwritten (atomic staging failed before mv) and left no temp residue.
            self.assertEqual((gateway_dir / "scope-labels.yml").read_bytes(), b"NEW_LABELS\n")
            self.assertEqual(list(gateway_dir.glob(".scope-labels.yml.restore.*")), [])
            # Every other snapshotted file WAS still restored despite scope-labels failure.
            for path, payload in previous.items():
                if path.name == "scope-labels.yml":
                    continue
                self.assertEqual(path.read_bytes(), payload, path)
            backups = list(gateway_dir.glob("dl26-rollback-backup.*"))
            self.assertEqual(len(backups), 1, backups)
            self.assertEqual((backups[0] / "scope-labels").read_bytes(), b"PREV_LABELS\n")

    def test_dl26_imported_restart_policy_precedence_below_fresh_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            # Direction 1: imported config images.restart_policy=no + cli runtime.restart_policy=always,
            # then fresh config images.restart_policy=on-failure must win over the imported state.
            s1 = options_schema.load_state(
                environ={},
                config_values={"images.restart_policy": "no"},
                cli_values={"runtime.restart_policy": "always"},
            )
            p1 = tmp_path / "imported-canon-win.json"
            p1.write_text(
                json.dumps(
                    {
                        "values": s1["values"],
                        "value_states": s1["value_states"],
                        "provenance": s1["provenance"],
                    }
                ),
                encoding="utf-8",
            )
            t1 = compose_gen.state_from_env(
                {},
                state_json=str(p1),
                config_values={"images.restart_policy": "on-failure"},
            )
            self.assertEqual(options_schema.resolve_restart_policy(t1), "on-failure")
            self.assertEqual(t1["provenance"]["runtime.restart_policy"], "saved")
            self.assertEqual(t1["provenance"]["images.restart_policy"], "config")
            self.assertIn("restart: on-failure", _block(compose_gen.render_state(t1), "mega2"))

            # Without fresh overrides, the imported winner ("always") is preserved at saved rank.
            t1_only = compose_gen.state_from_env({}, state_json=str(p1))
            self.assertEqual(options_schema.resolve_restart_policy(t1_only), "always")
            self.assertEqual(t1_only["provenance"]["runtime.restart_policy"], "saved")

            # Direction 2: imported config runtime.restart_policy=no + cli images.restart_policy=always,
            # then fresh config runtime.restart_policy=on-failure must win over the imported state.
            s2 = options_schema.load_state(
                environ={},
                config_values={"runtime.restart_policy": "no"},
                cli_values={"images.restart_policy": "always"},
            )
            p2 = tmp_path / "imported-legacy-win.json"
            p2.write_text(
                json.dumps(
                    {
                        "values": s2["values"],
                        "value_states": s2["value_states"],
                        "provenance": s2["provenance"],
                    }
                ),
                encoding="utf-8",
            )
            t2 = compose_gen.state_from_env(
                {},
                state_json=str(p2),
                config_values={"runtime.restart_policy": "on-failure"},
            )
            self.assertEqual(options_schema.resolve_restart_policy(t2), "on-failure")
            self.assertEqual(t2["provenance"]["runtime.restart_policy"], "config")
            self.assertIn("restart: on-failure", _block(compose_gen.render_state(t2), "mega2"))

            t2_only = compose_gen.state_from_env({}, state_json=str(p2))
            self.assertEqual(options_schema.resolve_restart_policy(t2_only), "always")
            self.assertEqual(t2_only["provenance"]["runtime.restart_policy"], "saved")

            # Canonical tie-breaking within a single input layer remains intact.
            single_layer = options_schema.load_state(
                environ={},
                config_values={"images.restart_policy": "always", "runtime.restart_policy": "no"},
            )
            self.assertEqual(options_schema.resolve_restart_policy(single_layer), "no")

    def test_dl26_preserves_extra_postgres_ports_across_apply_stack_and_base_json(self):
        ports = _free_ports()
        ports["DL_PORT_POSTGRES"] = "25433"
        base_config = {
            "services": {
                "postgres": {
                    "image": "postgres:18.7-alpine3.24",
                    "ports": [
                        {"host_ip": "127.0.0.1", "published": "15433", "target": 5432, "protocol": "tcp"},
                        {"host_ip": "127.0.0.1", "published": "15434", "target": 5433, "protocol": "tcp"},
                    ],
                    "environment": {},
                },
                "redis": {
                    "image": "redis:8.10.1-alpine3.23",
                    "ports": [{"host_ip": "127.0.0.1", "published": "16380", "target": 6379, "protocol": "tcp"}],
                    "environment": {},
                },
                "rustfs": {
                    "image": "rustfs/rustfs:1.0.7",
                    "ports": [{"host_ip": "127.0.0.1", "published": "29000", "target": 9000, "protocol": "tcp"}],
                    "environment": {},
                },
                "rustfs-init": {"image": "rustfs/rc:v0.1.38", "environment": {}},
                "mega2": {
                    "image": "genedna/mega2:latest",
                    "network_mode": "host",
                    "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"],
                    "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"},
                },
            },
            "networks": {"default": {}},
            "volumes": {"pg_data": {}, "redis_data": {}, "rustfs_data": {}, "mega2_data": {}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            base_json_path = tmp_path / "base.json"
            base_json_path.write_text(json.dumps(base_config), encoding="utf-8")

            # Part A: direct render_state / prepare-state / dlwb_prepare_override --base-json preserves 15434:5433.
            st = _state(mode="storage-only", platform="linux", deploy_dir=str(tmp_path / "state-direct"))
            options_schema.apply_value(st, "ports.postgres", 25433, "cli")
            direct_yaml = compose_gen.render_state(st, config=base_config)
            pg_block = _block(direct_yaml, "postgres")
            self.assertIn("127.0.0.1:25433:5432", pg_block)
            self.assertIn("127.0.0.1:15434:5433", pg_block)

            env_direct = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                DL_MODE="storage-only",
                DL_PLATFORM="linux",
                DL_PROJECT="extraports",
                DL_DEPLOY_DIR_CLI=str(tmp_path / "state-direct"),
                DL_SSH_ENABLED="false",
                **ports,
            )
            proc_direct = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; TMP_DIR="$2"; dlwb_prepare_override --no-probe --base-json "$3"',
                    "bash",
                    str(SCRIPT),
                    str(tmp_path),
                    str(base_json_path),
                ],
                env=env_direct,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_direct.returncode, 0, proc_direct.stdout + proc_direct.stderr)
            direct_ov = (tmp_path / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertIn("127.0.0.1:25433:5432", _block(direct_ov, "postgres"))
            self.assertIn("127.0.0.1:15434:5433", _block(direct_ov, "postgres"))

            # Part B: end-to-end apply_stack merges override.yml + dlwb-override.yml + scope-labels.yml
            # and preserves 15434:5433 in final merged config while switching 15433 -> 25433.
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            merged_final = tmp_path / "merged-final.json"
            fake_docker = bin_dir / "docker"
            fake_docker.write_text(
                "#!/usr/bin/env bash\n"
                'has_fmt=0\n'
                'f_files=()\n'
                'prev=""\n'
                'for a in "$@"; do\n'
                '  if [[ "$prev" == "-f" ]]; then f_files+=("$a"); prev=""; continue; fi\n'
                '  [[ "$a" == "-f" ]] && { prev="-f"; continue; }\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                'import json, sys\n'
                'doc = json.load(open(sys.argv[1], encoding="utf-8"))\n'
                'def parse_ports_override(yaml_text):\n'
                '    out = {}\n'
                '    in_svc = False; cur = None; in_ports = False\n'
                '    for raw in yaml_text.splitlines():\n'
                '        s = raw.strip()\n'
                '        if not s or s.startswith("#"): continue\n'
                '        ind = len(raw) - len(raw.lstrip(" "))\n'
                '        if ind == 0: in_svc = (s == "services:"); cur = None; in_ports = False; continue\n'
                '        if not in_svc: continue\n'
                '        if ind == 2 and s.endswith(":"): cur = s[:-1]; in_ports = False; continue\n'
                '        if cur is None: continue\n'
                '        if ind == 4: in_ports = s.startswith("ports: !override"); continue\n'
                '        if ind == 6 and in_ports and s.startswith("- "):\n'
                '            spec = s[2:].strip().strip("\\"\\x27")\n'
                '            ip, pub, tgt = spec.split(":", 2)\n'
                '            out.setdefault(cur, []).append({"host_ip": ip, "published": pub, "target": int(tgt), "protocol": "tcp"})\n'
                '    return out\n'
                'for fpath in sys.argv[2:]:\n'
                '    if fpath.endswith(".yml"):\n'
                '        txt = open(fpath, encoding="utf-8").read()\n'
                '        for svc, plist in parse_ports_override(txt).items():\n'
                '            doc["services"].setdefault(svc, {})["ports"] = plist\n'
                '        if "scope-labels.yml" in fpath or "dl06-labels.yml" in fpath:\n'
                '            lbl = {"com.mega2.project": "pextra", "com.mega2.authority_root": sys.argv[1].rsplit("/", 1)[0] + "/state/secrets/pextra"}\n'
                '            for sec in ("services", "networks", "volumes"):\n'
                '                for v in doc.get(sec, {}).values(): v.setdefault("labels", {}).update(lbl)\n'
                'print(json.dumps(doc))\n'
                f'\' "{base_json_path}" "${{f_files[@]}}"\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            fake_docker.chmod(0o700)
            _write_dl_volumes_stub(bin_dir)
            fake_curl = bin_dir / "curl"
            fake_curl.write_text(
                "#!/usr/bin/env bash\n"
                'printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n',
                encoding="utf-8",
            )
            fake_curl.chmod(0o700)
            (tmp_path / "linux-storage-only-compose.yml").write_text(
                (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            rustfs_dir = tmp_path / "rustfs-data"
            rustfs_dir.mkdir(mode=0o700)
            env_apply = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
                DL_DEPLOY_DIR_CLI=str(tmp_path / "state"),
                **ports,
            )
            for k in ("DL_MODE", "DL_PLATFORM", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY", "DL_CONFIG_FILE", "MEGA2_CONFIG", "DL_IMAGE_MEGA2"):
                env_apply.pop(k, None)
            proc_apply = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT=pextra; '
                    'DEPLOY_DIR="$2/state"; STATE_DIR="$2/state"; '
                    'AUTHORITY_ROOT="$2/state/secrets/pextra"; '
                    'GATEWAY_DIR="$AUTHORITY_ROOT"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'COMPOSE_DIR="$2"; COMPOSE_FILE="$2/linux-storage-only-compose.yml"; '
                    'DISPLAY_COMPOSE_FILE="$COMPOSE_FILE"; '
                    'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES=25433; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    'VOLUME_ACTION=create; VOL_DIR_RUSTFS="$2/rustfs-data"; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=always; '
                    'DL26_WIZARD_IMAGE_MEGA2_EDITED=0; DL26_WIZARD_IMAGE_WEB_EDITED=0; '
                    'DL26_WIZARD_IMAGE_DBINIT_EDITED=0; DL26_WIZARD_IMAGE_COLLAB_EDITED=0; '
                    'DL26_WIZARD_PULL_EDITED=0; '
                    'cp "$2/base.json" "$TMP_DIR/config.json"; '
                    'export TMP_DIR; '
                    'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { dl-volumes-stub; }; apply_stack && cp "$TMP_DIR/final.json" "$3"',
                    "bash",
                    str(SCRIPT),
                    str(tmp_path),
                    str(merged_final),
                ],
                env=env_apply,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_apply.returncode, 0, proc_apply.stdout + proc_apply.stderr)
            dlwb_published = (tmp_path / "state" / "secrets" / "pextra" / "dlwb-override.yml").read_text(encoding="utf-8")
            self.assertNotIn("ports: !override", dlwb_published)
            final_doc = json.loads(merged_final.read_text(encoding="utf-8"))
            pg_ports = [
                f"{p['host_ip']}:{p['published']}:{p['target']}"
                for p in final_doc["services"]["postgres"]["ports"]
            ]
            self.assertIn("127.0.0.1:25433:5432", pg_ports)
            self.assertIn("127.0.0.1:15434:5433", pg_ports)
            self.assertNotIn("127.0.0.1:15433:5432", pg_ports)

    def test_dl26_term_and_int_during_publish_restore_all_overrides_under_lock(self):
        for sig_name, expected_rc in (("TERM", 143), ("INT", 130)):
            with self.subTest(signal=sig_name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    authority = state_dir / "secrets" / "pcheck"
                    authority.mkdir(mode=0o700, parents=True)
                    previous = {
                        authority / "deploy-local.compose.yml": b"PREVIOUS_OVERRIDE_BYTES\n",
                        authority / "scope-labels.yml": b"PREVIOUS_SCOPE_BYTES\n",
                        authority / "dlwb-override.yml": b"PREVIOUS_DLWB_BYTES\n",
                        authority / "override.yml": b"PREVIOUS_OVERRIDE_ALIAS_BYTES\n",
                        authority / "scope-override.yml": b"PREVIOUS_SCOPE_OVERRIDE_BYTES\n",
                        authority / "gateway.json": b'{"services":{"nginx":{"image":"old-gw"}}}\n',
                    }
                    for path, payload in previous.items():
                        _plant_private(path, payload)
                    env = self._apply_stack_storage_fixture(
                        tmp_path,
                        extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"},
                    )
                    bin_dir = tmp_path / "bin"
                    lock_probe = tmp_path / "lock-held-during-rollback"
                    fake_mv = bin_dir / "mv"
                    fake_mv.write_text(
                        "#!/usr/bin/env bash\n"
                        'dest="${@: -1}"\n'
                        'if [[ "$dest" == */scope-labels.yml ]]; then\n'
                        '  /bin/mv "$@"\n'
                        f'  kill -{sig_name} "$PPID"\n'
                        "  exit 0\n"
                        "fi\n"
                        'exec /bin/mv "$@"\n',
                        encoding="utf-8",
                    )
                    fake_mv.chmod(0o700)
                    fake_cp = bin_dir / "cp"
                    fake_cp.write_text(
                        "#!/usr/bin/env bash\n"
                        'dest="${@: -1}"\n'
                        'if [[ "$dest" == */.scope-labels.yml.restore.* ]]; then\n'
                        f'  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'import fcntl, sys\n'
                        'fd = open(sys.argv[1], "a")\n'
                        'try:\n'
                        '    fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                        '    open(sys.argv[2], "w").write("UNLOCKED")\n'
                        'except BlockingIOError:\n'
                        '    open(sys.argv[2], "w").write("LOCKED")\n'
                        f'\' "{authority / "install.lock"}" "{lock_probe}"\n'
                        "fi\n"
                        'exec /bin/cp "$@"\n',
                        encoding="utf-8",
                    )
                    fake_cp.chmod(0o700)
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; trap "exit 130" INT; trap "exit 143" TERM; '
                            'make_tmp; make_py_runtime; exec 4>&2; tui_init; '
                            'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT=pcheck; '
                            'DEPLOY_DIR="$2/state"; STATE_DIR="$2/state"; '
                            'AUTHORITY_ROOT="$2/state/secrets/pcheck"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                            'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'COMPOSE_DIR="$2"; COMPOSE_FILE="$2/linux-storage-only-compose.yml"; '
                            'DISPLAY_COMPOSE_FILE="$COMPOSE_FILE"; '
                            'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN="workspace.mega2.internal"; '
                            'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            'VOLUME_ACTION=create; VOL_DIR_RUSTFS="$2/rustfs-data"; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=missing; '
                            'DL26_WIZARD_IMAGE_MEGA2_EDITED=0; DL26_WIZARD_IMAGE_WEB_EDITED=0; '
                            'DL26_WIZARD_IMAGE_DBINIT_EDITED=0; DL26_WIZARD_IMAGE_COLLAB_EDITED=0; '
                            'DL26_WIZARD_PULL_EDITED=0; '
                            'cp "$2/base.json" "$TMP_DIR/config.json"; '
                            'export TMP_DIR; '
                            'ENGINE_SNAPSHOT="{\\"DaemonID\\":\\"test-daemon\\",\\"ServerAPIVersion\\":\\"1.47\\",\\"endpoint\\":\\"unix:///var/run/docker.sock\\",\\"mode\\":\\"rootful\\"}"; ENGINE_ENDPOINT=""; export ENGINE_SNAPSHOT ENGINE_ENDPOINT; dl_engine_check() { return 0; }; dl_assert_engine_pin() { return 0; }; dl_compose_caps() { printf "%s\\n" "{\\"version\\":\\"2.24.4\\",\\"override\\":true,\\"pull_policy\\":\\"never\\",\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}}"; }; dl_resources() { cat >/dev/null; printf "%s\\n" "{\\"warnings\\":[],\\"compose\\":{\\"up\\":{\\"pull\\":true},\\"run\\":{\\"pull\\":true}},\\"digests\\":{}}"; }; dl_volumes() { dl-volumes-stub; }; apply_stack',
                            "bash",
                            str(SCRIPT),
                            str(tmp_path),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        start_new_session=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, expected_rc, proc.stdout + proc.stderr)
                    self.assertEqual(lock_probe.read_text(encoding="utf-8"), "LOCKED")
                    self.assertEqual(list(authority.glob(".m2w.*")), [])
                    for path, payload in previous.items():
                        self.assertTrue(path.exists(), path)
                        self.assertEqual(path.read_bytes(), payload, path)

    def test_dl26_restore_io_failure_retains_backup_outside_cleanup_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            gateway_dir = tmp_path / "authority"
            gateway_dir.mkdir(mode=0o700)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            previous = {
                gateway_dir / "deploy-local.compose.yml": b"PREV_OVERRIDE\n",
                gateway_dir / "scope-labels.yml": b"PREV_LABELS\n",
                gateway_dir / "dlwb-override.yml": b"PREV_DLWB\n",
                gateway_dir / "override.yml": b"PREV_ALIAS\n",
                gateway_dir / "scope-override.yml": b"PREV_SCOPE_OVR\n",
                gateway_dir / "gateway.json": b'{"prev":true}\n',
            }
            for path, payload in previous.items():
                path.write_bytes(payload)
            fake_cp = bin_dir / "cp"
            fake_cp.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do\n'
                '  if [[ "$arg" == */.scope-labels.yml.restore.* || "$arg" == */dl26-rollback-backup.* || "$arg" == */dl26-rollback-backup.*/* ]]; then\n'
                '    printf "%s\\n" "simulated cp I/O failure for $arg" >&2\n'
                "    exit 1\n"
                "  fi\n"
                "done\n"
                'exec /bin/cp "$@"\n',
                encoding="utf-8",
            )
            fake_cp.chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
            )
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; tui_init; '
                    'GATEWAY_DIR="$2"; OVERRIDE_FILE="$2/deploy-local.compose.yml"; '
                    'dl26_snapshot_published_overrides; '
                    'printf "NEW_OVERRIDE\\n" >"$OVERRIDE_FILE"; '
                    'printf "NEW_LABELS\\n" >"$GATEWAY_DIR/scope-labels.yml"; '
                    'printf "NEW_DLWB\\n" >"$GATEWAY_DIR/dlwb-override.yml"; '
                    'printf "NEW_ALIAS\\n" >"$GATEWAY_DIR/override.yml"; '
                    'printf "NEW_SCOPE_OVR\\n" >"$GATEWAY_DIR/scope-override.yml"; '
                    'printf "{\\"new\\":true}\\n" >"$GATEWAY_DIR/gateway.json"; '
                    'dl26_die_after_override_restore "simulated publish failure"',
                    "bash",
                    str(SCRIPT),
                    str(gateway_dir),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Rollback was incomplete", proc.stderr)
            match = re.search(r"snapshot backup retained at:\s*(\S+)", proc.stderr)
            self.assertIsNotNone(match, proc.stderr)
            reported_backup = Path(match.group(1))
            self.assertTrue(reported_backup.is_dir(), reported_backup)
            self.assertNotIn("deploy-local.", str(reported_backup))
            self.assertEqual(stat.S_IMODE(reported_backup.stat().st_mode), 0o700)
            self.assertEqual((reported_backup / "scope-labels").read_bytes(), b"PREV_LABELS\n")
            self.assertEqual(list(tmp_path.glob("deploy-local.*")), [])
            for path, payload in previous.items():
                if path.name == "scope-labels.yml":
                    continue
                self.assertEqual(path.read_bytes(), payload, path)

    def test_dl26_restore_io_and_mktemp_failure_retains_backup_and_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            gateway_dir = tmp_path / "authority"
            gateway_dir.mkdir(mode=0o700)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            previous = {
                gateway_dir / "deploy-local.compose.yml": b"PREV_OVERRIDE\n",
                gateway_dir / "scope-labels.yml": b"PREV_LABELS\n",
                gateway_dir / "dlwb-override.yml": b"PREV_DLWB\n",
                gateway_dir / "override.yml": b"PREV_ALIAS\n",
                gateway_dir / "scope-override.yml": b"PREV_SCOPE_OVR\n",
                gateway_dir / "gateway.json": b'{"prev":true}\n',
            }
            for path, payload in previous.items():
                path.write_bytes(payload)
            fake_cp = bin_dir / "cp"
            fake_cp.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do\n'
                '  if [[ "$arg" == */.scope-labels.yml.restore.* || "$arg" == */dl26-rollback-backup.* || "$arg" == */dl26-rollback-backup.*/* ]]; then\n'
                '    printf "%s\\n" "simulated cp I/O failure for $arg" >&2\n'
                "    exit 1\n"
                "  fi\n"
                "done\n"
                'exec /bin/cp "$@"\n',
                encoding="utf-8",
            )
            fake_cp.chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
            )
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; tui_init; '
                    'GATEWAY_DIR="$2"; OVERRIDE_FILE="$2/deploy-local.compose.yml"; '
                    'dl26_snapshot_published_overrides; '
                    'printf "NEW_OVERRIDE\\n" >"$OVERRIDE_FILE"; '
                    'printf "NEW_LABELS\\n" >"$GATEWAY_DIR/scope-labels.yml"; '
                    'printf "NEW_DLWB\\n" >"$GATEWAY_DIR/dlwb-override.yml"; '
                    'printf "NEW_ALIAS\\n" >"$GATEWAY_DIR/override.yml"; '
                    'printf "NEW_SCOPE_OVR\\n" >"$GATEWAY_DIR/scope-override.yml"; '
                    'printf "{\\"new\\":true}\\n" >"$GATEWAY_DIR/gateway.json"; '
                    'mktemp() {\n'
                    '  case "$*" in\n'
                    '    *dl26-rollback-backup.*) return 1 ;;\n'
                    '    *) command mktemp "$@" ;;\n'
                    '  esac\n'
                    '}; '
                    'dl26_die_after_override_restore "simulated publish failure"',
                    "bash",
                    str(SCRIPT),
                    str(gateway_dir),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Rollback was incomplete", proc.stderr)
            match = re.search(r"snapshot backup retained at:\s*(\S+)", proc.stderr)
            self.assertIsNotNone(match, proc.stderr)
            reported_backup = Path(match.group(1))
            self.assertTrue(reported_backup.is_dir(), reported_backup)
            self.assertNotIn("deploy-local.", str(reported_backup))
            self.assertEqual(stat.S_IMODE(reported_backup.stat().st_mode), 0o700)
            self.assertEqual((reported_backup / "scope-labels").read_bytes(), b"PREV_LABELS\n")
            self.assertEqual(list(tmp_path.glob("deploy-local.*")), [])
            for path, payload in previous.items():
                if path.name == "scope-labels.yml":
                    continue
                self.assertEqual(path.read_bytes(), payload, path)

    def test_dl26_restore_all_relocation_failures_protects_original_snap_from_exit_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            tmp_base = tmp_path / "tmpbase"
            tmp_base.mkdir(mode=0o700)
            home_dir = tmp_path / "home"
            home_dir.mkdir(mode=0o700)
            gateway_dir = tmp_path / "authority"
            gateway_dir.mkdir(mode=0o700)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            previous = {
                gateway_dir / "deploy-local.compose.yml": b"PREV_OVERRIDE\n",
                gateway_dir / "scope-labels.yml": b"PREV_LABELS\n",
                gateway_dir / "dlwb-override.yml": b"PREV_DLWB\n",
                gateway_dir / "override.yml": b"PREV_ALIAS\n",
                gateway_dir / "scope-override.yml": b"PREV_SCOPE_OVR\n",
                gateway_dir / "gateway.json": b'{"prev":true}\n',
            }
            for path, payload in previous.items():
                path.write_bytes(payload)
            fake_cp = bin_dir / "cp"
            fake_cp.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do\n'
                '  if [[ "$arg" == */.scope-labels.yml.restore.* || "$arg" == */dl26-rollback-backup.* || "$arg" == */dl26-rollback-backup.*/* ]]; then\n'
                '    printf "%s\\n" "simulated cp I/O failure for $arg" >&2\n'
                "    exit 1\n"
                "  fi\n"
                "done\n"
                'exec /bin/cp "$@"\n',
                encoding="utf-8",
            )
            fake_cp.chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_base),
                HOME=str(home_dir),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
            )
            try:
                proc = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; tui_init; '
                        'GATEWAY_DIR="$2"; OVERRIDE_FILE="$2/deploy-local.compose.yml"; '
                        'dl26_snapshot_published_overrides; '
                        'printf "NEW_OVERRIDE\\n" >"$OVERRIDE_FILE"; '
                        'printf "NEW_LABELS\\n" >"$GATEWAY_DIR/scope-labels.yml"; '
                        'printf "NEW_DLWB\\n" >"$GATEWAY_DIR/dlwb-override.yml"; '
                        'printf "NEW_ALIAS\\n" >"$GATEWAY_DIR/override.yml"; '
                        'printf "NEW_SCOPE_OVR\\n" >"$GATEWAY_DIR/scope-override.yml"; '
                        'printf "{\\"new\\":true}\\n" >"$GATEWAY_DIR/gateway.json"; '
                        'mktemp() {\n'
                        '  case "$*" in\n'
                        '    *dl26-rollback-backup.*) return 1 ;;\n'
                        '    *) command mktemp "$@" ;;\n'
                        '  esac\n'
                        '}; '
                        'chmod 500 "$3" "$2"; '
                        'dl26_die_after_override_restore "simulated publish failure"',
                        "bash",
                        str(SCRIPT),
                        str(gateway_dir),
                        str(tmp_base),
                    ],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
            finally:
                tmp_base.chmod(0o700)
                gateway_dir.chmod(0o700)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Rollback was incomplete", proc.stderr)
            match = re.search(r"snapshot backup retained at:\s*(\S+)", proc.stderr)
            self.assertIsNotNone(match, proc.stderr)
            reported_backup = Path(match.group(1))
            self.assertTrue(reported_backup.is_dir(), reported_backup)
            self.assertEqual(reported_backup.name, "dl26-override-snap")
            self.assertEqual(stat.S_IMODE(reported_backup.stat().st_mode), 0o700)
            self.assertEqual((reported_backup / "scope-labels").read_bytes(), b"PREV_LABELS\n")

    def test_dl26_wizard_confirmation_displays_resolved_images_and_disclosures(self):
        digest_hex = "a" * 64
        for use_global_tag in (True, False):
            with self.subTest(use_global_tag=use_global_tag):
                ports = _free_ports()
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    state_values = {
                        "deployment.project_name": "wizconfirm",
                        "images.mega2": "registry.example:5000/team/mega2:v0",
                        "images.megaui_next": "registry.example:5000/team/megaui:v0",
                        "images.website_db_init": "registry.example:5000/team/megaui-db-init:v0",
                        "images.megaui_collab": "registry.example:5000/team/megaui-collab:v0",
                        "images.nginx": "registry.example:5000/team/nginx:v0",
                        "images.pull_policy": "never",
                    }
                    if use_global_tag:
                        state_values["images.tag"] = "rc1"
                    (state_dir / "deploy-state.json").write_text(
                        json.dumps({"schema_version": 1, "values": state_values}),
                        encoding="utf-8",
                    )
                    compose_src = (STAGE / "linux-megaui-compose.yml").read_text(encoding="utf-8")
                    compose_file = tmp_path / "linux-megaui-compose.yml"
                    compose_file.write_text(compose_src, encoding="utf-8")
                    bin_dir = tmp_path / "bin"
                    bin_dir.mkdir(mode=0o700)
                    (bin_dir / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        'has_fmt=0\n'
                        'for a in "$@"; do\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        "  PYTHONDONTWRITEBYTECODE=1 python3 -I -B - <<'PY'\n"
                        "import json\n"
                        "print(json.dumps({\n"
                        '  "name": "mega2-megaui-linux",\n'
                        '  "services": {\n'
                        '    "mega2": {"image": "genedna/mega2:latest", "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"}},\n'
                        '    "megaui-next": {"image": "genedna/megaui:latest", "environment": {}},\n'
                        '    "website-db-init": {"image": "genedna/megaui-db-init:latest", "environment": {}},\n'
                        '    "megaui-collab": {"image": "genedna/megaui-collab:latest", "environment": {}},\n'
                        '    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},\n'
                        '    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},\n'
                        '    "rustfs": {"image": "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "environment": {}},\n'
                        '    "rustfs-init": {"image": "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a", "environment": {}}\n'
                        "  },\n"
                        '  "x-mega-gateway": {"image": "nginx:stable-alpine", "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222}}\n'
                        "}))\n"
                        "PY\n"
                        "  exit 0\n"
                        "fi\n"
                        "exit 0\n",
                        encoding="utf-8",
                    )
                    (bin_dir / "docker").chmod(0o700)
                    env = dict(
                        os.environ,
                        TMPDIR=str(tmp_path),
                        HOME=str(tmp_path),
                        PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                        MEGA2_DEPLOY_DIR=str(state_dir),
                        MEGA2_DEPLOY_LANG="en",
                        NO_COLOR="1",
                        **ports,
                    )
                    for k in (
                        "DL_MODE",
                        "DL_PLATFORM",
                        "DL_IMAGE_MEGA2",
                        "DL_IMAGE_WEB",
                        "DL_IMAGE_DBINIT",
                        "DL_IMAGE_COLLAB",
                        "DL_IMAGE_NGINX",
                        "DL_IMAGE_TAG",
                        "DL_PULL_POLICY",
                        "MEGA2_DEPLOY_PULL_POLICY",
                        "DL_CONFIG_FILE",
                        "MEGA2_CONFIG",
                    ):
                        env.pop(k, None)
                    digest_web = f"registry.example:5000/custom/megaui@sha256:{digest_hex}"
                    script = (
                        'set -euo pipefail; exec 4>&1; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                        'HOST_OS=linux; RECREATE=0; DEPLOY_PULL_POLICY=always; '
                        'resolve_state_dir; prepare_deployment "$2"; '
                        'MENU_SEQ=(2 3 1 1 1 1); MENU_IDX=0; '
                        'setup_menu() { MENU_CHOICE=${MENU_SEQ[$MENU_IDX]}; MENU_IDX=$((MENU_IDX + 1)); }; '
                        'prompt_line() { PROMPT_REPLY="separate"; }; '
                        f'DEF_SEQ=("latest" "{digest_web}" "registry.example:5000/custom/db-init:v9" "registry.example:5000/custom/collab:v9"); DEF_IDX=0; '
                        'prompt_default() { PROMPT_REPLY=${DEF_SEQ[$DEF_IDX]}; DEF_IDX=$((DEF_IDX + 1)); }; '
                        'edit_images; '
                        'confirm_deployment_settings; '
                        'printf "===CONFIRM_DONE===\\n"; '
                        'reset_builder_env; dlwb_prepare_override --from-apply-stack --no-probe; '
                        'cp "$TMP_DIR/dlwb-override.yml" "$3"'
                    )
                    out = tmp_path / "confirm-override.yml"
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(SCRIPT), str(compose_file), str(out)],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    ui_out = proc.stdout.split("===CONFIRM_DONE===", 1)[0]
                    panel_match = re.search(
                        r"Image settings.*?(?=Application settings)",
                        ui_out,
                        re.DOTALL,
                    )
                    self.assertIsNotNone(panel_match, ui_out)
                    panel_text = panel_match.group(0)
                    override_text = out.read_text(encoding="utf-8")
                    if use_global_tag:
                        exp_mega2 = "genedna/mega2:rc1"
                        exp_web = "registry.example:5000/custom/megaui:rc1"
                        exp_dbinit = "registry.example:5000/custom/db-init:rc1"
                        exp_collab = "registry.example:5000/custom/collab:rc1"
                        self.assertIn("Global images.tag=rc1 overrides mega2 tag", ui_out)
                        self.assertIn("Global images.tag=rc1 overrides megaui-next and strips @sha256 digest", ui_out)
                        self.assertIn("Global tag", panel_text)
                        self.assertIn("strips @sha256 digests: rustfs, rustfs-init, megaui-next", panel_text)
                        self.assertNotIn("nginx", panel_text)
                        self.assertNotIn("genedna/mega2:latest", panel_text)
                        self.assertNotIn(digest_web, panel_text)
                    else:
                        exp_mega2 = "genedna/mega2:latest"
                        exp_web = digest_web
                        exp_dbinit = "registry.example:5000/custom/db-init:v9"
                        exp_collab = "registry.example:5000/custom/collab:v9"
                        self.assertNotIn("strips @sha256", panel_text)
                    for label, exp_img, svc in (
                        ("mega2", exp_mega2, "mega2"),
                        ("MegaUI", exp_web, "megaui-next"),
                        ("Database initialization", exp_dbinit, "website-db-init"),
                        ("Collaboration", exp_collab, "megaui-collab"),
                    ):
                        self.assertRegex(panel_text, rf"{re.escape(label)}\s+{re.escape(exp_img)}")
                        self.assertIn(f'image: "{exp_img}"', _block(override_text, svc))

    def test_dl26_wizard_confirmation_discloses_active_rustfs_digests_without_edit_and_omits_inactive_nginx(self):
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            (state_dir / "deploy-state.json").write_text(
                json.dumps({"schema_version": 1, "values": {"images.tag": "rc1"}}),
                encoding="utf-8",
            )
            compose_src = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
            compose_file = tmp_path / "linux-storage-only-compose.yml"
            compose_file.write_text(compose_src, encoding="utf-8")
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir(mode=0o700)
            (bin_dir / "docker").write_text(
                "#!/usr/bin/env bash\n"
                'has_fmt=0\n'
                'for a in "$@"; do\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                "  PYTHONDONTWRITEBYTECODE=1 python3 -I -B - <<'PY'\n"
                "import json\n"
                "print(json.dumps({\n"
                '  "name": "mega2-linux",\n'
                '  "services": {\n'
                '    "mega2": {"image": "genedna/mega2:latest", "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"}},\n'
                '    "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},\n'
                '    "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},\n'
                '    "rustfs": {"image": "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "environment": {}},\n'
                '    "rustfs-init": {"image": "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a"}\n'
                "  },\n"
                '  "x-mega-gateway": {"image": "nginx:stable-alpine", "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222}}\n'
                "}))\n"
                "PY\n"
                "  exit 0\n"
                "fi\n"
                "exit 0\n",
                encoding="utf-8",
            )
            (bin_dir / "docker").chmod(0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                MEGA2_DEPLOY_DIR=str(state_dir),
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
                **ports,
            )
            for k in (
                "DL_MODE",
                "DL_PLATFORM",
                "DL_ACCESS",
                "DL_PROJECT",
                "DL_IMAGE_MEGA2",
                "DL_IMAGE_NGINX",
                "DL_IMAGE_GATEWAY",
                "DL_IMAGE_TAG",
                "DL_PULL_POLICY",
                "MEGA2_DEPLOY_PULL_POLICY",
                "DL_CONFIG_FILE",
                "MEGA2_CONFIG",
            ):
                env.pop(k, None)
            env["DL_PROJECT"] = "wizsto"
            script = (
                'set -euo pipefail; exec 4>&1; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'HOST_OS=linux; RECREATE=0; DEPLOY_PULL_POLICY=always; ACCESS=local; '
                'resolve_state_dir; prepare_deployment "$2"; '
                'MENU_SEQ=(1 1 1 1); MENU_IDX=0; '
                'setup_menu() { MENU_CHOICE=${MENU_SEQ[$MENU_IDX]}; MENU_IDX=$((MENU_IDX + 1)); }; '
                'confirm_deployment_settings; '
                'printf "===CONFIRM_DONE===\\n"; '
                'printf "STRIPPED=%s SERVICES=%s\\n" "$DL26_RESOLVED_DIGEST_STRIPPED" "$DL26_RESOLVED_DIGEST_SERVICES"; '
                'reset_builder_env; dlwb_prepare_override --from-apply-stack --no-probe; '
                'cp "$TMP_DIR/dlwb-override.yml" "$3"; '
                'GATEWAY_IMAGE="reg/nginx@sha256:' + ("b" * 64) + '"; ACCESS=local; MODE=storage; DL_IMAGE_TAG=rc1; '
                'dl26_resolve_wizard_images; '
                'printf "LOCAL_GW_DIGEST=%s|%s\\n" "$DL26_RESOLVED_DIGEST_STRIPPED" "$DL26_RESOLVED_DIGEST_SERVICES"; '
                'ACCESS=external; dl26_resolve_wizard_images; '
                'printf "EXT_GW_DIGEST=%s|%s\\n" "$DL26_RESOLVED_DIGEST_STRIPPED" "$DL26_RESOLVED_DIGEST_SERVICES"'
            )
            out = tmp_path / "noedit-override.yml"
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(SCRIPT), str(compose_file), str(out)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            ui_out, post = proc.stdout.split("===CONFIRM_DONE===", 1)
            panel_match = re.search(
                r"Image settings.*?(?=Application settings)",
                ui_out,
                re.DOTALL,
            )
            self.assertIsNotNone(panel_match, ui_out)
            panel_text = panel_match.group(0)
            self.assertIn("strips @sha256 digests: rustfs, rustfs-init", panel_text)
            self.assertNotIn("overrides individual image tags", panel_text)
            self.assertNotIn("nginx", panel_text)
            self.assertIn("STRIPPED=1 SERVICES=rustfs, rustfs-init", post)
            self.assertIn("LOCAL_GW_DIGEST=1|rustfs, rustfs-init", post)
            self.assertIn("EXT_GW_DIGEST=1|rustfs, rustfs-init, nginx", post)
            override_text = out.read_text(encoding="utf-8")
            self.assertIn('image: "rustfs/rustfs:rc1"', _block(override_text, "rustfs"))
            self.assertIn('image: "rustfs/rc:rc1"', _block(override_text, "rustfs-init"))
            self.assertNotIn("@sha256", override_text)

    def test_dl26_seed_preserves_custom_compose_image_on_fresh_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            ports = _free_ports()
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                MEGA2_DEPLOY_DIR=str(state_dir),
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
                **ports,
            )
            for k in (
                "DL_MODE",
                "DL_PLATFORM",
                "DL_ACCESS",
                "DL_PROJECT",
                "DL_IMAGE_MEGA2",
                "DL_IMAGE_NGINX",
                "DL_IMAGE_GATEWAY",
                "DL_IMAGE_TAG",
                "DL_PULL_POLICY",
                "MEGA2_DEPLOY_PULL_POLICY",
                "DL_CONFIG_FILE",
                "MEGA2_CONFIG",
            ):
                env.pop(k, None)
            env["DL_PROJECT"] = "wizfresh"
            script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'PROJECT="wizfresh"; PLATFORM=linux; HOST_OS=linux; MODE=megaui; ACCESS=local; '
                'IMAGE_MEGA2="genedna/mega2:latest"; IMAGE_WEB="genedna/megaui:latest"; '
                'IMAGE_DBINIT="genedna/megaui-db-init:latest"; IMAGE_COLLAB="genedna/megaui-collab:latest"; '
                'GATEWAY_IMAGE="nginx:custom"; '
                'dl26_seed_effective_images ""; '
                'dl26_resolve_wizard_images; '
                'printf "FRESH=%s|%s\\n" "$GATEWAY_IMAGE" "$DL26_RESOLVED_GATEWAY_IMAGE"; '
                'DL_IMAGE_NGINX="registry.example/nginx:override"; '
                'dl26_resolve_wizard_images; '
                'printf "OVERRIDE=%s\\n" "$DL26_RESOLVED_GATEWAY_IMAGE"'
            )
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(SCRIPT)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("FRESH=nginx:custom|nginx:custom", proc.stdout)
            self.assertIn("OVERRIDE=registry.example/nginx:override", proc.stdout)

    def test_dl26_images_only_override_ignores_duplicate_shell_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                MEGA2_DEPLOY_DIR=str(state_dir),
                MEGA2_DEPLOY_LANG="en",
                NO_COLOR="1",
            )
            for k in (
                "DL_MODE",
                "DL_PLATFORM",
                "DL_ACCESS",
                "DL_PROJECT",
                "DL_IMAGE_MEGA2",
                "DL_IMAGE_NGINX",
                "DL_IMAGE_GATEWAY",
                "DL_IMAGE_TAG",
                "DL_PULL_POLICY",
                "MEGA2_DEPLOY_PULL_POLICY",
                "DL_RESTART_POLICY",
                "DL_CONFIG_FILE",
                "MEGA2_CONFIG",
                "DL_PORT_MEGA2",
                "DL_PORT_WEB",
                "DL_PORT_COLLAB",
                "DL_PORT_POSTGRES",
                "DL_PORT_REDIS",
                "DL_PORT_RUSTFS",
                "DL_PORT_SSH",
                "DL_PORT_GW_WEB",
                "DL_PORT_GW_GIT",
                "DL_PORT_GW_OBJECT",
                "DL_PORT_GW_SSH",
            ):
                env.pop(k, None)
            script = (
                'set -euo pipefail; source "$1"; reset_runtime_state; trap cleanup_tmp EXIT; make_tmp; make_py_runtime; tui_init; '
                'STATE_DIR="$2"; DEPLOY_DIR="$2"; PROJECT="imgonly"; '
                'AUTHORITY_ROOT="$2/secrets/imgonly"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                'PLATFORM=macos; HOST_OS=macos; MODE=megaui; ACCESS=local; '
                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; SSH_ENABLED=false; '
                'DEPLOY_PULL_POLICY=never; IMAGE_MEGA2="genedna/mega2:latest"; '
                'PORT_MEGA2=64092; PORT_WEB=64092; PORT_COLLAB=64092; '
                'reset_builder_env; '
                'dlwb_prepare_override --from-apply-stack --no-probe; '
                'cp "$TMP_DIR/dlwb-override.yml" "$3"'
            )
            out = tmp_path / "imgonly.yml"
            proc = subprocess.run(
                ["bash", "-c", script, "bash", str(SCRIPT), str(state_dir), str(out)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertNotIn("PORT_CONFLICT", proc.stdout + proc.stderr)
            text = out.read_text(encoding="utf-8")
            self.assertIn('image: "genedna/mega2:latest"', _block(text, "mega2"))
            self.assertIn("restart:", _block(text, "mega2"))
            self.assertNotIn("ports: !override", text)

    def test_dl26_storage_only_images_only_omits_megaui_services_and_merged_config(self):
        for platform in ("linux", "macos"):
            with self.subTest(platform=platform):
                with tempfile.TemporaryDirectory() as tmp:
                    text = compose_gen.render_state(
                        _state(mode="storage-only", platform=platform, deploy_dir=tmp),
                        images_only=True,
                    )
                parsed = compose_gen._parse_rendered_override_services(text)
                self.assertEqual(set(parsed), set(compose_gen.SERVICES["storage-only"]))
                for ui_svc in ("megaui-next", "megaui-collab", "website-db-init"):
                    self.assertNotIn(ui_svc, text)
                    self.assertNotIn(ui_svc, parsed)

        real_docker = shutil.which("docker")
        self.assertIsNotNone(real_docker, "docker CLI is required to verify merged storage-only compose config")
        real_home = os.environ.get("HOME", "")
        ports = _free_ports()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            env = dict(
                os.environ,
                TMPDIR=str(tmp_path),
                HOME=str(tmp_path),
                DL_DEPLOY_DIR_CLI=str(tmp_path / "state"),
                **ports,
            )
            for stale in ("DL_MODE", "DL_PLATFORM", "DL_IMAGE_WEB", "DL_IMAGE_DBINIT", "DL_IMAGE_COLLAB"):
                env.pop(stale, None)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; TMP_DIR="$2"; make_py_runtime; '
                    'MODE=storage; PLATFORM=linux; PROJECT=stoimgonly; '
                    'AUTHORITY_ROOT="$2/state/secrets/stoimgonly"; DEPLOY_DIR="$2/state"; '
                    'IMAGE_MEGA2="genedna/mega2:latest"; '
                    'IMAGE_WEB="genedna/megaui:stale"; '
                    'IMAGE_DBINIT="genedna/megaui-db-init:stale"; '
                    'IMAGE_COLLAB="genedna/megaui-collab:stale"; '
                    'dlwb_prepare_override --from-apply-stack --no-probe',
                    "bash",
                    str(SCRIPT),
                    str(tmp_path),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            override_file = tmp_path / "dlwb-override.yml"
            override_text = override_file.read_text(encoding="utf-8")
            parsed_ov = compose_gen._parse_rendered_override_services(override_text)
            self.assertEqual(set(parsed_ov), set(compose_gen.SERVICES["storage-only"]))
            for ui_svc in ("megaui-next", "megaui-collab", "website-db-init"):
                self.assertNotIn(ui_svc, override_text)
                self.assertNotIn(ui_svc, parsed_ov)

            base_tpl = tmp_path / "linux-storage-only-compose.yml"
            base_tpl.write_text((STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8"), encoding="utf-8")
            merged_env = dict(env, HOME=real_home) if real_home else env
            merged_proc = subprocess.run(
                [
                    real_docker,
                    "compose",
                    "-f",
                    str(base_tpl),
                    "-f",
                    str(override_file),
                    "config",
                    "--format",
                    "json",
                ],
                env=merged_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(merged_proc.returncode, 0, merged_proc.stderr)
            merged_services = json.loads(merged_proc.stdout)["services"]
            self.assertEqual(set(merged_services), set(compose_gen.SERVICES["storage-only"]))
            for ui_svc in ("megaui-next", "megaui-collab", "website-db-init"):
                self.assertNotIn(ui_svc, merged_services)

    def test_dl26_image_refs_reject_whitespace_and_nbsp(self):
        bad_refs = (
            ("genedna/mega2 latest", "INVALID_VALUE"),
            ("genedna/mega2\u00a0latest", "INVALID_VALUE"),
            ("genedna/mega2\tlatest", "CONTROL_CHARACTER"),
            ("  ", "INVALID_VALUE"),
            ("", "INVALID_VALUE"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for bad_ref, exp_code in bad_refs:
                with self.subTest(bad_ref=bad_ref):
                    with self.assertRaises(options_schema.ConfigError) as caught:
                        options_schema.coerce_value("images.mega2", bad_ref)
                    self.assertEqual(caught.exception.code, exp_code)
                    dest = Path(tmp) / "never.yml"
                    state = _state(deploy_dir=tmp)
                    rc, err = compose_gen.commit_images(
                        state,
                        dest,
                        updates=[("images.mega2", bad_ref)],
                    )
                    self.assertEqual(rc, 2)
                    self.assertEqual(err.code, exp_code)
                    self.assertFalse(dest.exists())

            for cli_bad in ("genedna/mega2 latest", "genedna/mega2\u00a0latest"):
                with self.subTest(cli_bad=cli_bad):
                    proc = subprocess.run(
                        [str(SCRIPT), "--set", f"images.mega2={cli_bad}", "--print-config"],
                        env=dict(os.environ, TMPDIR=tmp, HOME=tmp, MEGA2_DEPLOY_DIR=str(Path(tmp) / "state")),
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertIn("INVALID_VALUE", proc.stderr)

    def test_dl26_render_state_preserves_custom_base_compose_infra_images(self):
        digest_a = "a" * 64
        digest_b = "b" * 64
        digest_c = "c" * 64
        digest_d = "d" * 64
        base_images = {
            "postgres": f"reg.example:5000/team/postgres:18@sha256:{digest_a}",
            "redis": f"reg.example:5000/team/redis:8@sha256:{digest_b}",
            "rustfs": f"reg.example:5000/team/rustfs:1.0.7@sha256:{digest_c}",
            "rustfs-init": f"reg.example:5000/team/rustfs-rc:v0.1.38@sha256:{digest_d}",
            "mega2": "reg.example:5000/team/mega2:base",
            "megaui-next": "reg.example:5000/team/megaui:base",
            "megaui-collab": "reg.example:5000/team/megaui-collab:base",
            "website-db-init": "reg.example:5000/team/megaui-db-init:base",
        }
        cfg = {
            "services": {
                svc: {"image": img, "network_mode": "host"} if svc in ("mega2", "megaui-next", "megaui-collab", "website-db-init") else {"image": img}
                for svc, img in base_images.items()
            },
            "networks": {"default": {}},
            "volumes": {"pg_data": {}, "redis_data": {}, "rustfs_data": {}, "mega2_data": {}},
        }
        for images_only in (True, False):
            with self.subTest(images_only=images_only):
                with tempfile.TemporaryDirectory() as tmp:
                    # (a) Default provenance preserves custom base image repo + @sha256 digest.
                    st_default = _state(mode="megaui", platform="linux", deploy_dir=tmp)
                    out_default = compose_gen.render_state(st_default, config=cfg, images_only=images_only)
                    for svc in ("postgres", "redis", "rustfs", "rustfs-init"):
                        self.assertIn(f'image: "{base_images[svc]}"', _block(out_default, svc))

                    # (b) Global images.tag=rc1 rewrites tag while keeping custom base repository.
                    st_tag = _state(mode="megaui", platform="linux", deploy_dir=tmp)
                    options_schema.apply_value(st_tag, "images.tag", "rc1", "cli")
                    out_tag = compose_gen.render_state(st_tag, config=cfg, images_only=images_only)
                    self.assertIn('image: "reg.example:5000/team/postgres:rc1"', _block(out_tag, "postgres"))
                    self.assertIn('image: "reg.example:5000/team/redis:rc1"', _block(out_tag, "redis"))
                    self.assertIn('image: "reg.example:5000/team/rustfs:rc1"', _block(out_tag, "rustfs"))
                    self.assertIn('image: "reg.example:5000/team/rustfs-rc:rc1"', _block(out_tag, "rustfs-init"))

                    # (c) Explicit per-service overrides beat base Compose images.
                    st_explicit = _state(mode="megaui", platform="linux", deploy_dir=tmp)
                    explicit_imgs = {
                        "postgres": ("images.postgres", "override.example:6000/db/pg:custom"),
                        "redis": ("images.redis", "override.example:6000/cache/redis:custom"),
                        "rustfs": ("images.rustfs", "override.example:6000/obj/rustfs:custom"),
                        "rustfs-init": ("images.rustfs_init", "override.example:6000/obj/rc:custom"),
                    }
                    for key, img in explicit_imgs.values():
                        options_schema.apply_value(st_explicit, key, img, "cli")
                    out_explicit = compose_gen.render_state(st_explicit, config=cfg, images_only=images_only)
                    for svc, (_key, img) in explicit_imgs.items():
                        self.assertIn(f'image: "{img}"', _block(out_explicit, svc))

    def test_dl26_apply_stack_preserves_custom_base_compose_infra_images_merged_config(self):
        real_docker = shutil.which("docker")
        self.assertIsNotNone(real_docker, "docker CLI is required to verify merged compose config")
        real_home = os.environ.get("HOME", "")
        custom_infra = {
            "postgres": f"reg.example:5000/team/postgres:18@sha256:{'a' * 64}",
            "redis": f"reg.example:5000/team/redis:8@sha256:{'b' * 64}",
            "rustfs": f"reg.example:5000/team/rustfs:1.0.7@sha256:{'c' * 64}",
            "rustfs-init": f"reg.example:5000/team/rustfs-rc:v0.1.38@sha256:{'d' * 64}",
        }
        base_tpl_text = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        for stock_ref, custom_ref in (
            ("postgres:18.7-alpine3.24", custom_infra["postgres"]),
            ("redis:8.10.1-alpine3.23", custom_infra["redis"]),
            (
                "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c",
                custom_infra["rustfs"],
            ),
            (
                "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a",
                custom_infra["rustfs-init"],
            ),
        ):
            self.assertIn(stock_ref, base_tpl_text)
            base_tpl_text = base_tpl_text.replace(stock_ref, custom_ref, 1)

        cases = (
            (
                "no_override",
                {},
                custom_infra,
            ),
            (
                "global_tag_only",
                {"images": {"tag": "rc1"}},
                {
                    "postgres": "reg.example:5000/team/postgres:rc1",
                    "redis": "reg.example:5000/team/redis:rc1",
                    "rustfs": "reg.example:5000/team/rustfs:rc1",
                    "rustfs-init": "reg.example:5000/team/rustfs-rc:rc1",
                },
            ),
            (
                "explicit_per_service",
                {
                    "images": {
                        "postgres": "override.example:6000/db/pg:custom",
                        "redis": "override.example:6000/cache/redis:custom",
                        "rustfs": "override.example:6000/obj/rustfs:custom",
                        "rustfs_init": "override.example:6000/obj/rc:custom",
                    }
                },
                {
                    "postgres": "override.example:6000/db/pg:custom",
                    "redis": "override.example:6000/cache/redis:custom",
                    "rustfs": "override.example:6000/obj/rustfs:custom",
                    "rustfs-init": "override.example:6000/obj/rc:custom",
                },
            ),
        )
        for case_name, cfg_payload, expected_imgs in cases:
            with self.subTest(case=case_name):
                ports = _free_ports()
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    compose_file = tmp_path / "linux-storage-only-compose.yml"
                    compose_file.write_text(base_tpl_text, encoding="utf-8")
                    rustfs_dir = tmp_path / "rustfs-data"
                    rustfs_dir.mkdir(mode=0o700)
                    bin_dir = tmp_path / "bin"
                    bin_dir.mkdir(mode=0o700)
                    fake_docker = bin_dir / "docker"
                    fake_docker.write_text(
                        "#!/usr/bin/env bash\n"
                        'if [[ "${1:-}" == "compose" ]]; then\n'
                        '  for a in "$@"; do\n'
                        '    if [[ "$a" == "config" ]]; then\n'
                        f'      exec env HOME="{real_home}" "{real_docker}" "$@"\n'
                        "    fi\n"
                        "  done\n"
                        "  exit 0\n"
                        "fi\n"
                        'if [[ "${1:-}" == "volume" && "${2:-}" == "ls" ]]; then exit 0; fi\n'
                        'if [[ "${1:-}" == "ps" ]]; then exit 0; fi\n'
                        'if [[ "${1:-}" == "inspect" || ( "${1:-}" == "volume" && "${2:-}" == "inspect" ) ]]; then exit 1; fi\n'
                        "exit 0\n",
                        encoding="utf-8",
                    )
                    fake_docker.chmod(0o700)
                    fake_curl = bin_dir / "curl"
                    fake_curl.write_text(
                        "#!/usr/bin/env bash\n"
                        'printf \'{"paths":{"/api/v1/repos/{repo}/artifacts/":{}}}\'\n',
                        encoding="utf-8",
                    )
                    fake_curl.chmod(0o700)

                    env = dict(
                        os.environ,
                        TMPDIR=str(tmp_path),
                        HOME=str(tmp_path),
                        PATH=f"{bin_dir}:{os.environ.get('PATH', '')}",
                        MEGA2_DEPLOY_LANG="en",
                        NO_COLOR="1",
                        DL_DEPLOY_DIR_CLI=str(state_dir),
                        **ports,
                    )
                    for k in (
                        "DL_MODE",
                        "DL_PLATFORM",
                        "DL_PROJECT",
                        "DL_PULL_POLICY",
                        "MEGA2_DEPLOY_PULL_POLICY",
                        "DL_CONFIG_FILE",
                        "MEGA2_CONFIG",
                        "DL_IMAGE_MEGA2",
                        "DL_IMAGE_TAG",
                        "DL_IMAGE_POSTGRES",
                        "DL_IMAGE_REDIS",
                        "DL_IMAGE_RUSTFS",
                        "DL_IMAGE_RUSTFS_INIT",
                    ):
                        env.pop(k, None)
                    env["DL_PROJECT"] = "custominfra"
                    cfg_setup = ""
                    cfg_arg = ""
                    if cfg_payload:
                        cfg_path = tmp_path / "dl-config.json"
                        cfg_path.write_text(json.dumps(cfg_payload), encoding="utf-8")
                        cfg_arg = str(cfg_path)
                        cfg_setup = 'export DL_CONFIG_FILE="$4"; '

                    merged_final = tmp_path / "merged-final.json"
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            + cfg_setup
                            + 'HOST_OS=linux; RECREATE=0; STATE_DIR="$2/state"; DEPLOY_DIR="$2/state"; '
                            'prepare_deployment "$2/linux-storage-only-compose.yml"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            'VOLUME_ACTION=create; VOL_DIR_RUSTFS="$2/rustfs-data"; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'export TMP_DIR; '
                            'apply_stack && cp "$TMP_DIR/final.json" "$3"',
                            "bash",
                            str(SCRIPT),
                            str(tmp_path),
                            str(merged_final),
                            cfg_arg,
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    dlwb_ov = (state_dir / "secrets" / "custominfra" / "dlwb-override.yml").read_text(encoding="utf-8")
                    final_doc = json.loads(merged_final.read_text(encoding="utf-8"))
                    for svc, exp_img in expected_imgs.items():
                        self.assertIn(f'image: "{exp_img}"', _block(dlwb_ov, svc))
                        self.assertEqual(final_doc["services"][svc]["image"], exp_img, svc)

    def test_dl26_downloaded_reinstall_defers_gateway_removal_and_rolls_back_base_under_lock(self):
        cases = (
            ("snapshot_failure", True, "snapshot"),
            ("dlwb_move_failure_existing_base", True, "dlwb_mv"),
            ("dlwb_move_failure_absent_base", False, "dlwb_mv"),
            ("publish_succeeds_then_removes_gateway", True, "none"),
        )
        for case_name, has_prior_base, fail_stage in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    authority = state_dir / "secrets" / "pcheck"
                    authority.mkdir(mode=0o700, parents=True)
                    old_base_bytes = b"name: pcheck\n# OLD_BASE_BYTES\n"
                    final_compose = state_dir / "linux-storage-only-compose.yml"
                    if has_prior_base:
                        final_compose.write_bytes(old_base_bytes)

                    env = self._apply_stack_storage_fixture(
                        tmp_path,
                        extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"},
                        fail_dlwb_mv=(fail_stage == "dlwb_mv"),
                    )
                    from deploy_local.py import secrets_mgr
                    secrets_mgr.ensure_project_secrets(
                        authority,
                        mode="storage-only",
                        address=f"127.0.0.1:{env['DL_PORT_POSTGRES']}",
                    )
                    prior_compose = json.dumps(
                        {
                            "services": {
                                svc: {
                                    "env_file": [
                                        {
                                            "path": str(authority / f"{svc}.env"),
                                            "format": "raw",
                                            "required": True,
                                        }
                                    ]
                                }
                                for svc in ("postgres", "rustfs", "mega2")
                            }
                        }
                    ).encode("utf-8")
                    previous = {
                        authority / "deploy-local.compose.yml": prior_compose,
                        authority / "scope-labels.yml": b"PREVIOUS_SCOPE_BYTES\n",
                        authority / "dlwb-override.yml": b"PREVIOUS_DLWB_BYTES\n",
                        authority / "override.yml": b"PREVIOUS_OVERRIDE_ALIAS_BYTES\n",
                        authority / "scope-override.yml": b"PREVIOUS_SCOPE_OVERRIDE_BYTES\n",
                        authority / "gateway.json": b'{"services":{"nginx":{"image":"old-gw"}}}\n',
                    }
                    for path, payload in previous.items():
                        path.write_bytes(payload)
                        if path.name in ("deploy-local.compose.yml", "gateway.json"):
                            path.chmod(0o600)
                    new_compose_path = tmp_path / "linux-storage-only-compose.yml"
                    new_base_bytes = new_compose_path.read_bytes() + b"\n# NEW_BASE_BYTES\n"
                    new_compose_path.write_bytes(new_base_bytes)

                    bin_dir = tmp_path / "bin"
                    docker_log = tmp_path / "docker.log"
                    base_json_path = tmp_path / "base.json"
                    fake_docker = bin_dir / "docker"
                    fake_docker.write_text(
                        "#!/usr/bin/env bash\n"
                        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                        'has_fmt=0; has_labels=0\n'
                        'for a in "$@"; do\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                        'import json, sys\n'
                        f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                        'if sys.argv[1] == "1":\n'
                        f'    lbl = {{"com.mega2.project": "pcheck", "com.mega2.authority_root": "{authority}"}}\n'
                        '    for sec in ("services", "networks", "volumes"):\n'
                        '        for k, v in doc.get(sec, {}).items():\n'
                        '            v.setdefault("labels", {}).update(lbl)\n'
                        'print(json.dumps(doc))\n'
                        '\' "$has_labels"\n'
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "${1:-}" == "ps" ]]; then\n'
                        '  printf "%s\\n" "old-gw-container"\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding="utf-8",
                    )
                    fake_docker.chmod(0o700)

                    lock_probe = tmp_path / "lock-held-during-rollback"
                    fake_cp = bin_dir / "cp"
                    if fail_stage == "snapshot":
                        fake_cp.write_text(
                            "#!/usr/bin/env bash\n"
                            'dest="${@: -1}"\n'
                            'if [[ "$dest" == */dl26-override-snap/final-compose ]]; then\n'
                            '  printf "%s\\n" "simulated snapshot failure for $dest" >&2\n'
                            "  exit 1\n"
                            "fi\n"
                            'exec /bin/cp "$@"\n',
                            encoding="utf-8",
                        )
                    else:
                        fake_cp.write_text(
                            "#!/usr/bin/env bash\n"
                            'dest="${@: -1}"\n'
                            'if [[ "$dest" == */.linux-storage-only-compose.yml.restore.* || "$dest" == */.scope-labels.yml.restore.* ]]; then\n'
                            '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'import fcntl, sys\n'
                            'fd = open(sys.argv[1], "a")\n'
                            'try:\n'
                            '    fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n'
                            '    open(sys.argv[2], "w").write("UNLOCKED")\n'
                            'except BlockingIOError:\n'
                            '    open(sys.argv[2], "w").write("LOCKED")\n'
                            f'\' "{authority / "install.lock"}" "{lock_probe}"\n'
                            "fi\n"
                            'exec /bin/cp "$@"\n',
                            encoding="utf-8",
                        )
                    fake_cp.chmod(0o700)

                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            'PLATFORM=linux; HOST_OS=linux; RECREATE=1; MODE=storage; PROJECT=pcheck; '
                            'DEPLOY_DIR="$2/state"; STATE_DIR="$2/state"; '
                            'AUTHORITY_ROOT="$2/state/secrets/pcheck"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; '
                            'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'DOWNLOADED_COMPOSE=1; '
                            'COMPOSE_DIR="$2"; COMPOSE_FILE="$2/linux-storage-only-compose.yml"; '
                            'FINAL_COMPOSE_FILE="$2/state/linux-storage-only-compose.yml"; '
                            'DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                            'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN="workspace.mega2.internal"; '
                            'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            'VOLUME_ACTION=keep; VOL_DIR_RUSTFS="$2/rustfs-data"; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=missing; '
                            'DL26_WIZARD_IMAGE_MEGA2_EDITED=0; DL26_WIZARD_IMAGE_WEB_EDITED=0; '
                            'DL26_WIZARD_IMAGE_DBINIT_EDITED=0; DL26_WIZARD_IMAGE_COLLAB_EDITED=0; '
                            'DL26_WIZARD_PULL_EDITED=0; '
                            'cp "$2/base.json" "$TMP_DIR/config.json"; '
                            'export TMP_DIR; '
                            'apply_stack',
                            "bash",
                            str(SCRIPT),
                            str(tmp_path),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    docker_calls = docker_log.read_text(encoding="utf-8") if docker_log.exists() else ""
                    if fail_stage == "none":
                        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        self.assertIn("rm -f old-gw-container", docker_calls)
                        self.assertEqual(final_compose.read_bytes(), new_base_bytes)
                    else:
                        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                        self.assertNotIn("rm -f old-gw-container", docker_calls)
                        self.assertEqual(list(state_dir.glob(".m2w.*")), [])
                        self.assertEqual(list(authority.glob(".m2w.*")), [])
                        for path, payload in previous.items():
                            self.assertTrue(path.exists(), path)
                            self.assertEqual(path.read_bytes(), payload, path)
                        if has_prior_base:
                            self.assertTrue(final_compose.exists())
                            self.assertEqual(final_compose.read_bytes(), old_base_bytes)
                        else:
                            self.assertFalse(final_compose.exists())
                        if fail_stage == "dlwb_mv":
                            self.assertEqual(lock_probe.read_text(encoding="utf-8"), "LOCKED")

    def test_dl26_r3_multi_project_shared_downloaded_compose_serialization_and_rollback(self):
        digest_lock_base_name = "linux-storage-only-compose.yml"
        # 1) Lock path canonicalizes /var vs /private/var and enforces basename <= 35 chars.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            sym_parent = tmp_path / "sym-parent"
            real_parent = tmp_path / "real-parent"
            real_parent.mkdir(mode=0o700)
            sym_parent.symlink_to(real_parent)
            proc_lpath = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; '
                    'p1=$(dl26_compose_base_lock_path "$2"); '
                    'p2=$(dl26_compose_base_lock_path "$3"); '
                    'printf "%s\\n%s\\n" "$p1" "$p2"',
                    "bash",
                    str(SCRIPT),
                    str(sym_parent / digest_lock_base_name),
                    str(real_parent / digest_lock_base_name),
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_lpath.returncode, 0, proc_lpath.stderr)
            lp1, lp2 = proc_lpath.stdout.strip().splitlines()
            self.assertEqual(lp1, lp2)
            self.assertLessEqual(len(Path(lp1).name), 35)
            # No lock file created by path computation or create=0 when absent.
            self.assertFalse(Path(lp1).exists())

            # Symlinked lock path must be rejected by dl26_acquire_compose_base_lock.
            Path(lp1).symlink_to(tmp_path / "decoy")
            proc_sym = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; dl26_acquire_compose_base_lock "$2" exclusive 1',
                    "bash",
                    str(SCRIPT),
                    str(real_parent / digest_lock_base_name),
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(proc_sym.returncode, 0)

        # 2) Concurrent writer B and reader B (DOWNLOADED_COMPOSE=0) rejected while A holds lock across
        #    snapshot/publish/rollback/subsequent Compose reads; plus direct helper serialization & out-of-band survival.
        for has_prior_base in (False, True):
            with self.subTest(has_prior_base=has_prior_base):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    auth_a = state_dir / "secrets" / "proj-a"
                    auth_b = state_dir / "secrets" / "proj-b"
                    auth_a.mkdir(mode=0o700, parents=True)
                    auth_b.mkdir(mode=0o700, parents=True)
                    old_bytes = b"name: shared\n# PRIOR_BASE_BYTES\n"
                    final_compose = state_dir / digest_lock_base_name
                    if has_prior_base:
                        final_compose.write_bytes(old_bytes)

                    env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
                    src_compose = tmp_path / digest_lock_base_name
                    a_bytes = src_compose.read_bytes() + b"\n# PROJ_A_BYTES\n"
                    src_compose.write_bytes(a_bytes)
                    b_compose = tmp_path / "proj-b-source.yml"
                    b_bytes = src_compose.read_bytes().replace(b"# PROJ_A_BYTES", b"# PROJ_B_BYTES")
                    b_compose.write_bytes(b_bytes)

                    # Patch fake docker to support both proj-a and proj-b labels and pause during `up -d` read phase.
                    bin_dir = tmp_path / "bin"
                    ready_up = tmp_path / "a-in-up"
                    go_up = tmp_path / "a-go-up"
                    base_json_path = tmp_path / "base.json"
                    (bin_dir / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        'proj="mega2-linux"; has_fmt=0; has_labels=0; prev=""\n'
                        'for a in "$@"; do\n'
                        '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                        '  prev="$a"\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                        'import json, sys\n'
                        f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                        'proj, has_labels = sys.argv[1], sys.argv[2]\n'
                        'doc.setdefault("name", proj)\n'
                        'if proj == "mega2-linux":\n'
                        '    doc["services"].pop("nginx", None)\n'
                        'if has_labels == "1":\n'
                        f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_dir}/secrets/{{proj}}"}}\n'
                        '    for sec in ("services", "networks", "volumes"):\n'
                        '        for k, v in doc.get(sec, {}).items():\n'
                        '            v.setdefault("labels", {}).update(lbl)\n'
                        'print(json.dumps(doc))\n'
                        '\' "$proj" "$has_labels"\n'
                        '  exit 0\n'
                        'fi\n'
                        'if [[ "$*" == *" up -d "* && "$proj" == "proj-a" ]]; then\n'
                        f'  : > "{ready_up}"\n'
                        f'  while [[ ! -f "{go_up}" ]]; do sleep 0.05; done\n'
                        'fi\n'
                        'exit 0\n',
                        encoding="utf-8",
                    )
                    (bin_dir / "docker").chmod(0o700)

                    def _apply_cmd(project_name, downloaded, compose_src_path, extra_post=""):
                        dl_flag = "1" if downloaded else "0"
                        final_path = str(final_compose) if downloaded else str(compose_src_path)
                        rustfs_dir = tmp_path / f"rustfs-data-{project_name}"
                        rustfs_dir.mkdir(mode=0o700, exist_ok=True)
                        return (
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT="{project_name}"; '
                            f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                            f'AUTHORITY_ROOT="{state_dir}/secrets/{project_name}"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            f'DOWNLOADED_COMPOSE={dl_flag}; '
                            f'COMPOSE_DIR="$(dirname "{compose_src_path}")"; COMPOSE_FILE="{compose_src_path}"; '
                            f'FINAL_COMPOSE_FILE="{final_path}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rustfs_dir}"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                            f'cp "{base_json_path}" "$TMP_DIR/config.json"; export TMP_DIR; '
                            'apply_stack' + extra_post
                        )

                    proc_a = subprocess.Popen(
                        ["bash", "-c", _apply_cmd("proj-a", True, src_compose), "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    try:
                        deadline = time.monotonic() + 20.0
                        while not ready_up.exists() and time.monotonic() < deadline:
                            if proc_a.poll() is not None:
                                break
                            time.sleep(0.05)
                        self.assertTrue(ready_up.exists(), "proj-a did not reach docker compose up -d")

                        # Concurrent writer B (DOWNLOADED_COMPOSE=1) must be rejected while A holds lock during subsequent Compose reads.
                        proc_b_writer = subprocess.run(
                            ["bash", "-c", _apply_cmd("proj-b", True, b_compose), "bash", str(SCRIPT)],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc_b_writer.returncode, 0)
                        self.assertIn("locked", (proc_b_writer.stdout + proc_b_writer.stderr).lower())
                        self.assertEqual(final_compose.read_bytes(), a_bytes)

                        # Concurrent reader B (DOWNLOADED_COMPOSE=0 using shared FINAL_COMPOSE_FILE) must be rejected in apply_stack and load_rendered_config.
                        proc_b_reader = subprocess.run(
                            ["bash", "-c", _apply_cmd("proj-b", False, final_compose), "bash", str(SCRIPT)],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc_b_reader.returncode, 0)
                        self.assertIn("locked", (proc_b_reader.stdout + proc_b_reader.stderr).lower())

                        proc_b_load = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                                f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{state_dir}"; COMPOSE_FILE="{final_compose}"; '
                                'load_rendered_config',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc_b_load.returncode, 0)
                        self.assertIn("locked", (proc_b_load.stdout + proc_b_load.stderr).lower())
                    finally:
                        go_up.write_text("go", encoding="utf-8")
                        out_a, err_a = proc_a.communicate(timeout=30)
                    self.assertEqual(proc_a.returncode, 0, out_a + err_a)
                    self.assertEqual(final_compose.read_bytes(), a_bytes)

                    # Outside STATE_DIR (no existing lock file), load_rendered_config & apply_stack never create a lock file.
                    isolated_dir = tmp_path / "isolated-base"
                    isolated_dir.mkdir(mode=0o700)
                    isolated_yml = isolated_dir / "custom-local.yml"
                    isolated_yml.write_bytes(src_compose.read_bytes())
                    iso_rustfs = tmp_path / "rustfs-data-iso"
                    iso_rustfs.mkdir(mode=0o700)
                    proc_iso = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; '
                            f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                            f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{isolated_dir}"; COMPOSE_FILE="{isolated_yml}"; '
                            'FINAL_COMPOSE_FILE="$COMPOSE_FILE"; DISPLAY_COMPOSE_FILE="$COMPOSE_FILE"; '
                            'load_rendered_config; '
                            'PROJECT="proj-iso"; '
                            f'AUTHORITY_ROOT="{state_dir}/secrets/proj-iso"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{iso_rustfs}"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                            'export TMP_DIR; apply_stack',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc_iso.returncode, 0, proc_iso.stdout + proc_iso.stderr)
                    self.assertEqual(list(isolated_dir.glob(".dl26-compose-*.lock")), [])

                # Direct helper serialization + out-of-band rename survival (both initially absent and initially present).
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    auth_a = state_dir / "secrets" / "proj-a"
                    auth_a.mkdir(mode=0o700, parents=True)
                    final_compose = state_dir / digest_lock_base_name
                    if has_prior_base:
                        final_compose.write_bytes(b"PRIOR_BASE_CONTENT\n")
                    b_bytes = b"COMMITTED_BY_B_BYTES\n"

                    snap_ready = tmp_path / "snap-ready"
                    do_restore = tmp_path / "do-restore"
                    env_h = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), NO_COLOR="1")
                    proc_snap = subprocess.Popen(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; '
                            f'STATE_DIR="{state_dir}"; GATEWAY_DIR="{auth_a}"; OVERRIDE_FILE="{auth_a}/deploy-local.compose.yml"; '
                            f'DOWNLOADED_COMPOSE=1; FINAL_COMPOSE_FILE="{final_compose}"; '
                            'dl26_snapshot_published_overrides; '
                            f': > "{snap_ready}"; '
                            f'while [[ ! -f "{do_restore}" ]]; do sleep 0.05; done; '
                            'dl26_restore_published_overrides',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env_h,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    try:
                        deadline = time.monotonic() + 15.0
                        while not snap_ready.exists() and time.monotonic() < deadline:
                            if proc_snap.poll() is not None:
                                break
                            time.sleep(0.05)
                        self.assertTrue(snap_ready.exists())

                        # Helper-level B snapshot must fail while A holds FD 9 exclusive lock.
                        auth_b = state_dir / "secrets" / "proj-b"
                        auth_b.mkdir(mode=0o700, parents=True)
                        proc_b_snap = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; '
                                f'STATE_DIR="{state_dir}"; GATEWAY_DIR="{auth_b}"; OVERRIDE_FILE="{auth_b}/deploy-local.compose.yml"; '
                                f'DOWNLOADED_COMPOSE=1; FINAL_COMPOSE_FILE="{final_compose}"; '
                                'dl26_snapshot_published_overrides',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env_h,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc_b_snap.returncode, 0)

                        # Simulate out-of-band atomic rename by B while A never published FINAL_COMPOSE_FILE.
                        b_tmp = state_dir / ".b.tmp"
                        b_tmp.write_bytes(b_bytes)
                        os.replace(b_tmp, final_compose)
                    finally:
                        do_restore.write_text("go", encoding="utf-8")
                        out_s, err_s = proc_snap.communicate(timeout=20)
                    self.assertEqual(proc_snap.returncode, 0, out_s + err_s)
                    self.assertTrue(final_compose.exists())
                    self.assertEqual(final_compose.read_bytes(), b_bytes)

                    # Also verify out-of-band replacement AFTER A published (identity mismatch preserves newer file
                    # and fails closed with rollback incomplete + retained backup).
                    proc_oob = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; '
                            f'STATE_DIR="{state_dir}"; GATEWAY_DIR="{auth_a}"; OVERRIDE_FILE="{auth_a}/deploy-local.compose.yml"; '
                            f'DOWNLOADED_COMPOSE=1; FINAL_COMPOSE_FILE="{final_compose}"; '
                            'dl26_snapshot_published_overrides; '
                            'prior_id="ABSENT"; '
                            'if [[ -e "$FINAL_COMPOSE_FILE" ]]; then prior_id=$(dl26_file_identity "$FINAL_COMPOSE_FILE"); fi; '
                            f'printf "A_TEMP_BYTES\\n" > "{final_compose}"; '
                            'staged_id=$(dl26_file_identity "$FINAL_COMPOSE_FILE"); '
                            'dl26_write_publish_marker "${TMP_DIR}/dl26-override-snap/final-compose.published" "$prior_id" "$staged_id"; '
                            'DL26_FINAL_COMPOSE_PUBLISHED=1; '
                            f'printf "B_NEWER_BYTES\\n" > "{final_compose}.tmp" && mv -f "{final_compose}.tmp" "{final_compose}"; '
                            'dl26_restore_published_overrides',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env_h,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc_oob.returncode, 0, proc_oob.stdout + proc_oob.stderr)
                    self.assertIn("modified out-of-band", proc_oob.stderr)
                    self.assertIn("rollback incomplete", proc_oob.stderr)
                    self.assertEqual(final_compose.read_bytes(), b"B_NEWER_BYTES\n")
                    retained_backups = list(auth_a.glob("dl26-rollback-backup.*"))
                    self.assertEqual(len(retained_backups), 1)
                    self.assertTrue((retained_backups[0] / "final-compose.published").is_file())
                    shutil.rmtree(retained_backups[0])

                # Sequential: B commits B_BYTES, then A fails mid-publish -> A rolls back and B_BYTES survive intact.
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    (state_dir / "secrets" / "proj-a").mkdir(mode=0o700, parents=True)
                    (state_dir / "secrets" / "proj-b").mkdir(mode=0o700, parents=True)
                    final_compose = state_dir / digest_lock_base_name
                    if has_prior_base:
                        final_compose.write_bytes(b"INITIAL_PRIOR\n")

                    env_b = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
                    b_src = tmp_path / "b-compose.yml"
                    b_bytes = (tmp_path / digest_lock_base_name).read_bytes() + b"\n# COMMITTED_BY_B\n"
                    b_src.write_bytes(b_bytes)
                    a_src = tmp_path / "a-compose.yml"
                    a_bytes = (tmp_path / digest_lock_base_name).read_bytes() + b"\n# ATTEMPTED_BY_A\n"
                    a_src.write_bytes(a_bytes)

                    base_json_path = tmp_path / "base.json"
                    (tmp_path / "bin" / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        'proj="proj-b"; has_fmt=0; has_labels=0; prev=""\n'
                        'for a in "$@"; do\n'
                        '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                        '  prev="$a"\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                        'import json, sys\n'
                        f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                        'proj, has_labels = sys.argv[1], sys.argv[2]\n'
                        'doc.setdefault("name", proj)\n'
                        'if proj == "mega2-linux":\n'
                        '    doc["services"].pop("nginx", None)\n'
                        'if has_labels == "1":\n'
                        f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_dir}/secrets/{{proj}}"}}\n'
                        '    for sec in ("services", "networks", "volumes"):\n'
                        '        for k, v in doc.get(sec, {}).items():\n'
                        '            v.setdefault("labels", {}).update(lbl)\n'
                        'print(json.dumps(doc))\n'
                        '\' "$proj" "$has_labels"\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "docker").chmod(0o700)

                    def _seq_cmd(proj, src_file):
                        rustfs_dir = tmp_path / f"rustfs-seq-{proj}"
                        rustfs_dir.mkdir(mode=0o700, exist_ok=True)
                        return (
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT="{proj}"; '
                            f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                            f'AUTHORITY_ROOT="{state_dir}/secrets/{proj}"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'DOWNLOADED_COMPOSE=1; '
                            f'COMPOSE_DIR="$(dirname "{src_file}")"; COMPOSE_FILE="{src_file}"; '
                            f'FINAL_COMPOSE_FILE="{final_compose}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rustfs_dir}"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                            f'cp "{base_json_path}" "$TMP_DIR/config.json"; export TMP_DIR; '
                            'apply_stack'
                        )

                    proc_b_seq = subprocess.run(
                        ["bash", "-c", _seq_cmd("proj-b", b_src), "bash", str(SCRIPT)],
                        env=env_b,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc_b_seq.returncode, 0, proc_b_seq.stdout + proc_b_seq.stderr)
                    self.assertEqual(final_compose.read_bytes(), b_bytes)

                    # Now fail A mid-publish on dlwb-override.yml mv; A must restore B_BYTES intact.
                    fake_mv = tmp_path / "bin" / "mv"
                    fake_mv.write_text(
                        "#!/usr/bin/env bash\n"
                        'dest="${@: -1}"\n'
                        'if [[ "$dest" == */dlwb-override.yml ]]; then\n'
                        '  printf "%s\\n" "simulated dlwb failure" >&2\n'
                        "  exit 1\n"
                        "fi\n"
                        'exec /bin/mv "$@"\n',
                        encoding="utf-8",
                    )
                    fake_mv.chmod(0o700)
                    proc_a_fail = subprocess.run(
                        ["bash", "-c", _seq_cmd("proj-a", a_src), "bash", str(SCRIPT)],
                        env=env_b,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc_a_fail.returncode, 0)
                    self.assertEqual(final_compose.read_bytes(), b_bytes)

    def test_dl26_r3_wizard_digest_warning_matches_custom_base_compose(self):
        pg_digest = f"reg.example/db:18@sha256:{'a' * 64}"
        gw_digest = f"reg.example/gw:1.0@sha256:{'b' * 64}"
        custom_base = {
            "services": {
                "postgres": {"image": pg_digest, "environment": {}},
                "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                "rustfs": {"image": "reg.example/fs:v1", "environment": {}},
                "rustfs-init": {"image": "reg.example/rc:v1", "environment": {}},
                "mega2": {
                    "image": "genedna/mega2:latest",
                    "network_mode": "host",
                    "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"},
                },
            },
            "x-mega-gateway": {
                "image": gw_digest,
                "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222},
            },
        }
        ports = _free_ports()

        def _pre_tag_active_digests(cfg_doc, mode_str, access_str, env_map):
            state_env = {
                "DL_MODE": mode_str,
                "DL_PLATFORM": "linux",
                "DL_ACCESS": access_str,
                "DL_PROJECT": "codexp2",
                "DL_DEPLOY_DIR_CLI": env_map["DL_DEPLOY_DIR_CLI"],
            }
            for k in (
                "DL_IMAGE_MEGA2",
                "DL_IMAGE_POSTGRES",
                "DL_IMAGE_REDIS",
                "DL_IMAGE_RUSTFS",
                "DL_IMAGE_RUSTFS_INIT",
                "DL_IMAGE_NGINX",
            ):
                if env_map.get(k):
                    state_env[k] = env_map[k]
            st = compose_gen.state_from_env(state_env)
            active = list(compose_gen.SERVICES[mode_str])
            if access_str == "external":
                active.append("nginx")
            lost = set()
            for svc in compose_gen.SERVICE_ORDER:
                if svc not in active:
                    continue
                ref = compose_gen._resolve_service_image(
                    st, svc, compose_gen.CANONICAL_IMAGES[svc], config=cfg_doc, use_tag=False
                )
                if "@" in ref:
                    lost.add(svc)
            return lost

        cases = (
            ("codex_local", "local", {}, ["postgres"], {"postgres": "reg.example/db:rc1", "rustfs": "reg.example/fs:rc1", "rustfs-init": "reg.example/rc:rc1"}),
            ("codex_external_gateway", "external", {}, ["postgres", "nginx"], {"postgres": "reg.example/db:rc1", "rustfs": "reg.example/fs:rc1", "rustfs-init": "reg.example/rc:rc1", "nginx": "reg.example/gw:rc1"}),
            ("explicit_dl_image_postgres_override", "local", {"DL_IMAGE_POSTGRES": "reg.example/explicit-pg:v2"}, [], {"postgres": "reg.example/explicit-pg:rc1", "rustfs": "reg.example/fs:rc1", "rustfs-init": "reg.example/rc:rc1"}),
        )
        for case_name, access_mode, extra_img_env, exp_list, exp_rendered in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    env = dict(
                        os.environ,
                        TMPDIR=str(tmp_path),
                        HOME=str(tmp_path),
                        MEGA2_DEPLOY_DIR=str(state_dir),
                        DL_DEPLOY_DIR_CLI=str(state_dir),
                        MEGA2_DEPLOY_LANG="en",
                        NO_COLOR="1",
                        **ports,
                    )
                    for k in (
                        "DL_MODE",
                        "DL_PLATFORM",
                        "DL_ACCESS",
                        "DL_PROJECT",
                        "DL_IMAGE_MEGA2",
                        "DL_IMAGE_POSTGRES",
                        "DL_IMAGE_REDIS",
                        "DL_IMAGE_RUSTFS",
                        "DL_IMAGE_RUSTFS_INIT",
                        "DL_IMAGE_NGINX",
                        "DL_IMAGE_GATEWAY",
                        "DL_IMAGE_TAG",
                        "DL_PULL_POLICY",
                        "MEGA2_DEPLOY_PULL_POLICY",
                        "DL_CONFIG_FILE",
                        "MEGA2_CONFIG",
                    ):
                        env.pop(k, None)
                    env.update(extra_img_env)
                    env["DL_IMAGE_TAG"] = "rc1"
                    env["DL_ACCESS"] = access_mode

                    cfg_json_path = tmp_path / "config.json"
                    cfg_json_path.write_text(json.dumps(custom_base), encoding="utf-8")
                    out_yml = tmp_path / "dlwb-out.yml"
                    script = (
                        'set -euo pipefail; source "$1"; reset_runtime_state; make_py_runtime; tui_init; '
                        f'TMP_DIR="{tmp_path}"; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                        'PROJECT="codexp2"; AUTHORITY_ROOT="$STATE_DIR/secrets/$PROJECT"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                        f'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS="{access_mode}"; '
                        'IMAGE_MEGA2="genedna/mega2:latest"; GATEWAY_IMAGE=""; '
                        'dl26_seed_effective_images ""; '
                        'dl26_resolve_wizard_images; '
                        'printf "STRIPPED=%s\\nSERVICES=%s\\n" "$DL26_RESOLVED_DIGEST_STRIPPED" "$DL26_RESOLVED_DIGEST_SERVICES"; '
                        'dlwb_prepare_override --no-probe --images-only --base-json "$TMP_DIR/config.json"; '
                        f'cp "$TMP_DIR/dlwb-override.yml" "{out_yml}"'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    kv = {}
                    for line in proc.stdout.splitlines():
                        if "=" in line:
                            k, v = line.split("=", 1)
                            kv[k] = v
                    disclosed = [s.strip() for s in kv.get("SERVICES", "").split(",") if s.strip()]
                    expected_lost = _pre_tag_active_digests(custom_base, "storage-only", access_mode, env)
                    self.assertEqual(set(disclosed), expected_lost)
                    self.assertEqual(disclosed, exp_list)
                    self.assertEqual(kv.get("STRIPPED"), "1" if exp_list else "0")

                    rendered_text = out_yml.read_text(encoding="utf-8")
                    self.assertNotIn("@sha256", rendered_text)
                    for svc, exp_img in exp_rendered.items():
                        self.assertIn(f'image: "{exp_img}"', _block(rendered_text, svc))

    def test_dl26_r3_render_state_preserves_custom_x_mega_gateway_image(self):
        gw_digest = f"reg.example:5000/team/gw:pinned@sha256:{'e' * 64}"
        cfg = {
            "services": {
                "postgres": {"image": "postgres:18.7-alpine3.24"},
                "redis": {"image": "redis:8.10.1-alpine3.23"},
                "rustfs": {"image": "rustfs/rustfs:1.0.7"},
                "rustfs-init": {"image": "rustfs/rc:v0.1.38"},
                "mega2": {"image": "genedna/mega2:latest", "network_mode": "host"},
            },
            "x-mega-gateway": {
                "image": gw_digest,
                "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222},
            },
            "networks": {"default": {}},
            "volumes": {"pg_data": {}, "redis_data": {}, "rustfs_data": {}, "mega2_data": {}},
        }
        for images_only in (True, False):
            with self.subTest(images_only=images_only):
                with tempfile.TemporaryDirectory() as tmp:
                    st_default = _state(mode="storage-only", platform="linux", deploy_dir=tmp)
                    options_schema.apply_value(st_default, "access.scope", "external", "cli")
                    out_default = compose_gen.render_state(st_default, config=cfg, images_only=images_only)
                    self.assertIn(f'image: "{gw_digest}"', _block(out_default, "nginx"))

                    st_tag = _state(mode="storage-only", platform="linux", deploy_dir=tmp)
                    options_schema.apply_value(st_tag, "access.scope", "external", "cli")
                    options_schema.apply_value(st_tag, "images.tag", "rc1", "cli")
                    out_tag = compose_gen.render_state(st_tag, config=cfg, images_only=images_only)
                    self.assertIn('image: "reg.example:5000/team/gw:rc1"', _block(out_tag, "nginx"))

                    st_explicit = _state(mode="storage-only", platform="linux", deploy_dir=tmp)
                    options_schema.apply_value(st_explicit, "access.scope", "external", "cli")
                    options_schema.apply_value(st_explicit, "images.nginx", "override.example:6000/gw/nginx:custom", "cli")
                    out_explicit = compose_gen.render_state(st_explicit, config=cfg, images_only=images_only)
                    self.assertIn('image: "override.example:6000/gw/nginx:custom"', _block(out_explicit, "nginx"))

    def test_dl26_r3_downloaded_compose_copy_signal_cleans_stage_tmp(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            for has_prior_base in (False, True):
                with self.subTest(sig=sig.name, has_prior_base=has_prior_base):
                    with tempfile.TemporaryDirectory() as tmp:
                        tmp_path = Path(tmp).resolve()
                        state_dir = tmp_path / "state"
                        authority = state_dir / "secrets" / "pcheck"
                        authority.mkdir(mode=0o700, parents=True)
                        previous = {
                            authority / "deploy-local.compose.yml": b"PREV_OVERRIDE\n",
                            authority / "scope-labels.yml": b"PREV_LABELS\n",
                            authority / "dlwb-override.yml": b"PREV_DLWB\n",
                            authority / "gateway.json": b'{"services":{"nginx":{"image":"old-gw"}}}\n',
                        }
                        for path, payload in previous.items():
                            path.write_bytes(payload)
                        old_base_bytes = b"name: pcheck\n# PRIOR_BASE\n"
                        final_compose = state_dir / "linux-storage-only-compose.yml"
                        if has_prior_base:
                            final_compose.write_bytes(old_base_bytes)

                        env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"})
                        bin_dir = tmp_path / "bin"
                        stage_created = tmp_path / "stage-created"
                        (bin_dir / "cp").write_text(
                            "#!/usr/bin/env bash\n"
                            'dest="${@: -1}"\n'
                            f'if [[ "$dest" == "{state_dir}/.m2w."* ]]; then\n'
                            '  printf "PARTIAL_STAGE\\n" > "$dest"\n'
                            f'  : > "{stage_created}"\n'
                            '  sleep 30\n'
                            '  exit 1\n'
                            'fi\n'
                            'exec /bin/cp "$@"\n',
                            encoding="utf-8",
                        )
                        (bin_dir / "cp").chmod(0o700)

                        proc = subprocess.Popen(
                            [
                                "bash",
                                "-c",
                                'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                                'exec 4>&2; tui_init; '
                                'PLATFORM=linux; HOST_OS=linux; RECREATE=1; MODE=storage; PROJECT=pcheck; '
                                f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                                f'AUTHORITY_ROOT="{authority}"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                                'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                                'DOWNLOADED_COMPOSE=1; '
                                f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{tmp_path}/linux-storage-only-compose.yml"; '
                                f'FINAL_COMPOSE_FILE="{final_compose}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                                'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN="workspace.mega2.internal"; '
                                'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                                'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                                'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                                'SSH_ENABLED=false; PORT_SSH=""; '
                                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                                'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                                f'VOLUME_ACTION=keep; VOL_DIR_RUSTFS="{tmp_path}/rustfs-data"; '
                                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                                'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=missing; '
                                f'cp "{tmp_path}/base.json" "$TMP_DIR/config.json"; export TMP_DIR; '
                                'apply_stack',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            start_new_session=True,
                        )
                        try:
                            deadline = time.monotonic() + 20.0
                            while not stage_created.exists() and time.monotonic() < deadline:
                                if proc.poll() is not None:
                                    break
                                time.sleep(0.05)
                            self.assertTrue(stage_created.exists(), "installer never reached downloaded-Compose copy window")
                            self.assertNotEqual(list(state_dir.glob(".m2w.*")), [])
                            os.killpg(proc.pid, sig)
                            out, err = proc.communicate(timeout=15)
                        finally:
                            if proc.poll() is None:
                                os.killpg(proc.pid, signal.SIGKILL)
                                proc.communicate(timeout=5)
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertEqual(list(state_dir.glob(".m2w.*")), [], out + err)
                        self.assertEqual(list(authority.glob(".m2w.*")), [], out + err)
                        for path, payload in previous.items():
                            self.assertEqual(path.read_bytes(), payload, path)
                        if has_prior_base:
                            self.assertTrue(final_compose.exists())
                            self.assertEqual(final_compose.read_bytes(), old_base_bytes)
                        else:
                            self.assertFalse(final_compose.exists())

    def test_dl26_r4_downloaded_compose_signal_after_mv_and_pre_mv_rollback(self):
        for phase in ("after_mv", "before_mv"):
            for sig in (signal.SIGTERM, signal.SIGINT):
                for has_prior_base in (False, True):
                    with self.subTest(phase=phase, sig=sig.name, has_prior_base=has_prior_base):
                        with tempfile.TemporaryDirectory() as tmp:
                            tmp_path = Path(tmp).resolve()
                            state_dir = tmp_path / "state"
                            authority = state_dir / "secrets" / "pcheck"
                            authority.mkdir(mode=0o700, parents=True)
                            previous = {
                                authority / "deploy-local.compose.yml": b"PREV_OVERRIDE\n",
                                authority / "scope-labels.yml": b"PREV_LABELS\n",
                                authority / "dlwb-override.yml": b"PREV_DLWB\n",
                                authority / "gateway.json": b'{"services":{"nginx":{"image":"old-gw"}}}\n',
                            }
                            for path, payload in previous.items():
                                path.write_bytes(payload)
                                if path.name == "gateway.json":
                                    path.chmod(0o600)
                            old_base_bytes = b"name: pcheck\n# PRIOR_BASE\n"
                            final_compose = state_dir / "linux-storage-only-compose.yml"
                            if has_prior_base:
                                final_compose.write_bytes(old_base_bytes)

                            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"})
                            src_compose = tmp_path / "linux-storage-only-compose.yml"
                            new_base_bytes = src_compose.read_bytes() + b"\n# NEW_PUBLISHED_BASE\n"
                            src_compose.write_bytes(new_base_bytes)

                            bin_dir = tmp_path / "bin"
                            mv_reached = tmp_path / "mv-reached"
                            if phase == "after_mv":
                                (bin_dir / "mv").write_text(
                                    "#!/usr/bin/env bash\n"
                                    'src="${@: -2:1}"\n'
                                    'dest="${@: -1}"\n'
                                    f'if [[ "$src" == */.m2w.* && "$dest" == "{final_compose}" ]]; then\n'
                                    '  /bin/mv "$@"\n'
                                    f'  : > "{mv_reached}"\n'
                                    '  sleep 30\n'
                                    '  exit 1\n'
                                    'fi\n'
                                    'exec /bin/mv "$@"\n',
                                    encoding="utf-8",
                                )
                            else:
                                (bin_dir / "mv").write_text(
                                    "#!/usr/bin/env bash\n"
                                    'src="${@: -2:1}"\n'
                                    'dest="${@: -1}"\n'
                                    f'if [[ "$src" == */.m2w.* && "$dest" == "{final_compose}" ]]; then\n'
                                    f'  : > "{mv_reached}"\n'
                                    '  sleep 30\n'
                                    '  exit 1\n'
                                    'fi\n'
                                    'exec /bin/mv "$@"\n',
                                    encoding="utf-8",
                                )
                            (bin_dir / "mv").chmod(0o700)

                            proc = subprocess.Popen(
                                [
                                    "bash",
                                    "-c",
                                    'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                                    'exec 4>&2; tui_init; '
                                    'PLATFORM=linux; HOST_OS=linux; RECREATE=1; MODE=storage; PROJECT=pcheck; '
                                    f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                                    f'AUTHORITY_ROOT="{authority}"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                                    'DOWNLOADED_COMPOSE=1; '
                                    f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{src_compose}"; '
                                    f'FINAL_COMPOSE_FILE="{final_compose}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                                    'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN="workspace.mega2.internal"; '
                                    'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                                    'SSH_ENABLED=false; PORT_SSH=""; '
                                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                                    f'VOLUME_ACTION=keep; VOL_DIR_RUSTFS="{tmp_path}/rustfs-data"; '
                                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=missing; '
                                    f'cp "{tmp_path}/base.json" "$TMP_DIR/config.json"; export TMP_DIR; '
                                    'apply_stack',
                                    "bash",
                                    str(SCRIPT),
                                ],
                                env=env,
                                text=True,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                start_new_session=True,
                            )
                            try:
                                deadline = time.monotonic() + 45.0
                                while not mv_reached.exists() and time.monotonic() < deadline:
                                    if proc.poll() is not None:
                                        break
                                    time.sleep(0.05)
                                self.assertTrue(mv_reached.exists(), "installer never reached mv window")
                                if phase == "after_mv":
                                    self.assertTrue(final_compose.exists())
                                    self.assertEqual(final_compose.read_bytes(), new_base_bytes)
                                os.killpg(proc.pid, sig)
                                out, err = proc.communicate(timeout=15)
                            finally:
                                if proc.poll() is None:
                                    os.killpg(proc.pid, signal.SIGKILL)
                                    proc.communicate(timeout=5)
                            self.assertNotEqual(proc.returncode, 0)
                            self.assertNotIn("rollback incomplete", out + err)
                            self.assertEqual(list(state_dir.glob(".m2w.*")), [], out + err)
                            self.assertEqual(list(authority.glob(".m2w.*")), [], out + err)
                            self.assertEqual(list(authority.glob("dl26-rollback-backup.*")), [], out + err)
                            for path, payload in previous.items():
                                self.assertEqual(path.read_bytes(), payload, path)
                            if has_prior_base:
                                self.assertTrue(final_compose.exists(), out + err)
                                self.assertEqual(final_compose.read_bytes(), old_base_bytes)
                            else:
                                self.assertFalse(final_compose.exists(), out + err)

    def test_dl26_r4_marker_write_failure_aborts_before_mv_and_missing_marker_fails_closed(self):
        # 1) Marker write failure before publication must abort BEFORE mv and leave base untouched.
        for has_prior_base in (False, True):
            with self.subTest(has_prior_base=has_prior_base):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    authority = state_dir / "secrets" / "pcheck"
                    authority.mkdir(mode=0o700, parents=True)
                    previous = {
                        authority / "deploy-local.compose.yml": b"PREV_OVERRIDE\n",
                        authority / "scope-labels.yml": b"PREV_LABELS\n",
                        authority / "dlwb-override.yml": b"PREV_DLWB\n",
                        authority / "gateway.json": b'{"services":{"nginx":{"image":"old-gw"}}}\n',
                    }
                    for path, payload in previous.items():
                        path.write_bytes(payload)
                    old_base_bytes = b"name: pcheck\n# PRIOR_BASE\n"
                    final_compose = state_dir / "linux-storage-only-compose.yml"
                    if has_prior_base:
                        final_compose.write_bytes(old_base_bytes)

                    env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"})
                    src_compose = tmp_path / "linux-storage-only-compose.yml"
                    src_compose.write_bytes(src_compose.read_bytes() + b"\n# SHOULD_NOT_PUBLISH\n")
                    mv_probe = tmp_path / "mv-called"
                    (tmp_path / "bin" / "mv").write_text(
                        "#!/usr/bin/env bash\n"
                        'dest="${@: -1}"\n'
                        f'if [[ "$dest" == "{final_compose}" ]]; then : > "{mv_probe}"; fi\n'
                        'exec /bin/mv "$@"\n',
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "mv").chmod(0o700)

                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            'dl26_write_publish_marker() { return 1; }; '
                            'PLATFORM=linux; HOST_OS=linux; RECREATE=1; MODE=storage; PROJECT=pcheck; '
                            f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                            f'AUTHORITY_ROOT="{authority}"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                            'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'DOWNLOADED_COMPOSE=1; '
                            f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{src_compose}"; '
                            f'FINAL_COMPOSE_FILE="{final_compose}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                            'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN="workspace.mega2.internal"; '
                            'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=keep; VOL_DIR_RUSTFS="{tmp_path}/rustfs-data"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=missing; '
                            f'cp "{tmp_path}/base.json" "$TMP_DIR/config.json"; export TMP_DIR; '
                            'apply_stack',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertFalse(mv_probe.exists(), "mv must not run when marker write fails")
                    self.assertEqual(list(state_dir.glob(".m2w.*")), [], proc.stdout + proc.stderr)
                    for path, payload in previous.items():
                        self.assertEqual(path.read_bytes(), payload, path)
                    if has_prior_base:
                        self.assertTrue(final_compose.exists())
                        self.assertEqual(final_compose.read_bytes(), old_base_bytes)
                    else:
                        self.assertFalse(final_compose.exists())

        # 2) Missing marker during apply_stack rollback fails closed with "rollback incomplete" + backup retained.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            authority = state_dir / "secrets" / "pcheck"
            authority.mkdir(mode=0o700, parents=True)
            (authority / "deploy-local.compose.yml").write_bytes(b"PREV_OV\n")
            final_compose = state_dir / "linux-storage-only-compose.yml"
            final_compose.write_bytes(b"name: pcheck\n# PRIOR_BASE\n")
            env = self._apply_stack_storage_fixture(
                tmp_path,
                extra_env={"MEGA2_DEPLOY_PULL_POLICY": "missing"},
                fail_dlwb_mv=True,
                remove_meta_before_dlwb_fail="final-compose.published",
            )
            src_compose = tmp_path / "linux-storage-only-compose.yml"
            published_bytes = src_compose.read_bytes() + b"\n# PUBLISHED_BEFORE_FAIL\n"
            src_compose.write_bytes(published_bytes)
            proc = subprocess.run(
                [
                    "bash",
                    "-c",
                    'source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT=pcheck; '
                    f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                    f'AUTHORITY_ROOT="{authority}"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                    'OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'DOWNLOADED_COMPOSE=1; '
                    f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{src_compose}"; '
                    f'FINAL_COMPOSE_FILE="{final_compose}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                    'ACCESS=external; BIND_IP=192.0.2.24; DOMAIN="workspace.mega2.internal"; '
                    'GW_WEB=18443; GW_GIT=19443; GW_S3=20443; GW_SSH=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{tmp_path}/rustfs-data"; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=missing; '
                    f'cp "{tmp_path}/base.json" "$TMP_DIR/config.json"; export TMP_DIR; '
                    'apply_stack',
                    "bash",
                    str(SCRIPT),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            combined = proc.stdout + proc.stderr
            self.assertIn("missing or unreadable publication marker", combined)
            self.assertIn("rollback incomplete", combined.lower())
            self.assertEqual(final_compose.read_bytes(), published_bytes)
            backups = list(authority.glob("dl26-rollback-backup.*"))
            self.assertEqual(len(backups), 1, combined)
            self.assertTrue((backups[0] / "final-compose").is_file())
            self.assertTrue((backups[0] / "final-compose.meta").is_file())

        # 3) Unreadable (000) and invalid marker cases via direct rollback helper.
        for bad_mode in ("missing", "unreadable", "empty"):
            with self.subTest(bad_mode=bad_mode):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    auth = state_dir / "secrets" / "pcheck"
                    auth.mkdir(mode=0o700, parents=True)
                    final_compose = state_dir / "linux-storage-only-compose.yml"
                    final_compose.write_bytes(b"PRIOR\n")
                    env_h = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), NO_COLOR="1")
                    mut_cmd = {
                        "missing": 'rm -f "${TMP_DIR}/dl26-override-snap/final-compose.published"',
                        "unreadable": 'chmod 000 "${TMP_DIR}/dl26-override-snap/final-compose.published"',
                        "empty": ': > "${TMP_DIR}/dl26-override-snap/final-compose.published"',
                    }[bad_mode]
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; '
                            f'STATE_DIR="{state_dir}"; GATEWAY_DIR="{auth}"; OVERRIDE_FILE="{auth}/deploy-local.compose.yml"; '
                            f'DOWNLOADED_COMPOSE=1; FINAL_COMPOSE_FILE="{final_compose}"; '
                            'dl26_snapshot_published_overrides; '
                            'prior_id=$(dl26_file_identity "$FINAL_COMPOSE_FILE"); '
                            f'printf "PUBLISHED\\n" > "{final_compose}"; '
                            'staged_id=$(dl26_file_identity "$FINAL_COMPOSE_FILE"); '
                            'dl26_write_publish_marker "${TMP_DIR}/dl26-override-snap/final-compose.published" "$prior_id" "$staged_id"; '
                            'DL26_FINAL_COMPOSE_PUBLISHED=1; '
                            f'{mut_cmd}; '
                            'dl26_restore_published_overrides',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env_h,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("rollback incomplete", proc.stderr)
                    self.assertEqual(final_compose.read_bytes(), b"PUBLISHED\n")
                    backups = list(auth.glob("dl26-rollback-backup.*"))
                    self.assertEqual(len(backups), 1, proc.stderr)
                    for item in backups[0].iterdir():
                        item.chmod(0o600)

    def test_dl26_r4_wizard_preview_to_apply_base_drift_refusal(self):
        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:preview-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:writer-b")

        for lock_present_at_preview in (True, False):
            with self.subTest(lock_present_at_preview=lock_present_at_preview):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    (state_dir / "secrets" / "proj-reader").mkdir(mode=0o700, parents=True)
                    (state_dir / "secrets" / "proj-writer").mkdir(mode=0o700, parents=True)
                    shared_base = state_dir / "linux-storage-only-compose.yml"
                    shared_base.write_text(base_a_text, encoding="utf-8")
                    writer_src = tmp_path / "writer-compose.yml"
                    writer_src.write_text(base_b_text, encoding="utf-8")

                    env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
                    if lock_present_at_preview:
                        proc_seed_lock = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; '
                                f'dl26_acquire_compose_base_lock "{shared_base}" exclusive 1; '
                                'dl26_release_compose_base_lock',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(proc_seed_lock.returncode, 0, proc_seed_lock.stderr)
                        self.assertNotEqual(list(state_dir.glob(".dl26-compose-*.lock")), [])
                    else:
                        self.assertEqual(list(state_dir.glob(".dl26-compose-*.lock")), [])

                    # Fake docker reads Redis image from the Compose YAML (-f) passed by the caller.
                    base_json_path = tmp_path / "base.json"
                    (tmp_path / "bin" / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        'proj="mega2-linux"; has_fmt=0; has_labels=0; compose_file=""; prev=""\n'
                        'for a in "$@"; do\n'
                        '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                        '  if [[ "$prev" == "-f" && -z "$compose_file" ]]; then compose_file="$a"; fi\n'
                        '  prev="$a"\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                        'import json, re, sys\n'
                        f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                        'proj, has_labels, cfile = sys.argv[1], sys.argv[2], sys.argv[3]\n'
                        'doc["name"] = "mega2-linux"\n'
                        'if proj == "mega2-linux":\n'
                        '    doc["services"].pop("nginx", None)\n'
                        'if cfile:\n'
                        '    txt = open(cfile, encoding="utf-8").read()\n'
                        '    m = re.search(r"reg\\.example/redis:[A-Za-z0-9_.-]+", txt)\n'
                        '    if m:\n'
                        '        doc["services"]["redis"]["image"] = m.group(0)\n'
                        'if has_labels == "1":\n'
                        f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_dir}/secrets/{{proj}}"}}\n'
                        '    for sec in ("services", "networks", "volumes"):\n'
                        '        for k, v in doc.get(sec, {}).items():\n'
                        '            v.setdefault("labels", {}).update(lbl)\n'
                        'print(json.dumps(doc))\n'
                        '\' "$proj" "$has_labels" "$compose_file"\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "docker").chmod(0o700)

                    # Step 1: Reader previews base A and holds cached config.json + identity in a live shell session
                    # paused right before apply_stack while writer commits base B and releases the lock.
                    reader_ready = tmp_path / "reader-previewed"
                    reader_go = tmp_path / "reader-go-apply"
                    reader_rustfs = tmp_path / "rustfs-reader"
                    writer_rustfs = tmp_path / "rustfs-writer"
                    reader_rustfs.mkdir(mode=0o700)
                    writer_rustfs.mkdir(mode=0o700)

                    reader_proc = subprocess.Popen(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            f'export DL_PROJECT="proj-reader"; '
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                            f'prepare_deployment "{shared_base}"; '
                            'PROJECT="proj-reader"; '
                            f'AUTHORITY_ROOT="{state_dir}/secrets/proj-reader"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{reader_rustfs}"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                            f': > "{reader_ready}"; '
                            f'while [[ ! -f "{reader_go}" ]]; do sleep 0.05; done; '
                            'export TMP_DIR; apply_stack',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    try:
                        deadline = time.monotonic() + 15.0
                        while not reader_ready.exists() and time.monotonic() < deadline:
                            if reader_proc.poll() is not None:
                                break
                            time.sleep(0.05)
                        if not reader_ready.exists():
                            out_dbg, err_dbg = reader_proc.communicate(timeout=5)
                            self.fail(f"reader did not complete preview: {out_dbg}\n{err_dbg}")
                        if not lock_present_at_preview:
                            self.assertNotEqual(list(state_dir.glob(".dl26-compose-*.lock")), [])

                        # Step 2: Writer acquires exclusive lock (creating lock file if absent), commits base B, and releases.
                        writer_proc = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                                'exec 4>&2; tui_init; '
                                'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT="proj-writer"; '
                                f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                                f'AUTHORITY_ROOT="{state_dir}/secrets/proj-writer"; '
                                'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                                'DOWNLOADED_COMPOSE=1; '
                                f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{writer_src}"; '
                                f'FINAL_COMPOSE_FILE="{shared_base}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                                'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                                'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                                'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                                'SSH_ENABLED=false; PORT_SSH=""; '
                                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                                'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                                f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{writer_rustfs}"; '
                                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                                'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                                f'cp "{base_json_path}" "$TMP_DIR/config.json"; export TMP_DIR; apply_stack',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(writer_proc.returncode, 0, writer_proc.stdout + writer_proc.stderr)
                        self.assertEqual(shared_base.read_text(encoding="utf-8"), base_b_text)
                        self.assertNotEqual(list(state_dir.glob(".dl26-compose-*.lock")), [])
                    finally:
                        reader_go.write_text("go", encoding="utf-8")
                        out_r, err_r = reader_proc.communicate(timeout=20)

                    self.assertNotEqual(reader_proc.returncode, 0, out_r + err_r)
                    combined_r = (out_r + err_r).lower()
                    self.assertIn("changed after preview", combined_r)
                    self.assertIn("fresh preview", combined_r)
                    self.assertEqual(shared_base.read_text(encoding="utf-8"), base_b_text)
                    self.assertFalse((state_dir / "secrets" / "proj-reader" / "dlwb-override.yml").exists())
                    self.assertFalse((state_dir / "secrets" / "proj-reader" / "scope-labels.yml").exists())

    def test_dl26_r4_seeded_digest_warning_suppressed_by_env_or_wizard_edit(self):
        gw_digest = f"reg.example/gw:1.0@sha256:{'b' * 64}"
        mega2_digest = f"reg.example/mega2:1.0@sha256:{'c' * 64}"
        base_no_pg_digest = {
            "services": {
                "postgres": {"image": "postgres:18.7-alpine3.24", "environment": {}},
                "redis": {"image": "redis:8.10.1-alpine3.23", "environment": {}},
                "rustfs": {"image": "reg.example/fs:v1", "environment": {}},
                "rustfs-init": {"image": "reg.example/rc:v1", "environment": {}},
                "mega2": {
                    "image": "genedna/mega2:latest",
                    "network_mode": "host",
                    "environment": {"MEGA_CEDAR__ENFORCEMENT": "off"},
                },
            },
            "x-mega-gateway": {
                "image": gw_digest,
                "ports": {"web": 8443, "git": 9443, "objects": 10443, "ssh": 2222},
            },
        }
        ports = _free_ports()
        cases = (
            ("env_dl_image_nginx", "external", None, 'export DL_IMAGE_NGINX="reg.example/gw-env:v2"', "nginx", "reg.example/gw-env:rc1"),
            ("wizard_edit_nginx", "external", None, 'GATEWAY_IMAGE="reg.example/gw-edit:v2"; DL26_WIZARD_IMAGE_NGINX_EDITED=1', "nginx", "reg.example/gw-edit:rc1"),
            ("env_dl_image_mega2", "local", {"images": {"mega2": mega2_digest}}, 'export DL_IMAGE_MEGA2="reg.example/mega2-env:v2"', "mega2", "reg.example/mega2-env:rc1"),
            ("wizard_edit_mega2", "local", {"images": {"mega2": mega2_digest}}, 'IMAGE_MEGA2="reg.example/mega2-edit:v2"; DL26_WIZARD_IMAGE_MEGA2_EDITED=1', "mega2", "reg.example/mega2-edit:rc1"),
        )
        for case_name, access_mode, cfg_doc, post_seed_cmd, target_svc, expected_img in cases:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    env = dict(
                        os.environ,
                        TMPDIR=str(tmp_path),
                        HOME=str(tmp_path),
                        MEGA2_DEPLOY_DIR=str(state_dir),
                        DL_DEPLOY_DIR_CLI=str(state_dir),
                        MEGA2_DEPLOY_LANG="en",
                        NO_COLOR="1",
                        DL_IMAGE_TAG="rc1",
                        DL_ACCESS=access_mode,
                        **ports,
                    )
                    for k in (
                        "DL_MODE", "DL_PLATFORM", "DL_PROJECT",
                        "DL_IMAGE_MEGA2", "DL_IMAGE_POSTGRES", "DL_IMAGE_REDIS",
                        "DL_IMAGE_RUSTFS", "DL_IMAGE_RUSTFS_INIT", "DL_IMAGE_NGINX",
                        "DL_IMAGE_GATEWAY", "DL_PULL_POLICY", "MEGA2_DEPLOY_PULL_POLICY",
                        "DL_CONFIG_FILE", "MEGA2_CONFIG",
                    ):
                        env.pop(k, None)
                    if cfg_doc is not None:
                        cfg_file = tmp_path / "seed-cfg.json"
                        cfg_file.write_text(json.dumps(cfg_doc), encoding="utf-8")
                        env["DL_CONFIG_FILE"] = str(cfg_file)
                    (tmp_path / "config.json").write_text(json.dumps(base_no_pg_digest), encoding="utf-8")
                    out_yml = tmp_path / "dlwb-out.yml"
                    script = (
                        'set -euo pipefail; source "$1"; reset_runtime_state; make_py_runtime; tui_init; '
                        f'TMP_DIR="{tmp_path}"; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                        'PROJECT="r4digest"; AUTHORITY_ROOT="$STATE_DIR/secrets/$PROJECT"; GATEWAY_DIR="$AUTHORITY_ROOT"; '
                        f'PLATFORM=linux; HOST_OS=linux; MODE=storage; ACCESS="{access_mode}"; '
                        'IMAGE_MEGA2="genedna/mega2:latest"; GATEWAY_IMAGE=""; '
                        'dl26_seed_effective_images ""; '
                        f'{post_seed_cmd}; '
                        'dl26_resolve_wizard_images; '
                        'printf "SEEDED=%s\\nSTRIPPED=%s\\nSERVICES=%s\\n" '
                        '"$DL26_WIZARD_SEEDED_DIGEST_SERVICES" "$DL26_RESOLVED_DIGEST_STRIPPED" "$DL26_RESOLVED_DIGEST_SERVICES"; '
                        'dlwb_prepare_override --no-probe --images-only --base-json "$TMP_DIR/config.json"; '
                        f'cp "$TMP_DIR/dlwb-override.yml" "{out_yml}"'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", script, "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    kv = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
                    self.assertIn(target_svc, kv.get("SEEDED", ""))
                    self.assertEqual(kv.get("STRIPPED"), "0", proc.stdout)
                    self.assertEqual(kv.get("SERVICES"), "", proc.stdout)
                    self.assertIn(f'image: "{expected_img}"', _block(out_yml.read_text(encoding="utf-8"), target_svc))

    def test_dl26_r4_concurrent_readers_succeed_under_shared_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            for proj in ("proj-r1", "proj-r2", "proj-w3"):
                (state_dir / "secrets" / proj).mkdir(mode=0o700, parents=True)
            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
            shared_compose = state_dir / "linux-storage-only-compose.yml"
            shared_compose.write_bytes((tmp_path / "linux-storage-only-compose.yml").read_bytes())
            writer_src = tmp_path / "writer-src.yml"
            writer_src.write_bytes(shared_compose.read_bytes())

            ready_up = tmp_path / "r1-in-up"
            go_up = tmp_path / "r1-go-up"
            base_json_path = tmp_path / "base.json"
            (tmp_path / "bin" / "docker").write_text(
                "#!/usr/bin/env bash\n"
                'proj="mega2-linux"; has_fmt=0; has_labels=0; prev=""\n'
                'for a in "$@"; do\n'
                '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                '  prev="$a"\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                'import json, sys\n'
                f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                'proj, has_labels = sys.argv[1], sys.argv[2]\n'
                'doc["name"] = "mega2-linux"\n'
                'if proj == "mega2-linux":\n'
                '    doc["services"].pop("nginx", None)\n'
                'if has_labels == "1":\n'
                f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_dir}/secrets/{{proj}}"}}\n'
                '    for sec in ("services", "networks", "volumes"):\n'
                '        for k, v in doc.get(sec, {}).items():\n'
                '            v.setdefault("labels", {}).update(lbl)\n'
                'print(json.dumps(doc))\n'
                '\' "$proj" "$has_labels"\n'
                '  exit 0\n'
                'fi\n'
                'if [[ "$*" == *" up -d "* && "$proj" == "proj-r1" ]]; then\n'
                f'  : > "{ready_up}"\n'
                f'  while [[ ! -f "{go_up}" ]]; do sleep 0.05; done\n'
                'fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (tmp_path / "bin" / "docker").chmod(0o700)

            def _reader_cmd(proj):
                rdir = tmp_path / f"rustfs-{proj}"
                rdir.mkdir(mode=0o700, exist_ok=True)
                return (
                    'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; '
                    f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                    f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{state_dir}"; COMPOSE_FILE="{shared_compose}"; '
                    'FINAL_COMPOSE_FILE="$COMPOSE_FILE"; DISPLAY_COMPOSE_FILE="$COMPOSE_FILE"; '
                    'load_rendered_config; '
                    f'PROJECT="{proj}"; AUTHORITY_ROOT="{state_dir}/secrets/{proj}"; '
                    'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                    'export TMP_DIR; apply_stack'
                )

            proc_r1 = subprocess.Popen(
                ["bash", "-c", _reader_cmd("proj-r1"), "bash", str(SCRIPT)],
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 20.0
                while not ready_up.exists() and time.monotonic() < deadline:
                    if proc_r1.poll() is not None:
                        break
                    time.sleep(0.05)
                if not ready_up.exists():
                    out_dbg, err_dbg = proc_r1.communicate(timeout=5)
                    self.fail(f"reader 1 did not reach up -d: {out_dbg}\n{err_dbg}")

                # Concurrent reader 2 must succeed under shared lock without writer refusal.
                proc_r2 = subprocess.run(
                    ["bash", "-c", _reader_cmd("proj-r2"), "bash", str(SCRIPT)],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc_r2.returncode, 0, proc_r2.stdout + proc_r2.stderr)
                self.assertNotIn("locked", (proc_r2.stdout + proc_r2.stderr).lower())

                # Concurrent writer 3 must still be rejected while reader 1 holds shared lock.
                w_rdir = tmp_path / "rustfs-proj-w3"
                w_rdir.mkdir(mode=0o700, exist_ok=True)
                proc_w3 = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                        'exec 4>&2; tui_init; '
                        'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT="proj-w3"; '
                        f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                        f'AUTHORITY_ROOT="{state_dir}/secrets/proj-w3"; '
                        'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                        'DOWNLOADED_COMPOSE=1; '
                        f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{writer_src}"; '
                        f'FINAL_COMPOSE_FILE="{shared_compose}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                        'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                        'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                        'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                        'SSH_ENABLED=false; PORT_SSH=""; '
                        'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                        f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{w_rdir}"; '
                        'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                        'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                        f'cp "{base_json_path}" "$TMP_DIR/config.json"; export TMP_DIR; apply_stack',
                        "bash",
                        str(SCRIPT),
                    ],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(proc_w3.returncode, 0)
                self.assertIn("locked", (proc_w3.stdout + proc_w3.stderr).lower())
            finally:
                go_up.write_text("go", encoding="utf-8")
                out_r1, err_r1 = proc_r1.communicate(timeout=20)
            self.assertEqual(proc_r1.returncode, 0, out_r1 + err_r1)

    def test_dl26_r4_held_lock_reuse_rechecks_dev_ino_on_oob_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            target = state_dir / "linux-storage-only-compose.yml"
            target.write_text("name: shared\n", encoding="utf-8")
            env_h = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), NO_COLOR="1")

            lock_path_str = subprocess.check_output(
                ["bash", "-c", 'source "$1"; dl26_compose_base_lock_path "$2"', "bash", str(SCRIPT), str(target)],
                env=env_h,
                text=True,
            ).strip()
            lock_path = Path(lock_path_str)

            # 1) Contended out-of-band lock replacement: p1 holds old inode, lock file is replaced,
            #    p2 locks new inode, and p1 reuse call must detect dev/ino mismatch and fail.
            p1_ready = tmp_path / "p1-ready"
            p1_reacquire = tmp_path / "p1-reacquire"
            p2_ready = tmp_path / "p2-ready"
            p2_release = tmp_path / "p2-release"

            p1 = subprocess.Popen(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; '
                    f'dl26_acquire_compose_base_lock "{target}" exclusive 1; '
                    f': > "{p1_ready}"; '
                    f'while [[ ! -f "{p1_reacquire}" ]]; do sleep 0.05; done; '
                    f'if dl26_acquire_compose_base_lock "{target}" exclusive 1; then '
                    '  printf "REUSE_PASSED\\n"; exit 0; '
                    'else '
                    '  printf "REUSE_REJECTED\\n"; exit 1; '
                    'fi',
                    "bash",
                    str(SCRIPT),
                ],
                env=env_h,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            p2 = None
            try:
                deadline = time.monotonic() + 10.0
                while not p1_ready.exists() and time.monotonic() < deadline:
                    if p1.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(p1_ready.exists())
                self.assertTrue(lock_path.is_file())

                # Out-of-band deletion & replacement creates a brand-new inode.
                lock_path.unlink()
                p2 = subprocess.Popen(
                    [
                        "bash",
                        "-c",
                        'set -euo pipefail; source "$1"; '
                        f'dl26_acquire_compose_base_lock "{target}" exclusive 1; '
                        f': > "{p2_ready}"; '
                        f'while [[ ! -f "{p2_release}" ]]; do sleep 0.05; done; '
                        'dl26_release_compose_base_lock',
                        "bash",
                        str(SCRIPT),
                    ],
                    env=env_h,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                deadline = time.monotonic() + 10.0
                while not p2_ready.exists() and time.monotonic() < deadline:
                    if p2.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(p2_ready.exists())

                p1_reacquire.write_text("go", encoding="utf-8")
                out1, err1 = p1.communicate(timeout=10)
            finally:
                p1_reacquire.write_text("go", encoding="utf-8")
                p2_release.write_text("go", encoding="utf-8")
                if p1.poll() is None:
                    p1.kill()
                    p1.communicate(timeout=5)
                if p2 is not None:
                    p2.communicate(timeout=10)
            self.assertNotEqual(p1.returncode, 0, out1 + err1)
            self.assertIn("REUSE_REJECTED", out1)

            # 2) Uncontended out-of-band replacement: p3 re-acquires the new inode and blocks p4.
            p3_ready = tmp_path / "p3-ready"
            p3_reacquired = tmp_path / "p3-reacquired"
            p3_go = tmp_path / "p3-go"
            p3_done = tmp_path / "p3-done"
            p3 = subprocess.Popen(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; '
                    f'dl26_acquire_compose_base_lock "{target}" exclusive 1; '
                    f': > "{p3_ready}"; '
                    f'while [[ ! -f "{p3_go}" ]]; do sleep 0.05; done; '
                    f'dl26_acquire_compose_base_lock "{target}" exclusive 1; '
                    f': > "{p3_reacquired}"; '
                    f'while [[ ! -f "{p3_done}" ]]; do sleep 0.05; done; '
                    'dl26_release_compose_base_lock',
                    "bash",
                    str(SCRIPT),
                ],
                env=env_h,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 10.0
                while not p3_ready.exists() and time.monotonic() < deadline:
                    if p3.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(p3_ready.exists())
                lock_path.unlink()
                lock_path.write_bytes(b"")
                lock_path.chmod(0o600)
                p3_go.write_text("go", encoding="utf-8")
                deadline = time.monotonic() + 10.0
                while not p3_reacquired.exists() and time.monotonic() < deadline:
                    if p3.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(p3_reacquired.exists())
                p4 = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'set -euo pipefail; source "$1"; dl26_acquire_compose_base_lock "$2" exclusive 1',
                        "bash",
                        str(SCRIPT),
                        str(target),
                    ],
                    env=env_h,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(p4.returncode, 0)
            finally:
                p3_go.write_text("go", encoding="utf-8")
                p3_done.write_text("go", encoding="utf-8")
                out3, err3 = p3.communicate(timeout=10)
            self.assertEqual(p3.returncode, 0, out3 + err3)

    def test_dl26_r5_symlinked_base_compose_preview_and_apply(self):
        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:sym-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:sym-b")

        for mode_kind in ("plain", "symlink_outside_state_dir", "symlink_inside_state_dir"):
            with self.subTest(mode_kind=mode_kind):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    targets_dir = tmp_path / "targets"
                    targets_dir.mkdir(mode=0o700)
                    target_a = targets_dir / "target-a.yml"
                    target_b = targets_dir / "target-b.yml"
                    target_a.write_text(base_a_text, encoding="utf-8")
                    target_b.write_text(base_b_text, encoding="utf-8")

                    env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
                    docker_log = tmp_path / "docker.log"
                    base_json_path = tmp_path / "base.json"
                    (tmp_path / "bin" / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                        'proj="mega2-linux"; has_fmt=0; has_labels=0; compose_file=""; prev=""\n'
                        'for a in "$@"; do\n'
                        '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                        '  if [[ "$prev" == "-f" && -z "$compose_file" ]]; then compose_file="$a"; fi\n'
                        '  prev="$a"\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                        'import json, re, sys\n'
                        f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                        'proj, has_labels, cfile = sys.argv[1], sys.argv[2], sys.argv[3]\n'
                        'doc["name"] = "mega2-linux"\n'
                        'if proj == "mega2-linux":\n'
                        '    doc["services"].pop("nginx", None)\n'
                        'if cfile:\n'
                        '    txt = open(cfile, encoding="utf-8").read()\n'
                        '    m = re.search(r"reg\\.example/redis:[A-Za-z0-9_.-]+", txt)\n'
                        '    if m:\n'
                        '        doc["services"]["redis"]["image"] = m.group(0)\n'
                        'if has_labels == "1":\n'
                        f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_dir}/secrets/{{proj}}"}}\n'
                        '    for sec in ("services", "networks", "volumes"):\n'
                        '        for k, v in doc.get(sec, {}).items():\n'
                        '            v.setdefault("labels", {}).update(lbl)\n'
                        'print(json.dumps(doc))\n'
                        '\' "$proj" "$has_labels" "$compose_file"\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "docker").chmod(0o700)

                    outside_dir = tmp_path / "outside"
                    outside_dir.mkdir(mode=0o700)
                    if mode_kind == "plain":
                        base_path = outside_dir / "linux-storage-only-compose.yml"
                        base_path.write_text(base_a_text, encoding="utf-8")
                    elif mode_kind == "symlink_outside_state_dir":
                        base_path = outside_dir / "linux-storage-only-compose.yml"
                        base_path.symlink_to(target_a)
                    else:
                        base_path = state_dir / "linux-storage-only-compose.yml"
                        base_path.symlink_to(target_a)

                    def _run_preview_then_apply(project_name, pause_ready=None, pause_go=None):
                        auth_dir = state_dir / "secrets" / project_name
                        auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        rdir = tmp_path / f"rustfs-{project_name}"
                        rdir.mkdir(mode=0o700, exist_ok=True)
                        pause_hook = ""
                        if pause_ready is not None and pause_go is not None:
                            pause_hook = (
                                f': > "{pause_ready}"; '
                                f'while [[ ! -f "{pause_go}" ]]; do sleep 0.05; done; '
                            )
                        cmd = (
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            f'export DL_PROJECT="{project_name}"; '
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                            f'prepare_deployment "{base_path}"; '
                            f'PROJECT="{project_name}"; AUTHORITY_ROOT="{auth_dir}"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                            + pause_hook
                            + 'export TMP_DIR; apply_stack'
                        )
                        if pause_ready is not None:
                            return subprocess.Popen(
                                ["bash", "-c", cmd, "bash", str(SCRIPT)],
                                env=env,
                                text=True,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                            )
                        return subprocess.run(
                            ["bash", "-c", cmd, "bash", str(SCRIPT)],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )

                    # Positive no-drift preview -> apply succeeds with exactly 1 `up`.
                    docker_log.write_text("", encoding="utf-8")
                    ok_proc = _run_preview_then_apply("proj-ok")
                    self.assertEqual(ok_proc.returncode, 0, ok_proc.stdout + ok_proc.stderr)
                    up_lines = [ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln]
                    self.assertEqual(len(up_lines), 1, up_lines)
                    if mode_kind == "symlink_inside_state_dir":
                        self.assertEqual(list(state_dir.glob(".dl26-compose-*.lock")), [])
                        self.assertEqual(list(targets_dir.glob(".dl26-compose-*.lock")), [])
                    else:
                        self.assertEqual(list(outside_dir.glob(".dl26-compose-*.lock")), [])

                    # Drift cases between preview and apply must fail closed with 0 `up` calls.
                    drift_actions = (
                        ("edit_target", lambda: (base_path if mode_kind == "plain" else target_a).write_text(base_b_text, encoding="utf-8")),
                    )
                    if mode_kind != "plain":
                        drift_actions = drift_actions + (
                            ("retarget_symlink", lambda: (base_path.unlink(), base_path.symlink_to(target_b))),
                            ("break_symlink", lambda: (base_path.unlink(), base_path.symlink_to(targets_dir / "missing.yml"))),
                        )

                    for idx, (drift_name, mutate_fn) in enumerate(drift_actions):
                        # Reset target_a and base_path before each drift subcase.
                        target_a.write_text(base_a_text, encoding="utf-8")
                        if mode_kind == "plain":
                            base_path.write_text(base_a_text, encoding="utf-8")
                        else:
                            if base_path.exists() or base_path.is_symlink():
                                base_path.unlink()
                            base_path.symlink_to(target_a)
                        docker_log.write_text("", encoding="utf-8")
                        ready_f = tmp_path / f"ready-{idx}"
                        go_f = tmp_path / f"go-{idx}"
                        proj_drift = f"proj-drift-{idx}"
                        p_drift = _run_preview_then_apply(proj_drift, pause_ready=ready_f, pause_go=go_f)
                        try:
                            deadline = time.monotonic() + 15.0
                            while not ready_f.exists() and time.monotonic() < deadline:
                                if p_drift.poll() is not None:
                                    break
                                time.sleep(0.05)
                            self.assertTrue(ready_f.exists(), f"{mode_kind}/{drift_name} did not finish preview")
                            mutate_fn()
                        finally:
                            go_f.write_text("go", encoding="utf-8")
                            out_d, err_d = p_drift.communicate(timeout=20)
                        self.assertNotEqual(p_drift.returncode, 0, f"{mode_kind}/{drift_name}: {out_d}\n{err_d}")
                        self.assertIn("Base Compose file changed after preview", out_d + err_d)
                        up_drift = [ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln]
                        self.assertEqual(len(up_drift), 0, up_drift)
                        self.assertFalse((state_dir / "secrets" / proj_drift / "dlwb-override.yml").exists())

    def test_dl26_r5_preview_mid_read_toctou_refused(self):
        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:toctou-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:toctou-b")

        # (a) Fake docker swaps unlocked external base file after printing --format json -> fails closed, up x0.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            (state_dir / "secrets" / "proj-a").mkdir(mode=0o700, parents=True)
            ext_dir = tmp_path / "external"
            ext_dir.mkdir(mode=0o700)
            ext_base = ext_dir / "linux-storage-only-compose.yml"
            ext_base.write_text(base_a_text, encoding="utf-8")
            swap_src = tmp_path / "swap-b.yml"
            swap_src.write_text(base_b_text, encoding="utf-8")
            rustfs_dir = tmp_path / "rustfs-a"
            rustfs_dir.mkdir(mode=0o700)

            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
            docker_log = tmp_path / "docker.log"
            base_json_path = tmp_path / "base.json"
            (tmp_path / "bin" / "docker").write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'has_fmt=0; compose_file=""; prev=""\n'
                'for a in "$@"; do\n'
                '  if [[ "$prev" == "-f" && -z "$compose_file" ]]; then compose_file="$a"; fi\n'
                '  prev="$a"\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                'import json\n'
                f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                'doc["name"] = "mega2-linux"\n'
                'doc["services"].pop("nginx", None)\n'
                'print(json.dumps(doc))\n'
                '\'\n'
                f'  cp -f "{swap_src}" "$compose_file"\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (tmp_path / "bin" / "docker").chmod(0o700)

            proc_a = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    'export DL_PROJECT="proj-a"; '
                    f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                    f'prepare_deployment "{ext_base}"; '
                    f'PROJECT="proj-a"; AUTHORITY_ROOT="{state_dir}/secrets/proj-a"; '
                    'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rustfs_dir}"; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                    'export TMP_DIR; apply_stack',
                    "bash",
                    str(SCRIPT),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(proc_a.returncode, 0, proc_a.stdout + proc_a.stderr)
            self.assertIn("Base Compose file changed during preview", proc_a.stdout + proc_a.stderr)
            up_a = [ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln]
            self.assertEqual(len(up_a), 0, up_a)

        # (b) Swapping base between platform_of_file and load_rendered_config -> fails closed, up x0.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            (state_dir / "secrets" / "proj-b").mkdir(mode=0o700, parents=True)
            ext_base = tmp_path / "linux-storage-only-compose.yml"
            ext_base.write_text(base_a_text, encoding="utf-8")
            swap_src = tmp_path / "swap-b.yml"
            swap_src.write_text(base_b_text, encoding="utf-8")
            rustfs_dir = tmp_path / "rustfs-b"
            rustfs_dir.mkdir(mode=0o700)

            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
            docker_log = tmp_path / "docker.log"
            base_json_path = tmp_path / "base.json"
            (tmp_path / "bin" / "docker").write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'has_fmt=0\n'
                'for a in "$@"; do [[ "$a" == "--format" ]] && has_fmt=1; done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                'import json\n'
                f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                'doc["name"] = "mega2-linux"\n'
                'doc["services"].pop("nginx", None)\n'
                'print(json.dumps(doc))\n'
                '\'\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (tmp_path / "bin" / "docker").chmod(0o700)

            proc_b = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    '_orig_cedar=$(declare -f cedar_is_off); '
                    'eval "_real_${_orig_cedar}"; '
                    f'cedar_is_off() {{ _real_cedar_is_off "$@" && cp -f "{swap_src}" "$1"; }}; '
                    'export DL_PROJECT="proj-b"; '
                    f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                    f'prepare_deployment "{ext_base}"; '
                    f'PROJECT="proj-b"; AUTHORITY_ROOT="{state_dir}/secrets/proj-b"; '
                    'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rustfs_dir}"; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                    'export TMP_DIR; apply_stack',
                    "bash",
                    str(SCRIPT),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(proc_b.returncode, 0, proc_b.stdout + proc_b.stderr)
            self.assertIn("Base Compose file changed during preview", proc_b.stdout + proc_b.stderr)
            up_b = [ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln]
            self.assertEqual(len(up_b), 0, up_b)

        # (c) Managed STATE_DIR base takes shared lock (create=1) across docker compose config & source_name_of_file
        #     during live preview (never during DRY_RUN/PRINT_CONFIG), and fails closed if writer holds exclusive lock.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            shared_base = state_dir / "linux-storage-only-compose.yml"
            shared_base.write_text(base_a_text, encoding="utf-8")

            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
            base_json_path = tmp_path / "base.json"
            (tmp_path / "bin" / "docker").write_text(
                "#!/usr/bin/env bash\n"
                'has_fmt=0\n'
                'for a in "$@"; do [[ "$a" == "--format" ]] && has_fmt=1; done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                'import json\n'
                f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                'doc["name"] = "mega2-linux"\n'
                'doc["services"].pop("nginx", None)\n'
                'print(json.dumps(doc))\n'
                '\'\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (tmp_path / "bin" / "docker").chmod(0o700)

            # Dry-run and print-config must never create the lock file.
            for ro_flag in ("DL45_DRY_RUN=1", "DRY_RUN=1", "PRINT_CONFIG=1"):
                proc_ro = subprocess.run(
                    [
                        "bash",
                        "-c",
                        f'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                        f'tui_init; {ro_flag}; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                        f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{state_dir}"; COMPOSE_FILE="{shared_base}"; '
                        'load_rendered_config',
                        "bash",
                        str(SCRIPT),
                    ],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc_ro.returncode, 0, proc_ro.stdout + proc_ro.stderr)
                self.assertEqual(list(state_dir.glob(".dl26-compose-*.lock")), [], ro_flag)

            # Live preview creates shared lock (create=1) and holds it across source_name_of_file.
            probe_out = tmp_path / "writer-probe-during-source-name"
            proc_live = subprocess.run(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'tui_init; _orig_sn=$(declare -f source_name_of_file); eval "_real_${_orig_sn}"; '
                    'source_name_of_file() { '
                    f'  if bash -c \'source "$1"; dl26_acquire_compose_base_lock "$2" exclusive 1\' bash "{SCRIPT}" "$1" 2>/dev/null; then '
                    f'    printf "UNLOCKED\\n" > "{probe_out}"; '
                    '  else '
                    f'    printf "SHARED_LOCK_HELD\\n" > "{probe_out}"; '
                    '  fi; '
                    '  _real_source_name_of_file "$@"; '
                    '}; '
                    f'STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                    f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{state_dir}"; COMPOSE_FILE="{shared_base}"; '
                    'load_rendered_config',
                    "bash",
                    str(SCRIPT),
                ],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc_live.returncode, 0, proc_live.stdout + proc_live.stderr)
            self.assertNotEqual(list(state_dir.glob(".dl26-compose-*.lock")), [])
            self.assertEqual(probe_out.read_text(encoding="utf-8").strip(), "SHARED_LOCK_HELD")

            # Live preview fails closed when writer holds exclusive lock.
            w_ready = tmp_path / "w-ready"
            w_go = tmp_path / "w-go"
            p_writer = subprocess.Popen(
                [
                    "bash",
                    "-c",
                    'set -euo pipefail; source "$1"; '
                    f'dl26_acquire_compose_base_lock "{shared_base}" exclusive 1; '
                    f': > "{w_ready}"; '
                    f'while [[ ! -f "{w_go}" ]]; do sleep 0.05; done; '
                    'dl26_release_compose_base_lock',
                    "bash",
                    str(SCRIPT),
                ],
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 10.0
                while not w_ready.exists() and time.monotonic() < deadline:
                    if p_writer.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(w_ready.exists())
                proc_blocked = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                        f'tui_init; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                        f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{state_dir}"; COMPOSE_FILE="{shared_base}"; '
                        'load_rendered_config',
                        "bash",
                        str(SCRIPT),
                    ],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(proc_blocked.returncode, 0)
                self.assertIn("locked", (proc_blocked.stdout + proc_blocked.stderr).lower())
            finally:
                w_go.write_text("go", encoding="utf-8")
                out_w, err_w = p_writer.communicate(timeout=10)
            self.assertEqual(p_writer.returncode, 0, out_w + err_w)

    def test_dl26_r5_publish_marker_validation_and_id_failure(self):
        valid_id = "1:2:10:" + ("a" * 64)
        malformed_markers = (
            ("wrong_line_count_1", f"prior={valid_id}\n"),
            ("wrong_line_count_3", f"prior=ABSENT\nstaged={valid_id}\nextra=1\n"),
            ("missing_trailing_newline", f"prior=ABSENT\nstaged={valid_id}"),
            ("duplicate_prior", f"prior=ABSENT\nprior={valid_id}\n"),
            ("duplicate_staged", f"staged={valid_id}\nstaged={valid_id}\n"),
            ("unknown_key", f"other=ABSENT\nstaged={valid_id}\n"),
            ("invalid_prior_id_regex", f"prior=BAD_ID\nstaged={valid_id}\n"),
            ("invalid_staged_absent", "prior=ABSENT\nstaged=ABSENT\n"),
            ("invalid_staged_hex", "prior=ABSENT\nstaged=1:2:10:nothex\n"),
        )
        for case_name, marker_payload in malformed_markers:
            with self.subTest(case_name=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    auth = state_dir / "secrets" / "pcheck"
                    auth.mkdir(mode=0o700, parents=True)
                    final_compose = state_dir / "linux-storage-only-compose.yml"
                    final_compose.write_bytes(b"PRIOR_BYTES\n")
                    env_h = dict(os.environ, TMPDIR=str(tmp_path), HOME=str(tmp_path), NO_COLOR="1")
                    marker_b64 = base64.b64encode(marker_payload.encode("utf-8")).decode("ascii")
                    proc = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; '
                            f'STATE_DIR="{state_dir}"; GATEWAY_DIR="{auth}"; OVERRIDE_FILE="{auth}/deploy-local.compose.yml"; '
                            f'DOWNLOADED_COMPOSE=1; FINAL_COMPOSE_FILE="{final_compose}"; '
                            'dl26_snapshot_published_overrides; '
                            f'printf "PUBLISHED_LIVE\\n" > "{final_compose}"; '
                            f'PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'import base64, sys; open(sys.argv[1], "wb").write(base64.b64decode(sys.argv[2]))\' '
                            f'"${{TMP_DIR}}/dl26-override-snap/final-compose.published" "{marker_b64}"; '
                            'DL26_FINAL_COMPOSE_PUBLISHED=1; '
                            'dl26_restore_published_overrides',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env_h,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0, f"{case_name}: {proc.stdout}\n{proc.stderr}")
                    self.assertIn("invalid publication marker", proc.stderr)
                    self.assertIn("rollback incomplete", proc.stderr)
                    self.assertEqual(final_compose.read_bytes(), b"PUBLISHED_LIVE\n")
                    backups = list(auth.glob("dl26-rollback-backup.*"))
                    self.assertEqual(len(backups), 1, proc.stderr)

        # dl26_file_identity failure in load_rendered_config must fail closed and release lock if held.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            shared_base = state_dir / "linux-storage-only-compose.yml"
            shared_base.write_text((STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8"), encoding="utf-8")
            broken_link = state_dir / "broken-compose.yml"
            broken_link.symlink_to(tmp_path / "nonexistent.yml")

            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
            for fail_kind, target_path, extra_fn in (
                ("identity_fn_fails", shared_base, "dl26_file_identity() { return 1; }; "),
                ("broken_symlink", broken_link, ""),
            ):
                with self.subTest(fail_kind=fail_kind):
                    proc_fail = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; tui_init; '
                            f'{extra_fn}'
                            f'STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                            f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{state_dir}"; COMPOSE_FILE="{target_path}"; '
                            'load_rendered_config',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc_fail.returncode, 0)
                    self.assertIn("Could not read Compose file identity", proc_fail.stdout + proc_fail.stderr)
                    # Verify shared lock was released on failure so exclusive lock succeeds.
                    proc_rel = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; '
                            f'dl26_acquire_compose_base_lock "{target_path}" exclusive 1 && dl26_release_compose_base_lock',
                            "bash",
                            str(SCRIPT),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc_rel.returncode, 0, proc_rel.stdout + proc_rel.stderr)

    def test_dl26_r6_symlink_alias_writer_reader_contention(self):
        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r6-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r6-b")

        for alias_kind in ("inside_state_dir", "outside_state_dir", "external_with_preexisting_lock"):
            with self.subTest(alias_kind=alias_kind):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    reader_state_dir = (
                        tmp_path / "reader-state" if alias_kind == "external_with_preexisting_lock" else state_dir
                    )
                    reader_state_dir.mkdir(mode=0o700, exist_ok=True)
                    outside_dir = tmp_path / "outside"
                    outside_dir.mkdir(mode=0o700)
                    for proj in ("proj-writer", "proj-writer2"):
                        (state_dir / "secrets" / proj).mkdir(mode=0o700, parents=True)
                    for proj in ("proj-reader", "proj-reader-direct"):
                        (reader_state_dir / "secrets" / proj).mkdir(mode=0o700, parents=True)

                    target = state_dir / "linux-storage-only-compose.yml"
                    target.write_text(base_a_text, encoding="utf-8")
                    writer_src = tmp_path / "writer-b.yml"
                    writer_src.write_text(base_b_text, encoding="utf-8")
                    alias_dir = state_dir if alias_kind == "inside_state_dir" else outside_dir
                    alias_path = alias_dir / "alias.yml"
                    alias_path.symlink_to(target)

                    env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
                    if alias_kind == "external_with_preexisting_lock":
                        # Pre-seed the sibling lock beside target in state_dir so the external reader
                        # exercises the create=0 existing-lock branch on the resolved target.
                        pre_lock = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; '
                                f'dl26_acquire_compose_base_lock "{target}" exclusive 1 && dl26_release_compose_base_lock',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(pre_lock.returncode, 0, pre_lock.stdout + pre_lock.stderr)
                        self.assertEqual(len(list(state_dir.glob(".dl26-compose-*.lock"))), 1)
                    docker_log = tmp_path / "docker.log"
                    pause_file = tmp_path / "pause-proj"
                    pause_ready = tmp_path / "pause-ready"
                    pause_go = tmp_path / "pause-go"
                    base_json_path = tmp_path / "base.json"
                    (tmp_path / "bin" / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                        'proj="mega2-linux"; has_fmt=0; has_labels=0; compose_file=""; prev=""\n'
                        'for a in "$@"; do\n'
                        '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                        '  if [[ "$prev" == "-f" && -z "$compose_file" ]]; then compose_file="$a"; fi\n'
                        '  prev="$a"\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                        'import json, re, sys\n'
                        f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                        'proj, has_labels, cfile = sys.argv[1], sys.argv[2], sys.argv[3]\n'
                        'doc["name"] = "mega2-linux"\n'
                        'if proj == "mega2-linux":\n'
                        '    doc["services"].pop("nginx", None)\n'
                        'if cfile:\n'
                        '    txt = open(cfile, encoding="utf-8").read()\n'
                        '    m = re.search(r"reg\\.example/redis:[A-Za-z0-9_.-]+", txt)\n'
                        '    if m:\n'
                        '        doc["services"]["redis"]["image"] = m.group(0)\n'
                        'if has_labels == "1":\n'
                        f'    sdir = "{reader_state_dir}" if proj.startswith("proj-reader") else "{state_dir}"\n'
                        '    lbl = {"com.mega2.project": proj, "com.mega2.authority_root": f"{sdir}/secrets/{proj}"}\n'
                        '    for sec in ("services", "networks", "volumes"):\n'
                        '        for k, v in doc.get(sec, {}).items():\n'
                        '            v.setdefault("labels", {}).update(lbl)\n'
                        'print(json.dumps(doc))\n'
                        '\' "$proj" "$has_labels" "$compose_file"\n'
                        '  exit 0\n'
                        'fi\n'
                        f'if [[ -f "{pause_file}" && "$*" == *" up -d "* && "$proj" == "$(cat "{pause_file}")" ]]; then\n'
                        f'  : > "{pause_ready}"\n'
                        f'  while [[ ! -f "{pause_go}" ]]; do sleep 0.05; done\n'
                        'fi\n'
                        'exit 0\n',
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "docker").chmod(0o700)

                    def _writer_cmd(proj_name, src_file):
                        rdir = tmp_path / f"rustfs-{proj_name}"
                        rdir.mkdir(mode=0o700, exist_ok=True)
                        return (
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT="{proj_name}"; '
                            f'DEPLOY_DIR="{state_dir}"; STATE_DIR="{state_dir}"; '
                            f'AUTHORITY_ROOT="{state_dir}/secrets/{proj_name}"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'DOWNLOADED_COMPOSE=1; '
                            f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{src_file}"; '
                            f'FINAL_COMPOSE_FILE="{target}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                            f'cp "{base_json_path}" "$TMP_DIR/config.json"; export TMP_DIR; apply_stack'
                        )

                    def _reader_cmd(proj_name, with_preview=True, run_apply=True):
                        rdir = tmp_path / f"rustfs-{proj_name}"
                        rdir.mkdir(mode=0o700, exist_ok=True)
                        parts = [
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; ',
                            'exec 4>&2; tui_init; ',
                            f'export DL_PROJECT="{proj_name}"; ',
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{reader_state_dir}"; DEPLOY_DIR="{reader_state_dir}"; ',
                        ]
                        if with_preview:
                            parts.append(f'prepare_deployment "{alias_path}"; ')
                        else:
                            parts.extend([
                                f'MODE=storage; DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{alias_dir}"; COMPOSE_FILE="{alias_path}"; ',
                                'FINAL_COMPOSE_FILE="$COMPOSE_FILE"; DISPLAY_COMPOSE_FILE="$COMPOSE_FILE"; ',
                                f'cp "{base_json_path}" "$TMP_DIR/config.json"; ',
                            ])
                        parts.extend([
                            f'PROJECT="{proj_name}"; AUTHORITY_ROOT="{reader_state_dir}/secrets/{proj_name}"; ',
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; ',
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; ',
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; ',
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; ',
                            'SSH_ENABLED=false; PORT_SSH=""; ',
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; ',
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; ',
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; ',
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; ',
                            'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; export TMP_DIR; ',
                        ])
                        if run_apply:
                            parts.append('apply_stack')
                        return "".join(parts)

                    # 1) Writer-first: exclusive lock held on regular target blocks BOTH alias preview and alias apply.
                    pause_file.write_text("proj-writer", encoding="utf-8")
                    p_writer = subprocess.Popen(
                        ["bash", "-c", _writer_cmd("proj-writer", writer_src), "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    try:
                        deadline = time.monotonic() + 20.0
                        while not pause_ready.exists() and time.monotonic() < deadline:
                            if p_writer.poll() is not None:
                                break
                            time.sleep(0.05)
                        self.assertTrue(pause_ready.exists(), "writer did not reach up -d")

                        docker_log.write_text("", encoding="utf-8")
                        p_prev_blocked = subprocess.run(
                            ["bash", "-c", _reader_cmd("proj-reader", with_preview=True, run_apply=False), "bash", str(SCRIPT)],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(p_prev_blocked.returncode, 0)
                        self.assertIn("locked", (p_prev_blocked.stdout + p_prev_blocked.stderr).lower())

                        p_apply_blocked = subprocess.run(
                            ["bash", "-c", _reader_cmd("proj-reader-direct", with_preview=False, run_apply=True), "bash", str(SCRIPT)],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(p_apply_blocked.returncode, 0)
                        self.assertIn("locked", (p_apply_blocked.stdout + p_apply_blocked.stderr).lower())
                        self.assertEqual([ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln], [])
                        for fn in ("dlwb-override.yml", "scope-labels.yml", "deploy-local.compose.yml"):
                            self.assertFalse((reader_state_dir / "secrets" / "proj-reader-direct" / fn).exists(), fn)
                    finally:
                        pause_go.write_text("go", encoding="utf-8")
                        out_w, err_w = p_writer.communicate(timeout=30)
                    self.assertEqual(p_writer.returncode, 0, out_w + err_w)
                    self.assertEqual(target.read_text(encoding="utf-8"), base_b_text)

                    # Retry reader via alias after writer releases -> succeeds, preserves --project-directory, reads real target.
                    docker_log.write_text("", encoding="utf-8")
                    p_retry_reader = subprocess.run(
                        ["bash", "-c", _reader_cmd("proj-reader", with_preview=True, run_apply=True), "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(p_retry_reader.returncode, 0, p_retry_reader.stdout + p_retry_reader.stderr)
                    log_lines = docker_log.read_text(encoding="utf-8").splitlines()
                    up_lines = [ln for ln in log_lines if " up " in ln]
                    self.assertEqual(len(up_lines), 1, up_lines)
                    compose_lines = [ln for ln in log_lines if "compose --project-directory " in ln]
                    self.assertNotEqual(compose_lines, [])
                    reader_override = reader_state_dir / "secrets" / "proj-reader" / "deploy-local.compose.yml"
                    config_lines = [ln for ln in compose_lines if " config " in ln]
                    post_publish_lines = [ln for ln in compose_lines if " config " not in ln]
                    self.assertGreaterEqual(len(config_lines), 1, compose_lines)
                    self.assertGreaterEqual(len(post_publish_lines), 1, compose_lines)
                    for cln in compose_lines:
                        self.assertIn(f"--project-directory {alias_dir} ", cln)
                        self.assertNotIn(f"-f {alias_path}", cln)
                    for cln in config_lines:
                        self.assertIn(f"-f {target}", cln)
                    for cln in post_publish_lines:
                        self.assertIn(f"-f {reader_override}", cln)
                    if alias_kind in ("outside_state_dir", "external_with_preexisting_lock"):
                        self.assertEqual(list(outside_dir.glob(".dl26-compose-*.lock")), [])
                    if alias_kind == "external_with_preexisting_lock":
                        self.assertEqual(list(reader_state_dir.glob(".dl26-compose-*.lock")), [])
                    self.assertEqual(len(list(state_dir.glob(".dl26-compose-*.lock"))), 1)

                    # 2) Reader-first: shared lock held via alias blocks writer exclusive lock, then retry succeeds after release.
                    pause_ready.unlink()
                    pause_go.unlink()
                    pause_file.write_text("proj-reader", encoding="utf-8")
                    p_reader_hold = subprocess.Popen(
                        ["bash", "-c", _reader_cmd("proj-reader", with_preview=True, run_apply=True), "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    try:
                        deadline = time.monotonic() + 20.0
                        while not pause_ready.exists() and time.monotonic() < deadline:
                            if p_reader_hold.poll() is not None:
                                break
                            time.sleep(0.05)
                        self.assertTrue(pause_ready.exists(), "reader did not reach up -d")

                        writer_src_a = tmp_path / "writer-a.yml"
                        writer_src_a.write_text(base_a_text, encoding="utf-8")
                        p_writer_blocked = subprocess.run(
                            ["bash", "-c", _writer_cmd("proj-writer2", writer_src_a), "bash", str(SCRIPT)],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(p_writer_blocked.returncode, 0)
                        self.assertIn("locked", (p_writer_blocked.stdout + p_writer_blocked.stderr).lower())
                        self.assertEqual(target.read_text(encoding="utf-8"), base_b_text)
                    finally:
                        pause_go.write_text("go", encoding="utf-8")
                        out_r, err_r = p_reader_hold.communicate(timeout=30)
                    self.assertEqual(p_reader_hold.returncode, 0, out_r + err_r)

                    p_writer_retry = subprocess.run(
                        ["bash", "-c", _writer_cmd("proj-writer2", tmp_path / "writer-a.yml"), "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(p_writer_retry.returncode, 0, p_writer_retry.stdout + p_writer_retry.stderr)
                    self.assertEqual(target.read_text(encoding="utf-8"), base_a_text)

    def test_dl26_r6_symlink_drift_under_lock_and_project_directory_preserved(self):
        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r6-drift-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r6-drift-b")

        for alias_kind in ("inside_state_dir", "outside_state_dir"):
            with self.subTest(alias_kind=alias_kind):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    outside_dir = tmp_path / "outside"
                    outside_dir.mkdir(mode=0o700)
                    (state_dir / "secrets" / "proj-d").mkdir(mode=0o700, parents=True)

                    target_a = state_dir / "linux-storage-only-compose.yml"
                    target_b = state_dir / "target-b.yml"
                    target_same = state_dir / "target-same.yml"
                    target_a.write_text(base_a_text, encoding="utf-8")
                    target_b.write_text(base_b_text, encoding="utf-8")
                    target_same.write_text(base_a_text, encoding="utf-8")

                    alias_dir = state_dir if alias_kind == "inside_state_dir" else outside_dir
                    alias_path = alias_dir / "alias.yml"

                    env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
                    docker_log = tmp_path / "docker.log"
                    retarget_on_fmt = tmp_path / "retarget-on-fmt"
                    base_json_path = tmp_path / "base.json"
                    (tmp_path / "bin" / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                        'proj="mega2-linux"; has_fmt=0; has_labels=0; compose_file=""; prev=""\n'
                        'for a in "$@"; do\n'
                        '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                        '  if [[ "$prev" == "-f" && -z "$compose_file" ]]; then compose_file="$a"; fi\n'
                        '  prev="$a"\n'
                        '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                        '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                        'done\n'
                        'if [[ "$has_fmt" == 1 ]]; then\n'
                        '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                        'import json, sys\n'
                        f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                        'proj, has_labels = sys.argv[1], sys.argv[2]\n'
                        'doc["name"] = "mega2-linux"\n'
                        'if proj == "mega2-linux":\n'
                        '    doc["services"].pop("nginx", None)\n'
                        'if has_labels == "1":\n'
                        f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_dir}/secrets/{{proj}}"}}\n'
                        '    for sec in ("services", "networks", "volumes"):\n'
                        '        for k, v in doc.get(sec, {}).items():\n'
                        '            v.setdefault("labels", {}).update(lbl)\n'
                        'print(json.dumps(doc))\n'
                        '\' "$proj" "$has_labels"\n'
                        f'  if [[ -f "{retarget_on_fmt}" ]]; then\n'
                        f'    ln -sfn "{target_b}" "{alias_path}"\n'
                        '  fi\n'
                        '  exit 0\n'
                        'fi\n'
                        'exit 0\n',
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "docker").chmod(0o700)

                    # 1) Preview drift right after lock acquisition AND during docker compose --format json -> refused & lock released.
                    for drift_stage in ("during_lock_acquire", "during_compose_config"):
                        if alias_path.exists() or alias_path.is_symlink():
                            alias_path.unlink()
                        alias_path.symlink_to(target_a)
                        if retarget_on_fmt.exists():
                            retarget_on_fmt.unlink()
                        hook = ""
                        if drift_stage == "during_lock_acquire":
                            hook = (
                                '_orig_acq=$(declare -f dl26_acquire_compose_base_lock); eval "_real_${_orig_acq}"; '
                                f'dl26_acquire_compose_base_lock() {{ _real_dl26_acquire_compose_base_lock "$@" && ln -sfn "{target_b}" "{alias_path}"; }}; '
                            )
                        else:
                            retarget_on_fmt.write_text("1", encoding="utf-8")

                        proc_p = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; tui_init; '
                                f'{hook}'
                                f'STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                                f'DOWNLOADED_COMPOSE=0; COMPOSE_DIR="{alias_dir}"; COMPOSE_FILE="{alias_path}"; '
                                'load_rendered_config',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc_p.returncode, 0, f"{drift_stage}: {proc_p.stdout}\n{proc_p.stderr}")
                        self.assertIn("Base Compose file changed during preview", proc_p.stdout + proc_p.stderr)
                        proc_rel = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; '
                                f'dl26_acquire_compose_base_lock "{target_a}" exclusive 1 && dl26_release_compose_base_lock',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(proc_rel.returncode, 0, proc_rel.stdout + proc_rel.stderr)

                    # 2) Apply drift: retargeting during lock acquire AND retargeting to identical-content file after preview.
                    if retarget_on_fmt.exists():
                        retarget_on_fmt.unlink()
                    for apply_drift_kind, new_tgt, hook_acq in (
                        ("during_apply_lock", target_b, True),
                        ("retargeted_identical_content_after_preview", target_same, False),
                    ):
                        if alias_path.exists() or alias_path.is_symlink():
                            alias_path.unlink()
                        alias_path.symlink_to(target_a)
                        docker_log.write_text("", encoding="utf-8")
                        rdir = tmp_path / f"rustfs-{apply_drift_kind}"
                        rdir.mkdir(mode=0o700, exist_ok=True)
                        post_preview = ""
                        if hook_acq:
                            post_preview = (
                                '_orig_acq=$(declare -f dl26_acquire_compose_base_lock); eval "_real_${_orig_acq}"; '
                                f'dl26_acquire_compose_base_lock() {{ _real_dl26_acquire_compose_base_lock "$@" && ln -sfn "{new_tgt}" "{alias_path}"; }}; '
                            )
                        else:
                            post_preview = f'ln -sfn "{new_tgt}" "{alias_path}"; '

                        proc_a = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                                'exec 4>&2; tui_init; '
                                'export DL_PROJECT="proj-d"; '
                                f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                                f'prepare_deployment "{alias_path}"; '
                                'PROJECT="proj-d"; '
                                f'AUTHORITY_ROOT="{state_dir}/secrets/proj-d"; '
                                'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                                'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                                'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                                'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                                'SSH_ENABLED=false; PORT_SSH=""; '
                                'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                                'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                                f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                                'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                                'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                                + post_preview
                                + 'export TMP_DIR; apply_stack',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc_a.returncode, 0, f"{apply_drift_kind}: {proc_a.stdout}\n{proc_a.stderr}")
                        self.assertIn("Base Compose file changed after preview", proc_a.stdout + proc_a.stderr)
                        self.assertEqual([ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln], [])
                        self.assertFalse((state_dir / "secrets" / "proj-d" / "dlwb-override.yml").exists())
                        self.assertFalse((state_dir / "secrets" / "proj-d" / "scope-labels.yml").exists())
                        proc_rel = subprocess.run(
                            [
                                "bash",
                                "-c",
                                'set -euo pipefail; source "$1"; '
                                f'dl26_acquire_compose_base_lock "{target_a}" exclusive 1 && dl26_release_compose_base_lock',
                                "bash",
                                str(SCRIPT),
                            ],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertEqual(proc_rel.returncode, 0, proc_rel.stdout + proc_rel.stderr)

    def test_dl26_r7_downloaded_preview_cached_apply_and_drift_refusal(self):
        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r7-dl-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r7-dl-b")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_dir = tmp_path / "state"
            state_dir.mkdir(mode=0o700)
            outside_dir = tmp_path / "outside"
            outside_dir.mkdir(mode=0o700)
            src_file = outside_dir / "linux-storage-only-compose.yml"
            src_file.write_text(base_a_text, encoding="utf-8")

            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
            docker_log = tmp_path / "docker.log"
            base_json_path = tmp_path / "base.json"
            (tmp_path / "bin" / "docker").write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'proj="mega2-linux"; has_fmt=0; has_labels=0; compose_file=""; prev=""\n'
                'for a in "$@"; do\n'
                '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                '  if [[ "$prev" == "-f" && -z "$compose_file" ]]; then compose_file="$a"; fi\n'
                '  prev="$a"\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                'import json, re, sys\n'
                f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                'proj, has_labels, cfile = sys.argv[1], sys.argv[2], sys.argv[3]\n'
                'doc["name"] = "mega2-linux"\n'
                'if proj == "mega2-linux":\n'
                '    doc["services"].pop("nginx", None)\n'
                'if cfile:\n'
                '    txt = open(cfile, encoding="utf-8").read()\n'
                '    m = re.search(r"reg\\.example/redis:[A-Za-z0-9_.-]+", txt)\n'
                '    if m:\n'
                '        doc["services"]["redis"]["image"] = m.group(0)\n'
                'if has_labels == "1":\n'
                f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_dir}/secrets/{{proj}}"}}\n'
                '    for sec in ("services", "networks", "volumes"):\n'
                '        for k, v in doc.get(sec, {}).items():\n'
                '            v.setdefault("labels", {}).update(lbl)\n'
                'print(json.dumps(doc))\n'
                '\' "$proj" "$has_labels" "$compose_file"\n'
                '  exit 0\n'
                'fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (tmp_path / "bin" / "docker").chmod(0o700)

            def _run_dl_flow(proj_name, post_preview_cmd=""):
                auth_dir = state_dir / "secrets" / proj_name
                auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                rdir = tmp_path / f"rustfs-{proj_name}"
                rdir.mkdir(mode=0o700, exist_ok=True)
                cmd = (
                    'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    f'download_compose_file() {{ cp "{src_file}" "$2"; }}; '
                    f'export DL_PROJECT="{proj_name}"; '
                    f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                    'prepare_deployment "storage-only"; '
                    f'PROJECT="{proj_name}"; AUTHORITY_ROOT="{auth_dir}"; '
                    'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                    + post_preview_cmd
                    + 'export TMP_DIR; apply_stack'
                )
                return subprocess.run(
                    ["bash", "-c", cmd, "bash", str(SCRIPT)],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )

            final_file = state_dir / "linux-storage-only-compose.yml"
            # 1) Negative cases: mutate or remove downloaded temp file after preview -> refused with 0 `up` and no publish.
            mutated_file = outside_dir / "mutated.yml"
            mutated_file.write_text(base_b_text, encoding="utf-8")
            for idx, (case_name, post_cmd) in enumerate((
                ("modify_temp", f'cp "{mutated_file}" "$COMPOSE_FILE"; '),
                ("remove_temp", 'rm -f "$COMPOSE_FILE"; '),
            )):
                docker_log.write_text("", encoding="utf-8")
                proj_bad = f"proj-dl-bad-{idx}"
                proc_bad = _run_dl_flow(proj_bad, post_preview_cmd=post_cmd)
                self.assertNotEqual(proc_bad.returncode, 0, f"{case_name}: {proc_bad.stdout}\n{proc_bad.stderr}")
                self.assertIn("Base Compose file changed after preview", proc_bad.stdout + proc_bad.stderr)
                self.assertEqual([ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln], [])
                self.assertFalse(final_file.exists(), case_name)
                self.assertFalse((state_dir / "secrets" / proj_bad / "dlwb-override.yml").exists(), case_name)

            # 2) Positive case: downloaded + preview-cached -> apply_stack succeeds, 1 `up`, final file published.
            docker_log.write_text("", encoding="utf-8")
            proc_ok = _run_dl_flow("proj-dl-ok")
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            up_lines = [ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln]
            self.assertEqual(len(up_lines), 1, up_lines)
            self.assertTrue(final_file.is_file())
            self.assertEqual(final_file.read_text(encoding="utf-8"), base_a_text)

    def test_dl26_r7_case_canonical_path_and_lock_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_canon = tmp_path / "State"
            state_canon.mkdir(mode=0o700)
            outside_canon = tmp_path / "Outside"
            outside_canon.mkdir(mode=0o700)
            target_canon = state_canon / "linux-storage-only-compose.yml"
            target_canon.write_text("name: mega2-linux\n", encoding="utf-8")

            state_upper = tmp_path / "STATE"
            is_ci_vol = False
            try:
                is_ci_vol = state_upper.exists() and os.path.samefile(state_canon, state_upper)
            except OSError:
                is_ci_vol = False

            def _run_helpers(path_arg, state_arg):
                return subprocess.run(
                    [
                        "bash",
                        "-c",
                        'set -euo pipefail; source "$1"; '
                        'STATE_DIR="$3"; '
                        'rt=""; rc_rt=0; rt=$(dl26_resolve_base_compose_target "$2") || rc_rt=$?; '
                        'lp=""; rc_lp=0; lp=$(dl26_compose_base_lock_path "${rt:-$2}") || rc_lp=$?; '
                        'rc_in=0; dl26_compose_base_in_state_dir "${rt:-$2}" || rc_in=$?; '
                        'printf "%s|%s\\n%s|%s\\n%s\\n" "$rc_rt" "$rt" "$rc_lp" "$lp" "$rc_in"',
                        "bash",
                        str(SCRIPT),
                        str(path_arg),
                        str(state_arg),
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                )

            if is_ci_vol:
                sym_alias = outside_canon / "Alias.yml"
                sym_alias.symlink_to(state_upper / "LINUX-storage-only-compose.yml")
                aliases = [
                    (target_canon, state_canon),
                    (state_upper / "LINUX-storage-only-compose.yml", state_upper),
                    (tmp_path / "state" / "Linux-Storage-Only-Compose.yml", state_canon),
                    (sym_alias, state_upper),
                ]
                resolved_set = set()
                lock_set = set()
                for p_arg, s_arg in aliases:
                    proc = _run_helpers(p_arg, s_arg)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    l1, l2, l3 = proc.stdout.strip().splitlines()
                    rc_rt, rt = l1.split("|", 1)
                    rc_lp, lp = l2.split("|", 1)
                    self.assertEqual(rc_rt, "0")
                    self.assertEqual(rc_lp, "0")
                    self.assertEqual(l3, "0")
                    self.assertEqual(rt, str(target_canon))
                    self.assertLessEqual(len(Path(lp).name), 35)
                    self.assertFalse(Path(lp).exists())
                    resolved_set.add(rt)
                    lock_set.add(lp)
                self.assertEqual(len(resolved_set), 1)
                self.assertEqual(len(lock_set), 1)

                # External file outside STATE_DIR must classify outside (rc_in=1) regardless of STATE_DIR case.
                ext_file = outside_canon / "ext.yml"
                ext_file.write_text("name: ext\n", encoding="utf-8")
                proc_ext = _run_helpers(tmp_path / "outside" / "EXT.YML", state_upper)
                self.assertEqual(proc_ext.returncode, 0, proc_ext.stderr)
                el1, el2, el3 = proc_ext.stdout.strip().splitlines()
                self.assertEqual(el1, f"0|{ext_file}")
                self.assertEqual(el3, "1")

                # Initially absent target AND absent nested STATE_DIR must share the exact same lock path and classification.
                absent_pairs = [
                    (state_upper, state_canon / "New-Base.yml", state_upper / "new-base.yml", "0"),
                    (state_upper / "AbsentDir", state_canon / "AbsentDir" / "Base.yml", state_upper / "absentdir" / "base.yml", "0"),
                    (state_upper, state_canon / "AbsentDir" / "Base.yml", state_upper / "absentdir" / "base.yml", "1"),
                ]
                for s_dir, p_a, p_b, exp_in in absent_pairs:
                    proc_ab = subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; '
                            'STATE_DIR="$2"; '
                            'la=$(dl26_compose_base_lock_path "$3"); '
                            'lb=$(dl26_compose_base_lock_path "$4"); '
                            'ia=0; dl26_compose_base_in_state_dir "$3" || ia=$?; '
                            'ib=0; dl26_compose_base_in_state_dir "$4" || ib=$?; '
                            'printf "%s\\n%s\\n%s\\n%s\\n" "$la" "$lb" "$ia" "$ib"',
                            "bash",
                            str(SCRIPT),
                            str(s_dir),
                            str(p_a),
                            str(p_b),
                        ],
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc_ab.returncode, 0, proc_ab.stderr)
                    la, lb, ia, ib = proc_ab.stdout.strip().splitlines()
                    self.assertEqual(la, lb)
                    self.assertEqual((ia, ib), (exp_in, exp_in))
                    self.assertFalse(Path(la).exists())

                # Case-only rename keeps identical lock path while updating canonical resolved path.
                before_lock = next(iter(lock_set))
                renamed_target = state_canon / "LINUX-Storage-Only-Compose.yml"
                os.rename(target_canon, renamed_target)
                proc_ren = _run_helpers(state_upper / "linux-storage-only-compose.yml", state_upper)
                self.assertEqual(proc_ren.returncode, 0, proc_ren.stderr)
                rl1, rl2, rl3 = proc_ren.stdout.strip().splitlines()
                self.assertEqual(rl1, f"0|{renamed_target}")
                self.assertEqual(rl2, f"0|{before_lock}")
                self.assertEqual(rl3, "0")

            # Deterministic fallback verification: simulate missing F_GETPATH on existing & case-sensitive behavior.
            wizard_src = (STAGE / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
            m_tool = re.search(r'_dl26_path_tool\(\) \{.*?python3 -I -B -c \'(.*?)\' "\$mode" "\$@"', wizard_src, re.S)
            self.assertIsNotNone(m_tool)
            tool_py = m_tool.group(1)
            # Test directory-entry fallback without F_GETPATH on current FS, and verify distinct keys when case-sensitive.
            probe_out = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    "import fcntl, hashlib, os, stat, sys\n"
                    "if hasattr(fcntl, 'F_GETPATH'): delattr(fcntl, 'F_GETPATH')\n"
                    "ns = {'__name__': '__main__'}\n"
                    "code = compile(sys.argv[1], '_dl26_path_tool', 'exec')\n"
                    "def _call(*args):\n"
                    "    sys.argv = ['_dl26_path_tool', *args]\n"
                    "    exec(code, ns)\n"
                    "try:\n"
                    "    _call('resolve-target', sys.argv[2])\n"
                    "except SystemExit:\n"
                    "    pass\n",
                    tool_py,
                    str(state_upper / "linux-storage-only-compose.yml") if is_ci_vol else str(target_canon),
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(probe_out.returncode, 0, probe_out.stderr)
            if is_ci_vol:
                self.assertEqual(probe_out.stdout.strip(), str(state_canon / "LINUX-Storage-Only-Compose.yml"))
            else:
                self.assertEqual(probe_out.stdout.strip(), str(target_canon))

    def test_dl26_r7_case_variant_alias_writer_reader_contention(self):
        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r7-case-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r7-case-b")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_canon = tmp_path / "State"
            state_canon.mkdir(mode=0o700)
            state_upper = tmp_path / "STATE"
            is_ci_vol = False
            try:
                is_ci_vol = state_upper.exists() and os.path.samefile(state_canon, state_upper)
            except OSError:
                is_ci_vol = False

            if not is_ci_vol:
                # Case-sensitive volume: distinct-case files must NOT collide on the same lock.
                f_upper = state_canon / "Foo.yml"
                f_lower = state_canon / "foo.yml"
                f_upper.write_text(base_a_text, encoding="utf-8")
                f_lower.write_text(base_b_text, encoding="utf-8")
                proc_cs = subprocess.run(
                    [
                        "bash",
                        "-c",
                        'set -euo pipefail; source "$1"; '
                        'dl26_acquire_compose_base_lock "$2" exclusive 1; '
                        'dl26_acquire_compose_base_lock "$3" exclusive 1; '
                        'printf "OK\\n"',
                        "bash",
                        str(SCRIPT),
                        str(f_upper),
                        str(f_lower),
                    ],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc_cs.returncode, 0, proc_cs.stderr)
                self.assertEqual(proc_cs.stdout.strip(), "OK")
                return

            for proj in ("proj-w1", "proj-w2", "proj-w3", "proj-r1", "proj-r2"):
                (state_canon / "secrets" / proj).mkdir(mode=0o700, parents=True)

            target_canon = state_canon / "linux-storage-only-compose.yml"
            target_upper_alias = state_upper / "LINUX-storage-only-compose.yml"
            writer_src_a = tmp_path / "writer-a.yml"
            writer_src_b = tmp_path / "writer-b.yml"
            writer_src_a.write_text(base_a_text, encoding="utf-8")
            writer_src_b.write_text(base_b_text, encoding="utf-8")

            env = self._apply_stack_storage_fixture(tmp_path, extra_env={"MEGA2_DEPLOY_PULL_POLICY": "never"})
            docker_log = tmp_path / "docker.log"
            pause_file = tmp_path / "pause-proj"
            pause_ready = tmp_path / "pause-ready"
            pause_go = tmp_path / "pause-go"
            base_json_path = tmp_path / "base.json"
            (tmp_path / "bin" / "docker").write_text(
                "#!/usr/bin/env bash\n"
                f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                'proj="mega2-linux"; has_fmt=0; has_labels=0; compose_file=""; prev=""\n'
                'for a in "$@"; do\n'
                '  if [[ "$prev" == "-p" ]]; then proj="$a"; fi\n'
                '  if [[ "$prev" == "-f" && -z "$compose_file" ]]; then compose_file="$a"; fi\n'
                '  prev="$a"\n'
                '  [[ "$a" == "--format" ]] && has_fmt=1\n'
                '  [[ "$a" == *scope-labels.yml || "$a" == *dl06-labels.yml ]] && has_labels=1\n'
                'done\n'
                'if [[ "$has_fmt" == 1 ]]; then\n'
                '  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c \'\n'
                'import json, re, sys\n'
                f'doc = json.load(open("{base_json_path}", encoding="utf-8"))\n'
                'proj, has_labels, cfile = sys.argv[1], sys.argv[2], sys.argv[3]\n'
                'doc["name"] = "mega2-linux"\n'
                'if proj == "mega2-linux":\n'
                '    doc["services"].pop("nginx", None)\n'
                'if cfile:\n'
                '    txt = open(cfile, encoding="utf-8").read()\n'
                '    m = re.search(r"reg\\.example/redis:[A-Za-z0-9_.-]+", txt)\n'
                '    if m:\n'
                '        doc["services"]["redis"]["image"] = m.group(0)\n'
                'if has_labels == "1":\n'
                f'    lbl = {{"com.mega2.project": proj, "com.mega2.authority_root": f"{state_canon}/secrets/{{proj}}"}}\n'
                '    for sec in ("services", "networks", "volumes"):\n'
                '        for k, v in doc.get(sec, {}).items():\n'
                '            v.setdefault("labels", {}).update(lbl)\n'
                'print(json.dumps(doc))\n'
                '\' "$proj" "$has_labels" "$compose_file"\n'
                '  exit 0\n'
                'fi\n'
                f'if [[ -f "{pause_file}" && "$*" == *" up -d "* && "$proj" == "$(cat "{pause_file}")" ]]; then\n'
                f'  : > "{pause_ready}"\n'
                f'  while [[ ! -f "{pause_go}" ]]; do sleep 0.05; done\n'
                'fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            (tmp_path / "bin" / "docker").chmod(0o700)

            def _writer_cmd(proj_name, src_file, state_spelling, final_spelling):
                rdir = tmp_path / f"rustfs-{proj_name}"
                rdir.mkdir(mode=0o700, exist_ok=True)
                return (
                    'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; MODE=storage; PROJECT="{proj_name}"; '
                    f'DEPLOY_DIR="{state_spelling}"; STATE_DIR="{state_spelling}"; '
                    f'AUTHORITY_ROOT="{state_canon}/secrets/{proj_name}"; '
                    'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'DOWNLOADED_COMPOSE=1; '
                    f'COMPOSE_DIR="{tmp_path}"; COMPOSE_FILE="{src_file}"; '
                    f'FINAL_COMPOSE_FILE="{final_spelling}"; DISPLAY_COMPOSE_FILE="$FINAL_COMPOSE_FILE"; '
                    'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; '
                    f'cp "{base_json_path}" "$TMP_DIR/config.json"; export TMP_DIR; apply_stack'
                )

            def _reader_cmd(proj_name, state_spelling, input_spelling):
                rdir = tmp_path / f"rustfs-{proj_name}"
                rdir.mkdir(mode=0o700, exist_ok=True)
                return (
                    'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                    'exec 4>&2; tui_init; '
                    f'export DL_PROJECT="{proj_name}"; '
                    f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_spelling}"; DEPLOY_DIR="{state_spelling}"; '
                    f'prepare_deployment "{input_spelling}"; '
                    f'PROJECT="{proj_name}"; AUTHORITY_ROOT="{state_canon}/secrets/{proj_name}"; '
                    'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                    'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                    'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                    'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                    'SSH_ENABLED=false; PORT_SSH=""; '
                    'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                    'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                    f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                    'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                    'IMAGE_MEGA2=genedna/mega2:latest; DEPLOY_PULL_POLICY=never; export TMP_DIR; apply_stack'
                )

            # 1) Writer-first when destination is initially ABSENT:
            #    Writer A (lowercase target) blocks BOTH case-variant Writer B AND case-variant Reader.
            pause_file.write_text("proj-w1", encoding="utf-8")
            p_w1 = subprocess.Popen(
                ["bash", "-c", _writer_cmd("proj-w1", writer_src_a, state_canon, target_canon), "bash", str(SCRIPT)],
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                deadline = time.monotonic() + 20.0
                while not pause_ready.exists() and time.monotonic() < deadline:
                    if p_w1.poll() is not None:
                        break
                    time.sleep(0.05)
                self.assertTrue(pause_ready.exists(), "writer-1 did not reach up -d")

                docker_log.write_text("", encoding="utf-8")
                p_w2_blocked = subprocess.run(
                    ["bash", "-c", _writer_cmd("proj-w2", writer_src_b, state_upper, target_upper_alias), "bash", str(SCRIPT)],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(p_w2_blocked.returncode, 0)
                self.assertIn("locked", (p_w2_blocked.stdout + p_w2_blocked.stderr).lower())
                for fn in ("dlwb-override.yml", "scope-labels.yml", "deploy-local.compose.yml"):
                    self.assertFalse((state_canon / "secrets" / "proj-w2" / fn).exists(), fn)

                p_r1_blocked = subprocess.run(
                    ["bash", "-c", "".join(_reader_cmd("proj-r1", state_upper, target_upper_alias)), "bash", str(SCRIPT)],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(p_r1_blocked.returncode, 0)
                self.assertIn("locked", (p_r1_blocked.stdout + p_r1_blocked.stderr).lower())
                self.assertEqual([ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln], [])
                for fn in ("dlwb-override.yml", "scope-labels.yml", "deploy-local.compose.yml"):
                    self.assertFalse((state_canon / "secrets" / "proj-r1" / fn).exists(), fn)
            finally:
                pause_go.write_text("go", encoding="utf-8")
                out_w1, err_w1 = p_w1.communicate(timeout=30)
            self.assertEqual(p_w1.returncode, 0, out_w1 + err_w1)
            self.assertEqual(target_canon.read_text(encoding="utf-8"), base_a_text)

            # Retry case-variant reader after writer releases -> succeeds, preserves --project-directory, single lock.
            docker_log.write_text("", encoding="utf-8")
            p_r1_ok = subprocess.run(
                ["bash", "-c", "".join(_reader_cmd("proj-r1", state_upper, target_upper_alias)), "bash", str(SCRIPT)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_r1_ok.returncode, 0, p_r1_ok.stdout + p_r1_ok.stderr)
            r1_logs = docker_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len([ln for ln in r1_logs if " up " in ln]), 1)
            r1_compose_lines = [ln for ln in r1_logs if "compose --project-directory " in ln]
            self.assertNotEqual(r1_compose_lines, [])
            r1_override = state_canon / "secrets" / "proj-r1" / "deploy-local.compose.yml"
            r1_config_lines = [ln for ln in r1_compose_lines if " config " in ln]
            r1_post_lines = [ln for ln in r1_compose_lines if " config " not in ln]
            self.assertGreaterEqual(len(r1_config_lines), 1, r1_compose_lines)
            self.assertGreaterEqual(len(r1_post_lines), 1, r1_compose_lines)
            for cln in r1_compose_lines:
                self.assertIn(f"--project-directory {state_upper} ", cln)
            for cln in r1_config_lines:
                self.assertIn(f"-f {target_canon}", cln)
            for cln in r1_post_lines:
                self.assertIn(f"-f {r1_override}", cln)
            self.assertEqual(len(list(state_canon.glob(".dl26-compose-*.lock"))), 1)

            # 2) Reader-first across case variants before and after case-changing rename:
            #    Shared lock via uppercase alias blocks lowercase writer, then writer succeeds and replaces file.
            for round_idx, (disk_name, reader_in, writer_out, new_src, new_bytes) in enumerate((
                ("linux-storage-only-compose.yml", state_upper / "LINUX-storage-only-compose.yml", target_canon, writer_src_b, base_b_text),
                ("Linux-Storage-Only-Compose.yml", state_upper / "linux-storage-only-compose.yml", state_canon / "LINUX-STORAGE-ONLY-COMPOSE.YML", writer_src_a, base_a_text),
            )):
                if round_idx == 1:
                    os.rename(target_canon, state_canon / disk_name)
                pause_ready.unlink()
                pause_go.unlink()
                pause_file.write_text("proj-r2", encoding="utf-8")
                p_r_hold = subprocess.Popen(
                    ["bash", "-c", "".join(_reader_cmd("proj-r2", state_upper, reader_in)), "bash", str(SCRIPT)],
                    env=env,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    deadline = time.monotonic() + 20.0
                    while not pause_ready.exists() and time.monotonic() < deadline:
                        if p_r_hold.poll() is not None:
                            break
                        time.sleep(0.05)
                    self.assertTrue(pause_ready.exists(), f"round {round_idx}: reader did not reach up -d")

                    p_w_blocked = subprocess.run(
                        ["bash", "-c", _writer_cmd("proj-w3", new_src, state_canon, writer_out), "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(p_w_blocked.returncode, 0)
                    self.assertIn("locked", (p_w_blocked.stdout + p_w_blocked.stderr).lower())
                    self.assertNotEqual((state_canon / disk_name).read_text(encoding="utf-8"), new_bytes)
                finally:
                    pause_go.write_text("go", encoding="utf-8")
                    out_r, err_r = p_r_hold.communicate(timeout=30)
                self.assertEqual(p_r_hold.returncode, 0, out_r + err_r)

                p_w_retry = subprocess.run(
                    ["bash", "-c", _writer_cmd("proj-w3", new_src, state_canon, writer_out), "bash", str(SCRIPT)],
                    env=env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(p_w_retry.returncode, 0, p_w_retry.stdout + p_w_retry.stderr)
                self.assertEqual((state_canon / disk_name).read_text(encoding="utf-8"), new_bytes)
                self.assertEqual(len(list(state_canon.glob(".dl26-compose-*.lock"))), 1)

    def test_dl26_r8_path_tool_valueerror_fallback_py39_and_empty_dir(self):
        wizard_src = (STAGE / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
        m_tool = re.search(r'_dl26_path_tool\(\) \{.*?python3 -I -B -c \'(.*?)\' "\$mode" "\$@"', wizard_src, re.S)
        self.assertIsNotNone(m_tool)
        tool_py = m_tool.group(1)
        self.assertLessEqual(len(tool_py.encode("utf-8")), 4096)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            state_canon = tmp_path / "State"
            state_canon.mkdir(mode=0o700)
            target_canon = state_canon / "linux-storage-only-compose.yml"
            target_canon.write_text("name: mega2-linux\n", encoding="utf-8")
            empty_dir = tmp_path / "5"
            empty_dir.mkdir(mode=0o700)

            state_upper = tmp_path / "STATE"
            is_ci_vol = False
            try:
                is_ci_vol = state_upper.exists() and os.path.samefile(state_canon, state_upper)
            except OSError:
                is_ci_vol = False

            probe_target = (state_upper / "LINUX-storage-only-compose.yml") if is_ci_vol else target_canon
            probe_state = state_upper if is_ci_vol else state_canon

            # 1) Simulate fcntl.fcntl raising ValueError (as CPython <= 3.14 did for oversized F_GETPATH buffers)
            #    and verify resolve-target, lock-path, and in-state-dir all succeed via directory-entry fallback.
            valerr_runner = (
                "import fcntl, hashlib, os, stat, sys\n"
                "def _raise_valerr(*a, **kw):\n"
                "    raise ValueError('fcntl argument 3 is too long')\n"
                "fcntl.fcntl = _raise_valerr\n"
                "src, mode = sys.argv[1], sys.argv[2]\n"
                "ns = {'__name__': '__main__'}\n"
                "sys.argv = ['_dl26_path_tool', mode, *sys.argv[3:]]\n"
                "exec(compile(src, '_dl26_path_tool', 'exec'), ns)\n"
            )
            p_rt = subprocess.run(
                [sys.executable, "-I", "-B", "-c", valerr_runner, tool_py, "resolve-target", str(probe_target)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_rt.returncode, 0, p_rt.stderr)
            self.assertEqual(p_rt.stdout.strip(), str(target_canon))

            p_lp_norm = subprocess.run(
                [sys.executable, "-I", "-B", "-c", tool_py, "lock-path", str(target_canon)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_lp_norm.returncode, 0, p_lp_norm.stderr)

            p_lp_ve = subprocess.run(
                [sys.executable, "-I", "-B", "-c", valerr_runner, tool_py, "lock-path", str(probe_target)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_lp_ve.returncode, 0, p_lp_ve.stderr)
            self.assertEqual(p_lp_ve.stdout.strip(), p_lp_norm.stdout.strip())

            p_in_ve = subprocess.run(
                [sys.executable, "-I", "-B", "-c", valerr_runner, tool_py, "in-state-dir", str(probe_target), str(probe_state)],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(p_in_ve.returncode, 0, p_in_ve.stderr)

            # 2) Darwin: is_case_insensitive_dir on an empty directory uses os.pathconf(_PC_CASE_SENSITIVE=11).
            if sys.platform == "darwin":
                empty_runner = (
                    "import os, sys\n"
                    "src, d = sys.argv[1], sys.argv[2]\n"
                    "prefix = src.split('\\nmode = sys.argv[1]', 1)[0]\n"
                    "ns = {}\n"
                    "exec(compile(prefix, '_dl26_path_tool', 'exec'), ns)\n"
                    "cs = os.pathconf(d, 11)\n"
                    "got = ns['is_case_insensitive_dir'](d)\n"
                    "assert got is (cs == 0), (cs, got)\n"
                    "print('OK', cs, got)\n"
                )
                p_empty = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", empty_runner, tool_py, str(empty_dir)],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(p_empty.returncode, 0, p_empty.stdout + p_empty.stderr)

            # 3) Cross-interpreter parity when /usr/bin/python3 (macOS 3.9.6) is present.
            usr_py = Path("/usr/bin/python3")
            if usr_py.is_file():
                def _run_with_interp(tag, interp_path):
                    shim = tmp_path / f"shim-{tag}"
                    shim.mkdir(mode=0o700, exist_ok=True)
                    py_link = shim / "python3"
                    py_link.symlink_to(interp_path)
                    env = dict(os.environ)
                    env["PATH"] = f"{shim}:{env.get('PATH', '')}"
                    env["PYTHONDONTWRITEBYTECODE"] = "1"
                    return subprocess.run(
                        [
                            "bash",
                            "-c",
                            'set -euo pipefail; source "$1"; STATE_DIR="$3"; '
                            'rt=$(dl26_resolve_base_compose_target "$2"); '
                            'lp1=$(dl26_compose_base_lock_path "$2"); '
                            'lp2=$(dl26_compose_base_lock_path "$4"); '
                            'lp3=$(dl26_compose_base_lock_path "$5"); '
                            'dl26_compose_base_in_state_dir "$2"; '
                            'printf "%s\\n%s\\n%s\\n%s\\n" "$rt" "$lp1" "$lp2" "$lp3"',
                            "bash",
                            str(SCRIPT),
                            str(probe_target),
                            str(probe_state),
                            str(empty_dir / "New.yml"),
                            str(empty_dir / "new.yml"),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )

                p_sys = _run_with_interp("sys", sys.executable)
                p_usr = _run_with_interp("usr", str(usr_py))
                self.assertEqual(p_sys.returncode, 0, p_sys.stdout + p_sys.stderr)
                self.assertEqual(p_usr.returncode, 0, p_usr.stdout + p_usr.stderr)
                self.assertEqual(p_usr.stdout.strip(), p_sys.stdout.strip())
                if is_ci_vol:
                    lines_usr = p_usr.stdout.strip().splitlines()
                    self.assertEqual(lines_usr[2], lines_usr[3])

    def test_dl26_r9_downloaded_override_named_base_isolation_and_digest_guard(self):
        real_docker = shutil.which("docker")
        self.assertIsNotNone(real_docker, "docker CLI is required to verify merged compose config")
        real_home = os.environ.get("HOME", "")

        base_template = (STAGE / "linux-storage-only-compose.yml").read_text(encoding="utf-8")
        base_a_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r9-dl-a")
        base_b_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r9-dl-b")
        mutated_text = base_template.replace("redis:8.10.1-alpine3.23", "reg.example/redis:r9-dl-mut")

        urls = (
            ("dlwb_lower", "https://example.test/dlwb-override.yml", "dlwb-override.yml"),
            ("override_lower", "https://example.test/override.yml", "override.yml"),
            ("labels_lower", "https://example.test/dl06-labels.yml", "dl06-labels.yml"),
            ("dlwb_upper", "https://example.test/DLWB-OVERRIDE.YML", "DLWB-OVERRIDE.YML"),
        )

        for case_name, url, expected_basename in urls:
            with self.subTest(case=case_name):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    outside_dir = tmp_path / "outside"
                    outside_dir.mkdir(mode=0o700)
                    src_file = outside_dir / f"{case_name}.yml"
                    src_file.write_text(base_a_text, encoding="utf-8")

                    env = self._apply_stack_storage_fixture(
                        tmp_path,
                        extra_env={
                            "MEGA2_DEPLOY_PULL_POLICY": "never",
                            "DL_IMAGE_MEGA2": "reg.example/team/mega2:r9-custom",
                        },
                    )
                    docker_log = tmp_path / "docker.log"
                    (tmp_path / "bin" / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                        'if [[ "${1:-}" == "compose" ]]; then\n'
                        '  for a in "$@"; do\n'
                        '    if [[ "$a" == "config" ]]; then\n'
                        f'      exec env HOME="{real_home}" "{real_docker}" "$@"\n'
                        "    fi\n"
                        "  done\n"
                        "  exit 0\n"
                        "fi\n"
                        'if [[ "${1:-}" == "volume" && "${2:-}" == "ls" ]]; then exit 0; fi\n'
                        'if [[ "${1:-}" == "ps" ]]; then exit 0; fi\n'
                        'if [[ "${1:-}" == "inspect" || ( "${1:-}" == "volume" && "${2:-}" == "inspect" ) ]]; then exit 1; fi\n'
                        "exit 0\n",
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "docker").chmod(0o700)

                    proj_ok = f"proj-r9-{case_name}".replace("_", "-")
                    auth_dir = state_dir / "secrets" / proj_ok
                    auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    rdir = tmp_path / f"rustfs-{proj_ok}"
                    rdir.mkdir(mode=0o700, exist_ok=True)
                    captured_final = tmp_path / "final.json"
                    captured_meta = tmp_path / "paths.json"

                    cmd = (
                        'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                        'exec 4>&2; tui_init; '
                        f'download_compose_file() {{ cp "{src_file}" "$2"; }}; '
                        f'export DL_PROJECT="{proj_ok}"; '
                        f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                        f'prepare_deployment "{url}"; '
                        'PRE_COMPOSE_FILE="$COMPOSE_FILE"; PRE_COMPOSE_DIR="$COMPOSE_DIR"; PRE_TMP_DIR="$TMP_DIR"; '
                        f'PROJECT="{proj_ok}"; AUTHORITY_ROOT="{auth_dir}"; '
                        'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                        'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                        'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                        'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                        'SSH_ENABLED=false; PORT_SSH=""; '
                        'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                        'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                        f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                        'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                        'IMAGE_MEGA2=reg.example/team/mega2:r9-custom; DEPLOY_PULL_POLICY=never; '
                        'export TMP_DIR; apply_stack; '
                        f'cp "$TMP_DIR/final.json" "{captured_final}"; '
                        'python3 -I -B -c \'import json, sys; print(json.dumps({"pre_compose_file": sys.argv[1], "pre_compose_dir": sys.argv[2], "pre_tmp_dir": sys.argv[3], "post_compose_file": sys.argv[4], "post_compose_dir": sys.argv[5], "extra": sys.argv[6], "dlwb": sys.argv[7], "labels": sys.argv[8], "override_file": sys.argv[9]}))\' '
                        '"$PRE_COMPOSE_FILE" "$PRE_COMPOSE_DIR" "$PRE_TMP_DIR" "$COMPOSE_FILE" "$COMPOSE_DIR" '
                        f'"${{EXTRA_COMPOSE_FILE:-}}" "${{DLWB_OVERRIDE_FILE:-}}" "${{DL06_LABELS_FILE:-}}" "$OVERRIDE_FILE" > "{captured_meta}"'
                    )
                    proc = subprocess.run(
                        ["bash", "-c", cmd, "bash", str(SCRIPT)],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

                    meta = json.loads(captured_meta.read_text(encoding="utf-8"))
                    pre_cf = Path(meta["pre_compose_file"])
                    pre_cd = Path(meta["pre_compose_dir"])
                    pre_td = Path(meta["pre_tmp_dir"])
                    self.assertEqual(pre_cd, pre_td)
                    self.assertEqual(pre_cf, pre_td / "downloaded-compose" / expected_basename)
                    self.assertNotEqual(pre_cf.parent, pre_td)
                    for gen_name in ("override.yml", "dlwb-override.yml", "dl06-labels.yml"):
                        self.assertNotEqual(str(pre_cf), str(pre_td / gen_name))
                        self.assertNotEqual(pre_cf.parent, (pre_td / gen_name).parent)

                    pub_override = auth_dir / "deploy-local.compose.yml"
                    pub_dlwb = auth_dir / "dlwb-override.yml"
                    pub_labels = auth_dir / "scope-labels.yml"
                    self.assertTrue(pub_override.is_file())
                    self.assertTrue(pub_dlwb.is_file())
                    self.assertTrue(pub_labels.is_file())

                    published_base = state_dir / expected_basename
                    self.assertTrue(published_base.is_file(), published_base)
                    self.assertEqual(published_base.read_text(encoding="utf-8"), base_a_text)
                    self.assertEqual(Path(meta["post_compose_file"]), pub_override)
                    self.assertEqual(Path(meta["post_compose_dir"]), state_dir)

                    # Every multi-file docker compose config invocation must pass strictly distinct -f paths (even under CI filesystems).
                    log_lines = docker_log.read_text(encoding="utf-8").splitlines()
                    up_lines = [ln for ln in log_lines if " up " in ln]
                    self.assertEqual(len(up_lines), 1, up_lines)
                    checked_compose_inv = 0
                    for ln in log_lines:
                        toks = ln.split()
                        if not toks or toks[0] != "compose":
                            continue
                        f_paths = [toks[i + 1] for i in range(len(toks) - 1) if toks[i] == "-f"]
                        if len(f_paths) >= 2:
                            checked_compose_inv += 1
                            norm_paths = [os.path.realpath(p) for p in f_paths]
                            self.assertEqual(len(set(norm_paths)), len(norm_paths), f_paths)
                            for i in range(len(f_paths)):
                                for j in range(i + 1, len(f_paths)):
                                    if os.path.exists(f_paths[i]) and os.path.exists(f_paths[j]):
                                        self.assertFalse(os.path.samefile(f_paths[i], f_paths[j]), (f_paths[i], f_paths[j]))
                    self.assertGreaterEqual(checked_compose_inv, 2)

                    # Verify merged service settings in captured final.json AND post-publication private runtime deploy-local.compose.yml.
                    merged_proc = subprocess.run(
                        [
                            real_docker,
                            "compose",
                            "--project-directory",
                            str(state_dir),
                            "-p",
                            proj_ok,
                            "-f",
                            str(pub_override),
                            "config",
                            "--format",
                            "json",
                        ],
                        env=dict(os.environ, HOME=real_home),
                        text=True,
                        capture_output=True,
                        check=False,
                    )
                    self.assertEqual(merged_proc.returncode, 0, merged_proc.stderr)
                    mega2_env_file = auth_dir / "mega2.env"
                    self.assertTrue(mega2_env_file.is_file(), mega2_env_file)
                    mega2_env_lines = mega2_env_file.read_text(encoding="utf-8").splitlines()
                    self.assertTrue(
                        any(ln.startswith("MEGA_DATABASE__DB_URL=") for ln in mega2_env_lines),
                        mega2_env_lines,
                    )
                    pub_override_doc = json.loads(pub_override.read_text(encoding="utf-8"))
                    pub_env_files = pub_override_doc["services"]["mega2"].get("env_file", [])
                    self.assertTrue(
                        any(
                            isinstance(ef, dict)
                            and os.path.realpath(ef.get("path", "")) == os.path.realpath(str(mega2_env_file))
                            for ef in pub_env_files
                        ),
                        pub_env_files,
                    )
                    for doc_name, doc in (
                        ("final.json", json.loads(captured_final.read_text(encoding="utf-8"))),
                        ("published_config", json.loads(merged_proc.stdout)),
                    ):
                        mega2_svc = doc["services"]["mega2"]
                        self.assertIn("postgres", mega2_svc.get("depends_on", {}), doc_name)
                        self.assertIn("redis", mega2_svc.get("depends_on", {}), doc_name)
                        self.assertIn("rustfs-init", mega2_svc.get("depends_on", {}), doc_name)
                        env_map = mega2_svc.get("environment", {})
                        self.assertEqual(env_map.get("MEGA_CEDAR__ENFORCEMENT"), "off", doc_name)
                        self.assertIn("MEGA_DATABASE__DB_URL", env_map, doc_name)
                        self.assertEqual(env_map.get("MEGA_OCI__ENABLED"), "false", doc_name)
                        self.assertTrue(mega2_svc.get("healthcheck"), doc_name)
                        self.assertEqual(mega2_svc.get("network_mode"), "host", doc_name)
                        vols = mega2_svc.get("volumes", [])
                        self.assertTrue(any(v.get("target") == "/var/lib/mega2" for v in vols if isinstance(v, dict)), (doc_name, vols))
                        self.assertEqual(mega2_svc.get("image"), "reg.example/team/mega2:r9-custom", doc_name)
                        self.assertEqual(mega2_svc.get("pull_policy"), "never", doc_name)

        # Verify preservation of an existing destination file on preview/staged digest mismatch refusal.
        for refusal_url, existing_name in (
            ("https://example.test/dlwb-override.yml", "dlwb-override.yml"),
            ("https://example.test/DLWB-OVERRIDE.YML", "dlwb-override.yml"),
        ):
            with self.subTest(refusal=refusal_url):
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_path = Path(tmp).resolve()
                    state_dir = tmp_path / "state"
                    state_dir.mkdir(mode=0o700)
                    outside_dir = tmp_path / "outside"
                    outside_dir.mkdir(mode=0o700)
                    src_file = outside_dir / "src.yml"
                    src_file.write_text(base_a_text, encoding="utf-8")
                    mut_file = outside_dir / "mut.yml"
                    mut_file.write_text(mutated_text, encoding="utf-8")

                    existing_dest = state_dir / existing_name
                    existing_dest.write_text(base_b_text, encoding="utf-8")

                    env = self._apply_stack_storage_fixture(
                        tmp_path,
                        extra_env={
                            "MEGA2_DEPLOY_PULL_POLICY": "never",
                            "DL_IMAGE_MEGA2": "reg.example/team/mega2:r9-custom",
                        },
                    )
                    docker_log = tmp_path / "docker.log"
                    (tmp_path / "bin" / "docker").write_text(
                        "#!/usr/bin/env bash\n"
                        f'printf "%s\\n" "$*" >> "{docker_log}"\n'
                        'if [[ "${1:-}" == "compose" ]]; then\n'
                        '  for a in "$@"; do\n'
                        '    if [[ "$a" == "config" ]]; then\n'
                        f'      exec env HOME="{real_home}" "{real_docker}" "$@"\n'
                        "    fi\n"
                        "  done\n"
                        "  exit 0\n"
                        "fi\n"
                        'if [[ "${1:-}" == "volume" && "${2:-}" == "ls" ]]; then exit 0; fi\n'
                        'if [[ "${1:-}" == "ps" ]]; then exit 0; fi\n'
                        'if [[ "${1:-}" == "inspect" || ( "${1:-}" == "volume" && "${2:-}" == "inspect" ) ]]; then exit 1; fi\n'
                        "exit 0\n",
                        encoding="utf-8",
                    )
                    (tmp_path / "bin" / "docker").chmod(0o700)

                    scenarios = (
                        (
                            "preview_mismatch",
                            f'cp "{mut_file}" "$COMPOSE_FILE"; ',
                            "Base Compose file changed after preview",
                        ),
                        (
                            "staged_mismatch_post_preview",
                            '_orig_dlwb=$(declare -f dlwb_prepare_override); '
                            'eval "_real_${_orig_dlwb}"; '
                            f'dlwb_prepare_override() {{ _real_dlwb_prepare_override "$@" && cp "{mut_file}" "$COMPOSE_FILE"; }}; ',
                            "Staged Compose digest mismatch",
                        ),
                        (
                            "staged_mismatch_pre_mv",
                            '_orig_mk=$(declare -f dl26_write_publish_marker); '
                            'eval "_real_${_orig_mk}"; '
                            f'dl26_write_publish_marker() {{ _real_dl26_write_publish_marker "$@" && cp "{mut_file}" "${{STATE_DIR}}/.m2w.$$"; }}; ',
                            "Staged Compose digest mismatch",
                        ),
                    )
                    for idx, (sc_name, hook_cmd, exp_msg) in enumerate(scenarios):
                        docker_log.write_text("", encoding="utf-8")
                        proj_bad = f"proj-r9-refuse-{idx}"
                        auth_dir = state_dir / "secrets" / proj_bad
                        auth_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        rdir = tmp_path / f"rustfs-bad-{idx}"
                        rdir.mkdir(mode=0o700, exist_ok=True)
                        cmd = (
                            'set -euo pipefail; source "$1"; reset_runtime_state; make_tmp; make_py_runtime; '
                            'exec 4>&2; tui_init; '
                            f'download_compose_file() {{ cp "{src_file}" "$2"; }}; '
                            f'export DL_PROJECT="{proj_bad}"; '
                            f'PLATFORM=linux; HOST_OS=linux; RECREATE=0; STATE_DIR="{state_dir}"; DEPLOY_DIR="{state_dir}"; '
                            f'prepare_deployment "{refusal_url}"; '
                            f'PROJECT="{proj_bad}"; AUTHORITY_ROOT="{auth_dir}"; '
                            'GATEWAY_DIR="$AUTHORITY_ROOT"; OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"; '
                            'ACCESS=local; BIND_IP=127.0.0.1; DOMAIN=""; '
                            'PORT_MEGA2="${DL_PORT_MEGA2}"; PORT_POSTGRES="${DL_PORT_POSTGRES}"; '
                            'PORT_REDIS="${DL_PORT_REDIS}"; PORT_RUSTFS="${DL_PORT_RUSTFS}"; '
                            'SSH_ENABLED=false; PORT_SSH=""; '
                            'ARTIFACTS_ENABLED=true; OCI_ENABLED=false; OCI_MAX_UPLOAD=1073741824; '
                            'ADMIN_LIST=mega2; ADMIN_EMAILS=""; TEST_ACCOUNT_ENABLED=false; FEISHU_ENABLED=0; '
                            f'VOLUME_ACTION=create; VOL_DIR_RUSTFS="{rdir}"; '
                            'VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""; '
                            'IMAGE_MEGA2=reg.example/team/mega2:r9-custom; DEPLOY_PULL_POLICY=never; '
                            + hook_cmd
                            + 'export TMP_DIR; apply_stack'
                        )
                        proc_bad = subprocess.run(
                            ["bash", "-c", cmd, "bash", str(SCRIPT)],
                            env=env,
                            text=True,
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc_bad.returncode, 0, f"{sc_name}: {proc_bad.stdout}\n{proc_bad.stderr}")
                        self.assertIn(exp_msg, proc_bad.stdout + proc_bad.stderr, sc_name)
                        self.assertEqual([ln for ln in docker_log.read_text(encoding="utf-8").splitlines() if " up " in ln], [], sc_name)
                        self.assertEqual(existing_dest.read_text(encoding="utf-8"), base_b_text, sc_name)
                        self.assertEqual(list(state_dir.glob(".m2w.*")), [], sc_name)

    def test_dl26_r9_reset_runtime_state_parity_with_sh00_base(self):
        base_src = (STAGE / "scripts" / "deploy_local" / "sh_00_base.sh").read_text(encoding="utf-8")
        wizard_src = (STAGE / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
        m_base = re.search(r'(?ms)^reset_runtime_state\(\) \{\n(.*?)\n\}', base_src)
        m_wiz = re.search(r'(?ms)^reset_runtime_state\(\) \{\n(.*?)\n\}', wizard_src)
        self.assertIsNotNone(m_base)
        self.assertIsNotNone(m_wiz)
        base_lines = [ln.strip() for ln in m_base.group(1).splitlines() if ln.strip()]
        wiz_lines = [ln.strip() for ln in m_wiz.group(1).splitlines() if ln.strip()]
        self.assertGreaterEqual(len(base_lines), 15)
        pos = 0
        for line in base_lines:
            try:
                idx = wiz_lines.index(line, pos)
            except ValueError as exc:
                raise AssertionError(f"reset_runtime_state missing or out-of-order line {line!r} from sh_00_base.sh") from exc
            pos = idx + 1

    def test_dl26_r9_darwin_pathconf_pinned_without_walk_fallback(self):
        wizard_src = (STAGE / "scripts" / "deploy_local" / "sh_10_wizard.sh").read_text(encoding="utf-8")
        m_tool = re.search(r'_dl26_path_tool\(\) \{.*?python3 -I -B -c \'(.*?)\' "\$mode" "\$@"', wizard_src, re.S)
        self.assertIsNotNone(m_tool)
        tool_py = m_tool.group(1)
        self.assertIn('sys.platform == "darwin"', tool_py)
        self.assertIn("os.pathconf(anc, 11)", tool_py)
        if sys.platform == "darwin":
            with tempfile.TemporaryDirectory() as tmp:
                empty_dir = Path(tmp).resolve() / "123"
                empty_dir.mkdir(mode=0o700)
                runner = (
                    "import os, sys\n"
                    "src, d = sys.argv[1], sys.argv[2]\n"
                    "prefix = src.split('\\nmode = sys.argv[1]', 1)[0]\n"
                    "real_pc = os.pathconf\n"
                    "real_stat, real_scandir = os.stat, os.scandir\n"
                    "def _no_stat(*a, **kw):\n"
                    "    raise OSError('stat fallback disabled')\n"
                    "def _no_scandir(*a, **kw):\n"
                    "    raise OSError('scandir fallback disabled')\n"
                    "ns = {}\n"
                    "exec(compile(prefix, '_dl26_path_tool', 'exec'), ns)\n"
                    "ns['ex'] = lambda p: p == d\n"
                    "os.stat = _no_stat\n"
                    "os.scandir = _no_scandir\n"
                    "cs = real_pc(d, 11)\n"
                    "assert ns['is_case_insensitive_dir'](d) is (cs == 0), cs\n"
                    "os.pathconf = lambda p, n: 0\n"
                    "assert ns['is_case_insensitive_dir'](d) is True\n"
                    "os.pathconf = lambda p, n: 1\n"
                    "assert ns['is_case_insensitive_dir'](d) is False\n"
                    "# Even with real ex/stat/scandir active, pathconf=1 must short-circuit before the walk.\n"
                    "ns['ex'] = os.path.exists\n"
                    "os.stat = real_stat\n"
                    "os.scandir = real_scandir\n"
                    "assert ns['is_case_insensitive_dir'](d) is False\n"
                    "print('OK')\n"
                )
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", runner, tool_py, str(empty_dir)],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.strip(), "OK")


if __name__ == "__main__":
    unittest.main()
