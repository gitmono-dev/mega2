"""DL-53: shipped topology rewrite, authenticated index remap, isolated drill and target CA."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import migrator as mg
from deploy_local.py import tls_gateway as tg

PASSPHRASE = b"drill-passphrase"
KDF_ITERS = 600000
ROOT = Path(__file__).resolve().parents[2]
SHIPPED_COMPOSES = (
    "linux-megaui-compose.yml",
    "linux-storage-only-compose.yml",
    "macos-orbstack-megaui-compose.yml",
    "macos-orbstack-storage-only-compose.yml",
)


# ---------------------------------------------------------------------------
# A stdlib-only reader for the YAML subset the shipped Compose files use.
# ---------------------------------------------------------------------------

def _yaml_strip_comment(line):
    out, quote, index = [], None, 0
    while index < len(line):
        char = line[index]
        if quote:
            out.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(line):
                out.append(line[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
            out.append(char)
        elif char == "#" and (not out or out[-1] in " \t"):
            break
        else:
            out.append(char)
        index += 1
    return "".join(out).rstrip()


def _yaml_scalar(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        if text[0] == '"':
            try:
                return json.loads(text)
            except ValueError:
                return text[1:-1]
        return text[1:-1]
    return text


def _yaml_flow(text):
    body = text.strip()
    if not (body.startswith("[") and body.endswith("]")):
        return _yaml_scalar(body)
    items, current, quote = [], [], None
    inner = body[1:-1]
    index = 0
    while index < len(inner):
        char = inner[index]
        if quote:
            current.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(inner):
                current.append(inner[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
            current.append(char)
        elif char == ",":
            items.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    tail = "".join(current).strip()
    if tail or items:
        items.append(tail)
    return [_yaml_scalar(item) for item in items if item != ""]


def _yaml_lines(text):
    lines = []
    for raw in text.splitlines():
        stripped = _yaml_strip_comment(raw)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        lines.append((indent, stripped.strip()))
    return lines


def _yaml_block_scalar(lines, index, indent):
    block = []
    while index < len(lines) and lines[index][0] > indent:
        block.append(lines[index][1])
        index += 1
    return "\n".join(block), index


def _yaml_parse_map(lines, index, indent):
    result = {}
    while index < len(lines):
        current_indent, content = lines[index]
        if current_indent < indent:
            break
        if current_indent > indent:
            raise AssertionError("unexpected indentation: %r" % content)
        if content.startswith("- "):
            break
        if ":" not in content:
            raise AssertionError("expected a mapping entry: %r" % content)
        key, _sep, rest = content.partition(":")
        key = _yaml_scalar(key)
        rest = rest.strip()
        index += 1
        if rest in ("|", ">", "|-", ">-", "|+", ">+"):
            result[key], index = _yaml_block_scalar(lines, index, indent)
            continue
        if rest:
            result[key] = _yaml_flow(rest) if rest.startswith("[") else _yaml_scalar(rest)
            continue
        if index < len(lines) and lines[index][0] > indent:
            result[key], index = _yaml_parse(lines, index, lines[index][0])
        else:
            result[key] = None
    return result, index


def _yaml_parse_seq(lines, index, indent):
    result = []
    while index < len(lines):
        current_indent, content = lines[index]
        if current_indent < indent or not content.startswith("- "):
            break
        item = content[2:].strip()
        index += 1
        if item in ("|", ">", "|-", ">-", "|+", ">+"):
            value, index = _yaml_block_scalar(lines, index, indent)
            result.append(value)
            continue
        if item.startswith("["):
            result.append(_yaml_flow(item))
            continue
        if not item:
            value, index = _yaml_parse(lines, index, lines[index][0])
            result.append(value)
            continue
        result.append(_yaml_scalar(item))
    return result, index


def _yaml_parse(lines, index, indent):
    if lines[index][1].startswith("- "):
        return _yaml_parse_seq(lines, index, indent)
    return _yaml_parse_map(lines, index, indent)


def load_compose(name):
    """Parse one real shipped Compose file into the mapping the rewrite takes."""
    text = (ROOT / name).read_text(encoding="utf-8")
    lines = _yaml_lines(text)
    document, index = _yaml_parse(lines, 0, lines[0][0])
    if index != len(lines):
        raise AssertionError("trailing YAML content in %s: %r" % (name, lines[index][1]))
    return document


def clone(document):
    return json.loads(json.dumps(document))


def rewired(value, old, new):
    """Assert one peer `host:port` really was rewritten, without hard-coding credentials."""
    if old not in value:
        raise AssertionError("%r does not carry %r" % (value, old))
    return value.replace(old, new)


def no_swap_leftovers(parent):
    """No staged, previous or discard generation may survive beside the live output."""
    return sorted(path.name for path in Path(parent).iterdir()
                  if path.name.startswith((".target-leaf-previous", ".target-leaf-discard",
                                           ".target-leaf-swap", ".target-leaf-stage",
                                           ".target-leaf-journal")))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def index_document(architectures=("amd64", "arm64")):
    digests = {"amd64": "sha256:" + "1" * 64, "arm64": "sha256:" + "2" * 64}
    return {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {"digest": digests[arch], "platform": {"architecture": arch, "os": "linux"}}
            for arch in architectures
        ],
    }


def index_inputs(document):
    raw = mg.canonical_index_bytes(document)
    digest = "sha256:" + mg.hashlib.sha256(raw).hexdigest()
    return {
        "index_document": raw,
        "index_digest": digest,
        "recorded_index_digest": digest,
    }


def archive_for(root, files, header=None):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in sorted(files.items()):
            payload = data.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(payload))
    envelope = mg.seal_bundle(
        plaintext=buffer.getvalue(), passphrase=PASSPHRASE, master_salt=b"m" * 16,
        enc_salt=b"e" * 8,
        header_fields=dict({"bundle_kind": "drill", "source_generation": 3, "project": "mega2"},
                           **(header or {})),
    )
    return mg.write_bundle_archive(Path(root) / "drill.tar", envelope)


def backup_archive(path, *, project="mega2", generation=3):
    buffer = io.BytesIO()
    manifest = json.dumps({"project": project, "pg_generation": generation,
                           "storage_generation": generation}).encode("utf-8")
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("backup-manifest.json")
        info.size = len(manifest)
        archive.addfile(info, io.BytesIO(manifest))
    target = Path(path)
    target.write_bytes(buffer.getvalue())
    os.chmod(target, 0o600)
    return target


def clone_drivers(**overrides):
    """The `pg` and `start_outbox_worker` fixtures DL-149 requires, capturing the clone."""
    captured = []
    pg = mock.Mock()
    pg.query.return_value = [(1, "pending", None, 0, None, 0)]

    def start(compose):
        captured.append(clone(compose))
        return {"worker": "outbox_worker", "started": True, "cycles": 1}

    drivers = {"pg": pg, "start_outbox_worker": start, "_captured": captured}
    drivers.update(overrides)
    return drivers


def drill_drivers(root, **overrides):
    """Isolated ledger, work root, generation and clone drivers for one drill."""
    drivers = {
        "expected_generation": 3, "passphrase": PASSPHRASE, "kdf_iters": KDF_ITERS,
        "work_root": str(Path(root) / "work"), "runs_root": str(Path(root) / "runs"),
    }
    drivers.update(overrides)
    drivers.update(clone_drivers())
    return drivers


def make_ca(root):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    tg._issue_ca(root, root / "ca")
    return root / "ca"


def short_lived_ca(root, days=100):
    """A real CA whose remaining validity is below the 398-day threshold."""
    ca = Path(root) / "ca"
    ca.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = ca / "ca.cnf"
    config.write_text(
        "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
        "[dn]\nCN=Mega local deployment CA\n[ca]\n"
        "basicConstraints=critical,CA:TRUE,pathlen:0\n"
        "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n",
        encoding="utf-8",
    )
    os.chmod(config, 0o600)
    tg._openssl("TLS_CA_CREATE_FAILED", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", str(days), "-config", str(config),
                "-keyout", str(ca / "key.pem"), "-out", str(ca / "ca.crt"))
    config.unlink()
    os.chmod(ca / "key.pem", 0o600)
    os.chmod(ca / "ca.crt", 0o644)
    return ca


def foreign_ca(root):
    foreign = Path(root) / "foreign"
    foreign.mkdir(mode=0o700)
    tg._issue_ca(foreign, foreign / "ca")
    return foreign / "ca"


class D53IsolatedCase(unittest.TestCase):
    """Every DL-53 case runs against a throwaway HOME and ledger root."""

    def setUp(self):
        super().setUp()
        home = tempfile.mkdtemp(prefix="dl53-home-")
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        patcher = mock.patch.dict(os.environ, {
            "HOME": home, "MEGA2_DEPLOY_DIR": str(Path(home) / ".mega2"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)


class D53ComposeTopologyTests(D53IsolatedCase):
    def test_dl53_linux_megaui_compose_rewrites_to_the_orbstack_topology(self):
        before = load_compose("linux-megaui-compose.yml")
        self.assertEqual(before["services"]["mega2"]["network_mode"], "host")
        self.assertNotIn("ports", before["services"]["mega2"])
        self.assertEqual(before["services"]["rustfs"]["ports"], ["127.0.0.1:29000:9000"])
        after = mg.rewrite_compose_topology(
            before, source_platform="linux-docker", target_platform="macos-orbstack", project="mega2",
        )
        mega2 = after["services"]["mega2"]
        self.assertNotIn("network_mode", mega2)
        self.assertEqual(mega2["ports"], ["127.0.0.1:9000:9000"])
        self.assertEqual(mega2["command"], ["service", "http", "--host", "0.0.0.0", "-p", "9000"])
        env = mega2["environment"]
        self.assertEqual(env["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")
        self.assertEqual(env["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                         "http://mega2-rustfs.orb.local:9000")
        self.assertEqual(env["MEGA_DATABASE__DB_URL"],
                         rewired(before["services"]["mega2"]["environment"]["MEGA_DATABASE__DB_URL"],
                                 "@127.0.0.1:15433", "@postgres:5432"))
        self.assertEqual(env["MEGA_REDIS__URL"], "redis://redis:6379")
        self.assertEqual(env["MEGA_OAUTH__WEBSITE_API_BASE_URL"], "http://megaui-next:7001")
        web = after["services"]["megaui-next"]
        self.assertNotIn("network_mode", web)
        self.assertEqual(web["ports"], ["127.0.0.1:7001:7001"])
        self.assertEqual(web["environment"]["HOSTNAME"], "0.0.0.0")
        self.assertEqual(web["environment"]["S3_ENDPOINT"], "http://rustfs:9000")
        self.assertEqual(web["environment"]["S3_PUBLIC_URL"],
                         "http://mega2-rustfs.orb.local:9000/mega2")
        self.assertEqual(web["environment"]["MEGA2_PUBLIC_BASE_URL"], "http://mega2:9000")
        self.assertEqual(web["environment"]["MEGA_COLLAB_INTERNAL_URL"], "http://megaui-collab:7002")
        collab = after["services"]["megaui-collab"]
        self.assertNotIn("network_mode", collab)
        self.assertEqual(collab["ports"], ["127.0.0.1:7002:7002"])
        self.assertEqual(collab["environment"]["MEGA_COLLAB_BIND"], "0.0.0.0")
        db_init = after["services"]["website-db-init"]
        self.assertNotIn("network_mode", db_init)
        self.assertEqual(db_init["environment"]["DATABASE_URL"],
                         rewired(before["services"]["website-db-init"]["environment"]["DATABASE_URL"],
                                 "@127.0.0.1:15433", "@postgres:5432"))
        rustfs = after["services"]["rustfs"]
        self.assertEqual(rustfs["container_name"], "mega2-rustfs")
        self.assertNotIn("ports", rustfs)
        self.assertEqual(after["services"]["postgres"]["ports"], ["127.0.0.1:15433:5432"])
        topology = after["x-rustfs-topology"]
        self.assertEqual(topology["platform"], "macos-orbstack")
        self.assertEqual(topology["internal_endpoint"], "http://rustfs:9000")
        self.assertEqual(topology["public_endpoint"], "http://mega2-rustfs.orb.local:9000")
        self.assertTrue(mg.internal_endpoint_preserved(before, after))
        # The caller's document is never mutated.
        self.assertEqual(before["services"]["mega2"]["network_mode"], "host")

    def test_dl53_orbstack_megaui_compose_rewrites_to_the_linux_host_topology(self):
        before = load_compose("macos-orbstack-megaui-compose.yml")
        self.assertEqual(before["services"]["mega2"]["ports"], ["127.0.0.1:9000:8000"])
        self.assertEqual(before["services"]["rustfs"]["container_name"], "mega2-rustfs")
        after = mg.rewrite_compose_topology(
            before, source_platform="macos-orbstack", target_platform="linux-docker", project="mega2",
        )
        mega2 = after["services"]["mega2"]
        self.assertEqual(mega2["network_mode"], "host")
        self.assertNotIn("ports", mega2)
        self.assertEqual(mega2["command"], ["service", "http", "--host", "127.0.0.1", "-p", "9000"])
        self.assertIn("http://127.0.0.1:9000/api/openapi.json", " ".join(mega2["healthcheck"]["test"]))
        env = mega2["environment"]
        self.assertEqual(env["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://127.0.0.1:29000")
        self.assertEqual(env["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"], "http://127.0.0.1:29000")
        self.assertEqual(env["MEGA_DATABASE__DB_URL"],
                         rewired(before["services"]["mega2"]["environment"]["MEGA_DATABASE__DB_URL"],
                                 "@postgres:5432", "@127.0.0.1:15433"))
        self.assertEqual(env["MEGA_REDIS__URL"], "redis://127.0.0.1:16380")
        self.assertEqual(env["MEGA_OAUTH__WEBSITE_API_BASE_URL"], "http://127.0.0.1:7001")
        web = after["services"]["megaui-next"]
        self.assertEqual(web["network_mode"], "host")
        self.assertNotIn("ports", web)
        self.assertEqual(web["environment"]["HOSTNAME"], "127.0.0.1")
        self.assertEqual(web["environment"]["S3_ENDPOINT"], "http://127.0.0.1:29000")
        self.assertEqual(web["environment"]["S3_PUBLIC_URL"], "http://127.0.0.1:29000/mega2")
        self.assertEqual(web["environment"]["MEGA2_PUBLIC_BASE_URL"], "http://127.0.0.1:9000")
        self.assertEqual(web["environment"]["MEGA_COLLAB_INTERNAL_URL"], "http://127.0.0.1:7002")
        collab = after["services"]["megaui-collab"]
        self.assertEqual(collab["network_mode"], "host")
        self.assertNotIn("ports", collab)
        self.assertEqual(collab["environment"]["MEGA_COLLAB_BIND"], "127.0.0.1")
        self.assertEqual(after["services"]["postgres"]["ports"], ["127.0.0.1:15433:5432"])
        self.assertEqual(after["services"]["redis"]["ports"], ["127.0.0.1:16380:6379"])
        db_init = after["services"]["website-db-init"]
        self.assertNotIn("network_mode", db_init)
        self.assertEqual(db_init["environment"]["DATABASE_URL"],
                         before["services"]["website-db-init"]["environment"]["DATABASE_URL"])
        rustfs = after["services"]["rustfs"]
        self.assertEqual(rustfs["ports"], ["127.0.0.1:29000:9000"])
        self.assertNotIn("container_name", rustfs)
        # The bridge-only rustfs-init keeps resolving RustFS by service name.
        self.assertIn("http://rustfs:9000", after["services"]["rustfs-init"]["entrypoint"])
        self.assertEqual(after["x-rustfs-topology"]["platform"], "linux-docker")
        self.assertEqual(after["x-rustfs-topology"]["public_endpoint"], "http://127.0.0.1:29000")
        self.assertTrue(mg.internal_endpoint_preserved(before, after))

    def test_dl53_storage_only_compose_pair_rewrites_both_directions(self):
        linux = load_compose("linux-storage-only-compose.yml")
        self.assertEqual(linux["services"]["mega2"]["network_mode"], "host")
        to_orb = mg.rewrite_compose_topology(
            linux, source_platform="linux-docker", target_platform="macos-orbstack", project="mega2",
        )
        mega2 = to_orb["services"]["mega2"]
        self.assertNotIn("network_mode", mega2)
        self.assertEqual(mega2["ports"], ["127.0.0.1:9000:9000"])
        self.assertEqual(mega2["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"],
                         "http://rustfs:9000")
        public = "http://mega2-rustfs.orb.local:9000"
        self.assertEqual(mega2["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"], public)
        self.assertEqual(to_orb["x-rustfs-topology"]["public_endpoint"], public)
        orb_values = sorted(
            str(value) for service in to_orb["services"].values()
            for value in (service.get("environment") or {}).values() if ".orb.local" in str(value)
        )
        self.assertEqual(orb_values, [public])
        self.assertTrue(mg.internal_endpoint_preserved(linux, to_orb))
        orbstack = load_compose("macos-orbstack-storage-only-compose.yml")
        self.assertEqual(orbstack["services"]["mega2"]["environment"]
                         ["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"],
                         "http://mega2-rustfs.orb.local:9000")
        self.assertNotIn("MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL",
                         orbstack["services"]["mega2"]["environment"])
        to_linux = mg.rewrite_compose_topology(
            orbstack, source_platform="macos-orbstack", target_platform="linux-docker", project="mega2",
        )
        mega2 = to_linux["services"]["mega2"]
        self.assertEqual(mega2["network_mode"], "host")
        self.assertEqual(mega2["command"], ["service", "http", "--host", "127.0.0.1", "-p", "9000"])
        self.assertIn("http://127.0.0.1:9000/api/openapi.json", " ".join(mega2["healthcheck"]["test"]))
        self.assertEqual(mega2["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"],
                         "http://127.0.0.1:29000")
        self.assertNotIn("MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL", mega2["environment"])
        self.assertEqual(mega2["environment"]["MEGA_DATABASE__DB_URL"],
                         rewired(orbstack["services"]["mega2"]["environment"]["MEGA_DATABASE__DB_URL"],
                                 "@postgres:5432", "@127.0.0.1:15433"))
        self.assertEqual(to_linux["services"]["postgres"]["ports"], ["127.0.0.1:15433:5432"])
        self.assertEqual(to_linux["services"]["rustfs"]["ports"], ["127.0.0.1:29000:9000"])
        self.assertTrue(mg.internal_endpoint_preserved(orbstack, to_linux))

    def test_dl53_bridge_consumer_keeps_the_compose_service_endpoint(self):
        before = load_compose("macos-orbstack-storage-only-compose.yml")
        before["services"]["s3-worker"] = {
            "image": "genedna/mega2:latest",
            "environment": {"S3_ENDPOINT": "http://rustfs:9000",
                            "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://rustfs:9000"},
        }
        after = mg.rewrite_compose_topology(
            before, source_platform="macos-orbstack", target_platform="linux-docker", project="mega2",
        )
        worker = after["services"]["s3-worker"]["environment"]
        self.assertEqual(worker["S3_ENDPOINT"], "http://rustfs:9000")
        self.assertEqual(worker["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")
        self.assertEqual(after["services"]["mega2"]["environment"]
                         ["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://127.0.0.1:29000")
        self.assertTrue(mg.internal_endpoint_preserved(before, after))

    def test_dl53_internal_endpoint_preserved_is_not_tautological(self):
        before = load_compose("linux-megaui-compose.yml")
        after = mg.rewrite_compose_topology(
            before, source_platform="linux-docker", target_platform="macos-orbstack", project="mega2",
        )
        self.assertTrue(mg.internal_endpoint_preserved(before, after))
        host_claim = clone(after)
        host_claim["services"]["mega2"]["network_mode"] = "host"
        self.assertFalse(mg.internal_endpoint_preserved(before, host_claim))
        wrong_value = clone(after)
        wrong_value["services"]["mega2"]["environment"][
            "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"] = "http://127.0.0.1:29001"
        self.assertFalse(mg.internal_endpoint_preserved(before, wrong_value))
        dropped = clone(after)
        del dropped["services"]["megaui-next"]["environment"]["S3_ENDPOINT"]
        self.assertFalse(mg.internal_endpoint_preserved(before, dropped))
        bad_platform = clone(after)
        bad_platform["x-rustfs-topology"]["platform"] = "linux-docker"
        self.assertFalse(mg.internal_endpoint_preserved(before, bad_platform))
        bad_public = clone(after)
        bad_public["x-rustfs-topology"]["public_endpoint"] = "http://elsewhere.test:9000"
        self.assertFalse(mg.internal_endpoint_preserved(before, bad_public))
        self.assertFalse(mg.internal_endpoint_preserved(before, {"services": {}}))

    def test_dl53_recorded_or_unknown_platform_is_refused(self):
        before = load_compose("linux-megaui-compose.yml")
        after = mg.rewrite_compose_topology(
            before, source_platform="linux-docker", target_platform="macos-orbstack", project="mega2",
        )
        with self.assertRaises(mg.MigrateError) as caught:
            mg.rewrite_compose_topology(
                after, source_platform="linux-docker", target_platform="macos-orbstack", project="mega2",
            )
        self.assertEqual(caught.exception.code, "PLATFORM_MISMATCH")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.rewrite_compose_topology({"services": {}}, source_platform="linux-docker",
                                        target_platform="macos-orbstack", project="mega2")
        self.assertEqual(caught.exception.code, "RUSTFS_INTERNAL_ENDPOINT")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.rewrite_compose_topology(before, source_platform="plan9", target_platform="macos-orbstack",
                                        project="mega2")
        self.assertEqual(caught.exception.code, "PLATFORM_UNSUPPORTED")


class D53IndexRemapTests(D53IsolatedCase):
    def test_dl53_index_authenticates_raw_bytes_and_selects_the_real_arm64_child(self):
        document = index_document()
        inputs = index_inputs(document)
        resolved = mg.resolve_index_platform(inputs["index_document"], index_digest=inputs["index_digest"],
                                             recorded_index_digest=inputs["recorded_index_digest"],
                                             target_arch="arm64")
        self.assertEqual(resolved["digest"], "sha256:" + "2" * 64)
        self.assertEqual(resolved["platform"]["architecture"], "arm64")
        self.assertEqual(resolved["platform"]["source"], "index")
        self.assertEqual(resolved["index_digest"], inputs["index_digest"])
        self.assertEqual(mg.normalize_arch("aarch64"), "arm64")
        for kwargs in (
            {"index_digest": None, "recorded_index_digest": None},
            {"index_digest": "sha256:" + "b" * 64, "recorded_index_digest": inputs["index_digest"]},
            {"index_digest": inputs["index_digest"], "recorded_index_digest": None},
        ):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.resolve_index_platform(inputs["index_document"], target_arch="arm64", **kwargs)
            self.assertEqual(caught.exception.code, "MANIFEST_INDEX_MISMATCH")

    def test_dl53_tampered_index_or_missing_linux_descriptor_fails_closed(self):
        document = index_document()
        inputs = index_inputs(document)
        document["manifests"][1]["digest"] = "sha256:" + "e" * 64
        with self.assertRaises(mg.MigrateError) as caught:
            mg.resolve_index_platform(mg.canonical_index_bytes(document), index_digest=inputs["index_digest"],
                                      recorded_index_digest=inputs["recorded_index_digest"], target_arch="arm64")
        self.assertEqual(caught.exception.code, "MANIFEST_INDEX_MISMATCH")
        no_os = index_document(("arm64",))
        del no_os["manifests"][0]["platform"]["os"]
        inputs = index_inputs(no_os)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.resolve_index_platform(inputs["index_document"], index_digest=inputs["index_digest"],
                                      recorded_index_digest=inputs["recorded_index_digest"], target_arch="arm64")
        self.assertEqual(caught.exception.code, "MANIFEST_PLATFORM_MISSING")
        with self.assertRaises(mg.MigrateError) as caught:
            mg.resolve_index_platform(inputs["index_document"], index_digest=inputs["index_digest"],
                                      recorded_index_digest=inputs["recorded_index_digest"], target_arch="riscv64")
        self.assertEqual(caught.exception.code, "PLATFORM_UNSUPPORTED")

    def test_dl53_missing_architecture_requires_a_complete_explicit_map(self):
        single = index_document(("amd64",))
        inputs = index_inputs(single)
        with self.assertRaises(mg.MigrateError) as caught:
            mg.resolve_index_platform(inputs["index_document"], index_digest=inputs["index_digest"],
                                      recorded_index_digest=inputs["recorded_index_digest"], target_arch="arm64")
        self.assertEqual(caught.exception.code, "MANIFEST_PLATFORM_MISSING")
        mapped = mg.resolve_index_platform(inputs["index_document"], index_digest=inputs["index_digest"],
                                           recorded_index_digest=inputs["recorded_index_digest"],
                                           target_arch="arm64", map_image="mega2/rustfs@sha256:" + "c" * 64)
        self.assertEqual(mapped["digest"], "sha256:" + "c" * 64)
        self.assertEqual(mapped["platform"]["os"], "linux")
        self.assertEqual(mapped["platform"]["source"], "map-image")
        self.assertEqual(mapped["index_child_digest"], None)
        self.assertEqual(mapped["index_digest"], inputs["recorded_index_digest"])
        port_map = mg.validate_map_image("registry.local:5000/mega2/rustfs@sha256:" + "c" * 64)
        self.assertEqual(port_map["registry"], "registry.local:5000")
        self.assertEqual(port_map["repository"], "mega2/rustfs")
        for bad in ("mega2/rustfs:latest", "bad repo@sha256:" + "c" * 64,
                    "mega2//rustfs@sha256:" + "c" * 64,
                    "localhost:notaport/rustfs@sha256:" + "c" * 64,
                    "mega2/rustfs@sha256:" + "c" * 64 + "\n",
                    "mega2/rustfs@md5:" + "c" * 64):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.validate_map_image(bad)
            self.assertEqual(caught.exception.code, "MAP_IMAGE_INVALID")

    def test_dl53_map_image_is_accepted_by_the_parser_and_migrate_cli(self):
        mapped = "mega2/rustfs@sha256:" + "c" * 64
        for argv in (["import", "--intent=drill", "drill.tar", "--map-image", mapped],
                     ["import", "--intent=drill", "drill.tar", "--map-image=" + mapped]):
            self.assertEqual(mg.parse_migrate_args(argv)["map_image"], mapped)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"})
            single = index_document(("amd64",))
            drivers = drill_drivers(root, target_arch="arm64", **index_inputs(single))
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=drill", str(archive), "--map-image", mapped],
                                out=out, err=err, drivers=drivers)
            self.assertEqual(rc, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertEqual(result["platform"]["digest"], "sha256:" + "c" * 64)
            self.assertEqual(result["platform"]["platform"]["source"], "map-image")
            self.assertIn("@sha256:" + "c" * 64, result["verify_clone"]["services"]["mega2-verify-clone"]["image"])

    def test_dl53_archive_metadata_and_passphrase_file_drive_the_public_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            document = index_document()
            inputs = index_inputs(document)
            linux = load_compose("linux-megaui-compose.yml")
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"}, header={
                "index_document": document,
                "index_digest": inputs["index_digest"],
                "recorded_index_digest": inputs["recorded_index_digest"],
                "target_arch": "arm64",
                "compose": linux,
                "source_platform": "linux-docker",
                "target_platform": "macos-orbstack",
            })
            secret = root / "passphrase.txt"
            secret.write_text(PASSPHRASE.decode("utf-8") + "\n", encoding="utf-8")
            secret.chmod(0o600)
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(
                ["import", "--intent=drill", str(archive), "--passphrase-file", str(secret)],
                out=out, err=err,
                drivers=drill_drivers(root, target_arch="arm64"),
            )
            self.assertEqual(rc, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertEqual(result["platform"]["digest"], "sha256:" + "2" * 64)
            self.assertEqual(result["compose"]["x-rustfs-topology"]["platform"], "macos-orbstack")
            self.assertEqual(result["compose"]["services"]["mega2"]["ports"], ["127.0.0.1:9000:9000"])
            self.assertEqual(result["verify_clone"]["services"]["mega2-verify-clone"]["environment"]
                             ["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                             "http://mega2-rustfs.orb.local:9000")
            self.assertIn("sha256:" + "2" * 64, result["verify_clone"]["services"]["mega2-verify-clone"]["image"])

    def test_dl53_cross_platform_import_without_index_or_map_fails_closed(self):
        drivers = {"target_arch": "arm64", "source_platform": "linux-docker",
                   "target_platform": "macos-orbstack"}
        with self.assertRaises(mg.MigrateError) as caught:
            mg.prepare_drill_migration({}, drivers)
        self.assertEqual(caught.exception.code, "MANIFEST_INDEX_MISMATCH")
        digest = "sha256:" + "9" * 64
        with self.assertRaises(mg.MigrateError) as caught:
            mg.prepare_drill_migration({}, dict(drivers, recorded_index_digest=digest))
        self.assertEqual(caught.exception.code, "MANIFEST_INDEX_MISMATCH")
        mapped = "mega2/rustfs@sha256:" + "c" * 64
        prepared = mg.prepare_drill_migration({}, dict(drivers, recorded_index_digest=digest,
                                                       map_image=mapped))
        self.assertEqual(prepared["image"], mapped)
        self.assertEqual(prepared["_dl53_prepared"]["platform"]["digest"], "sha256:" + "c" * 64)
        self.assertEqual(prepared["_dl53_prepared"]["platform"]["index_digest"], digest)
        parsed = mg.drill_drivers_from_archive(
            {"header": {"bundle_kind": "drill", "target_arch": "amd64"}}, {"target_arch": "arm64"})
        self.assertEqual(parsed["target_arch"], "arm64")
        self.assertEqual(parsed["archive_target_arch"], "amd64")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"},
                                  header={"target_arch": "amd64"})
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=drill", str(archive)], out=out, err=err,
                                drivers=drill_drivers(root, target_arch="arm64"))
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MANIFEST_INDEX_MISMATCH")
            rc = mg.migrate_cli(["import", "--intent=drill", str(archive), "--map-image", mapped],
                                out=out, err=err,
                                drivers=drill_drivers(Path(tmp) / "mapped", target_arch="arm64"))
            self.assertEqual(rc, 0, err.getvalue())
            self.assertIn("@sha256:" + "c" * 64,
                          json.loads(out.getvalue())["verify_clone"]["services"]["mega2-verify-clone"]["image"])

    def test_dl53_drill_export_writes_platform_and_index_metadata_into_the_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backup = backup_archive(root / "backup.tar.gz")
            out_dir = root / "export"
            out_dir.mkdir()
            document = index_document()
            inputs = index_inputs(document)
            payload_buffer = io.BytesIO()
            with tarfile.open(fileobj=payload_buffer, mode="w") as archive:
                body = b'{"data": true}'
                info = tarfile.TarInfo("payload/var/lib/mega2/data.txt")
                info.size = len(body)
                info.mode = 0o600
                archive.addfile(info, io.BytesIO(body))
            metadata = dict(inputs, index_document=document,
                            compose=load_compose("linux-megaui-compose.yml"),
                            source_platform="linux-docker", target_platform="macos-orbstack",
                            image="genedna/mega2@sha256:" + "1" * 64)
            result = mg.run_drill_export(
                options={"intent": "drill", "from_backup": str(backup)}, out_dir=out_dir,
                project="mega2", passphrase=PASSPHRASE, master_salt=b"m" * 16, enc_salt=b"e" * 8,
                payload=payload_buffer.getvalue(), export_metadata=metadata,
            )
            self.assertTrue(result["ok"])
            envelope = json.loads((out_dir / mg.EXPORT_BUNDLE_MEMBER).read_text(encoding="utf-8"))
            header = envelope["header"]
            self.assertEqual(header["project"], "mega2")
            self.assertEqual(header["source_platform"], "linux-docker")
            self.assertEqual(header["target_platform"], "macos-orbstack")
            self.assertEqual(header["index_document"], document)
            self.assertEqual(header["recorded_index_digest"], inputs["recorded_index_digest"])
            self.assertEqual(header["image"], metadata["image"])
            drivers = mg.drill_drivers_from_archive(envelope, {"target_arch": "arm64"})
            prepared = mg.prepare_drill_migration({}, dict(drivers, passphrase=PASSPHRASE))
            self.assertEqual(prepared["_dl53_prepared"]["platform"]["digest"], "sha256:" + "2" * 64)
            self.assertEqual(prepared["_dl53_prepared"]["compose"]["x-rustfs-topology"]["platform"],
                             "macos-orbstack")

    def test_dl53_missing_child_refuses_before_restore_even_with_retain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"})
            work = root / "work"
            drivers = drill_drivers(root, target_arch="arm64", **index_inputs(index_document(("amd64",))))
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_drill_import({"archive": str(archive), "drill_policy": "retain"}, drivers=drivers)
            self.assertEqual(caught.exception.code, "MANIFEST_PLATFORM_MISSING")
            self.assertFalse(work.exists())
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=drill", str(archive)], out=out, err=err,
                                drivers=dict(drivers, drill_policy="retain"))
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "MANIFEST_PLATFORM_MISSING")
            self.assertFalse(work.exists())
            self.assertEqual(sorted((root / "runs").glob("*.json")), [])


class D53IntranetDrillTests(D53IsolatedCase):
    def _intranet_drivers(self, root, **overrides):
        archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"})
        drivers = drill_drivers(
            root, target_arch="arm64", archive=str(archive),
            compose=load_compose("linux-megaui-compose.yml"),
            source_platform="linux-docker", target_platform="macos-orbstack",
            network_probe=lambda: {"public": False, "internal": True},
            **index_inputs(index_document())
        )
        drivers.update(overrides)
        return archive, drivers

    def test_dl53_intranet_drill_uses_one_authenticated_isolated_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive, drivers = self._intranet_drivers(root)
            result = mg.run_intranet_drill({"archive": str(archive)}, drivers=drivers)
            self.assertTrue(result["ok"])
            self.assertEqual(result["verify_clone"], result["intranet"]["compose"])
            service = result["verify_clone"]["services"]["mega2-verify-clone"]
            self.assertEqual(service["environment"]["MEGA2_OFFLINE"], "1")
            self.assertEqual(service["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"],
                             "http://rustfs:9000")
            self.assertEqual(service["environment"]["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"],
                             "http://mega2-rustfs.orb.local:9000")
            self.assertIn("sha256:" + "2" * 64, service["image"])
            self.assertTrue(mg.verify_clone_is_isolated(result["verify_clone"]))
            self.assertEqual(result["outbox"]["before"]["rows"], 1)
            self.assertEqual(result["outbox"]["worker"]["cycles"], 1)
            captured = drivers["_captured"]
            self.assertEqual(len(captured), 1)
            started = captured[0]["services"]["mega2-verify-clone"]
            self.assertEqual(started["environment"]["MEGA2_OFFLINE"], "1")
            self.assertTrue(captured[0]["networks"]["verify-clone-internal"]["internal"])
            self.assertEqual(started["volumes"],
                             ["%s:/var/lib/mega2:rw" % result["restore_root"]])
            self.assertNotIn("volumes", service)
            for probe in ({"internal": True}, {"public": True, "internal": True}, {"public": False, "internal": 1}):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.assert_offline_network(probe)
                self.assertEqual(caught.exception.code, "DRILL_NETWORK_NOT_ISOLATED")

    def test_dl53_intranet_drill_requires_a_probe_and_a_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive, drivers = self._intranet_drivers(root)
            drivers.pop("network_probe")
            with mock.patch.object(mg.shutil, "which", return_value=None):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_intranet_drill({"archive": str(archive)}, drivers=drivers)
            self.assertEqual(caught.exception.code, "DRILL_NETWORK_PROBE_REQUIRED")
            for probe in ({"internal": True}, {"public": True, "internal": True}):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.assert_offline_network(probe)
                self.assertEqual(caught.exception.code, "DRILL_NETWORK_NOT_ISOLATED")

    def test_dl53_intranet_cli_routes_the_header_and_runs_the_runtime_probe(self):
        def make_runner(public_ok):
            calls = []

            def runner(argv):
                calls.append(list(argv))
                failing = 7 if ("https://example.com/" in argv[-1] and not public_ok) else 0
                return {"returncode": failing, "stdout": "", "stderr": ""}

            return runner, calls

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            linux = load_compose("linux-megaui-compose.yml")
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"},
                                  header={"intranet": True, "compose": linux,
                                          "source_platform": "linux-docker",
                                          "target_platform": "macos-orbstack"})
            secret = root / "passphrase.txt"
            secret.write_text(PASSPHRASE.decode("utf-8") + "\n", encoding="utf-8")
            secret.chmod(0o600)
            runner, calls = make_runner(public_ok=False)
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(
                ["import", "--intent=drill", str(archive), "--passphrase-file", str(secret)],
                out=out, err=err,
                drivers=drill_drivers(root, target_arch="arm64", probe_runner=runner,
                                      **index_inputs(index_document())),
            )
            self.assertEqual(rc, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertIn("intranet", result)
            self.assertEqual(result["intranet"]["public"], False)
            self.assertEqual(result["intranet"]["internal"], True)
            service = result["intranet"]["compose"]["services"]["mega2-verify-clone"]
            self.assertEqual(service["environment"]["MEGA2_OFFLINE"], "1")
            self.assertTrue(result["intranet"]["compose"]["networks"]["verify-clone-internal"]["internal"])
            self.assertEqual(len(calls), 2)
            for call in calls:
                self.assertIn("--network", call)
                self.assertIn("mega2_verify-clone-internal", call)
                self.assertIn(service["image"], call)
            self.assertTrue(any("rustfs:9000" in call[-1] for call in calls))
            bad_runner, _calls = make_runner(public_ok=True)
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(
                ["import", "--intent=drill", str(archive), "--passphrase-file", str(secret)],
                out=out, err=err,
                drivers=drill_drivers(root / "public", target_arch="arm64", probe_runner=bad_runner,
                                      **index_inputs(index_document())),
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_NETWORK_NOT_ISOLATED")


class D53DrillGuardTests(D53IsolatedCase):
    def test_dl53_drill_import_still_requires_both_outbox_drivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"})
            drivers = drill_drivers(root)
            for missing in ("pg", "start_outbox_worker"):
                partial = dict(drivers)
                partial.pop(missing)
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.run_drill_import({"archive": str(archive)}, drivers=partial)
                self.assertEqual(caught.exception.code, "VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED")

    def test_dl53_restore_keeps_the_collision_refusal_and_the_archived_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "workspace"
            payload = workspace / "payload" / "var" / "lib" / "mega2"
            payload.mkdir(parents=True)
            secret = payload / "secret.txt"
            secret.write_text("secret", encoding="utf-8")
            os.chmod(secret, 0o600)
            script = payload / "run.sh"
            script.write_text("#!/bin/sh\n", encoding="utf-8")
            os.chmod(script, 0o755)
            target = root / "target"
            (target / "keep").mkdir(parents=True)
            (target / "keep" / "old.txt").write_text("old", encoding="utf-8")
            with self.assertRaises(mg.MigrateError) as caught:
                mg.restore_drill_workspace(workspace, target_root=target)
            self.assertEqual(caught.exception.code, "DRILL_RESTORE_DESTINATION_EXISTS")
            self.assertEqual((target / "keep" / "old.txt").read_text(encoding="utf-8"), "old")
            fresh = root / "fresh"
            restored = mg.restore_drill_workspace(workspace, target_root=fresh)
            root_dir = Path(restored["payload_root"])
            self.assertEqual((root_dir / "secret.txt").stat().st_mode & 0o777, 0o600)
            self.assertEqual((root_dir / "run.sh").stat().st_mode & 0o777, 0o755)


class D53TargetCaTests(D53IsolatedCase):
    def test_dl53_target_external_ca_pair_is_verified_before_any_leaf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            state = tg.verify_target_external_ca(ca)
            self.assertEqual(tg.CA_MIN_DAYS, 398)
            self.assertEqual(tg.TARGET_LEAF_DAYS, 397)
            self.assertTrue(state["public_key"].startswith("-----BEGIN PUBLIC KEY-----"))
            self.assertGreaterEqual(state["remaining_days"], tg.CA_MIN_DAYS)
            other = foreign_ca(root)
            (ca / "key.pem").write_bytes((other / "key.pem").read_bytes())
            (ca / "key.pem").chmod(0o600)
            with self.assertRaises(Exception) as caught:
                tg.verify_target_external_ca(ca)
            self.assertIn("TLS_CA_KEY_MISMATCH", str(caught.exception))
            extra = make_ca(root / "extra")
            (extra / "spare.key").write_bytes(b"not-a-key")
            with self.assertRaises(Exception) as caught:
                tg.verify_target_external_ca(extra)
            self.assertIn("TLS_CA_KEY_CONFLICT", str(caught.exception))
            short = short_lived_ca(root / "short")
            with contextlib.redirect_stderr(io.StringIO()) as warning:
                with self.assertRaises(Exception) as caught:
                    tg.verify_target_external_ca(short)
            self.assertEqual(getattr(caught.exception, "code", None), "TLS_CA_RENEWAL_BLOCKED")
            payload = json.loads(warning.getvalue())["warning"]
            self.assertEqual(payload["code"], "TLS_CA_EXPIRY_WARNING")
            self.assertEqual(payload["required_days"], 398)
            self.assertLess(payload["remaining_days"], 398)
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(Exception) as caught:
                    tg.issue_target_leaf_cert(short, out_dir=root / "short-leaf", bind="127.0.0.1")
            self.assertEqual(getattr(caught.exception, "code", None), "TLS_CA_RENEWAL_BLOCKED")
            self.assertFalse((root / "short-leaf").exists())

    def test_dl53_target_leaf_certificate_is_397_days_with_the_bound_san(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            leaf = tg.issue_target_leaf_cert(ca, out_dir=root / "leaf", bind="127.0.0.1",
                                            dns="mega2.example.test")
            self.assertEqual(leaf["days"], 397)
            self.assertAlmostEqual(leaf["remaining_days"], 397.0, delta=0.1)
            self.assertEqual(leaf["san"], "IP:127.0.0.1,DNS:mega2.example.test")
            self.assertEqual(Path(leaf["key"]).stat().st_mode & 0o777, 0o600)
            decoded = tg.ssl._ssl._test_decode_cert(leaf["cert"])
            self.assertIn(("DNS", "mega2.example.test"), decoded["subjectAltName"])
            with mock.patch.object(tg, "TARGET_LEAF_DAYS", 30):
                shorter = tg.issue_target_leaf_cert(ca, out_dir=root / "leaf-30", bind="127.0.0.1")
                self.assertEqual(shorter["days"], 30)
            for days in (9000, 0, -1):
                with self.assertRaises(Exception) as caught:
                    tg.issue_target_leaf_cert(ca, out_dir=root / "capped", bind="127.0.0.1", days=days)
                self.assertEqual(getattr(caught.exception, "code", None), "TLS_ARGUMENT_INVALID")
            self.assertFalse((root / "capped").exists())

    def test_dl53_failed_reissue_preserves_the_previous_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            out = root / "leaf"
            tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            before = {name: (out / name).read_bytes() for name in ("key.pem", "server.crt")}
            real_openssl = tg._openssl

            def fail_staging(code, *args):
                if args and args[0] == "req" and "-newkey" in args:
                    raise OSError("stage failed")
                return real_openssl(code, *args)

            with mock.patch.object(tg, "_openssl", side_effect=fail_staging):
                with self.assertRaises(OSError):
                    tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            after = {name: (out / name).read_bytes() for name in ("key.pem", "server.crt")}
            self.assertEqual(after, before)
            with self.assertRaises(Exception):
                tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1", dns="ok.test,DNS:evil.test")
            self.assertEqual({name: (out / name).read_bytes() for name in before}, before)
            self.assertEqual(no_swap_leftovers(out.parent), [])

    def test_dl53_reissue_parent_fsync_failure_keeps_the_previous_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            out = root / "leaf"
            tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            before = {name: (out / name).read_bytes() for name in ("key.pem", "server.crt")}
            real_fsync = tg._fsync_path

            def fail_parent_fsync(path):
                if Path(path) == out.parent:
                    raise OSError("parent fsync failed")
                return real_fsync(path)

            with mock.patch.object(tg, "_fsync_path", side_effect=fail_parent_fsync):
                with self.assertRaises(OSError):
                    tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1", dns="reissued.test")
            after = {name: (out / name).read_bytes() for name in ("key.pem", "server.crt")}
            self.assertEqual(after, before)
            self.assertEqual(no_swap_leftovers(out.parent), [])
            refreshed = tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1", dns="reissued.test")
            self.assertEqual(refreshed["days"], 397)
            self.assertNotEqual((out / "server.crt").read_bytes(), before["server.crt"])

    def test_dl53_interrupted_swap_is_reconciled_on_the_next_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            out = root / "leaf"
            tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            before = {name: (out / name).read_bytes() for name in ("key.pem", "server.crt")}
            paths = tg._target_leaf_paths(out)
            stage = out.parent / ".target-leaf-stage-crash"
            stage.mkdir()
            paths["journal"].write_text(json.dumps(
                {"version": 1, "out": str(out), "stage": str(stage), "backup": str(paths["backup"])}),
                encoding="utf-8")
            os.replace(str(out), str(paths["backup"]))
            self.assertFalse(out.exists())
            real_openssl = tg._openssl

            def fail_staging(code, *args):
                if args and args[0] == "req" and "-newkey" in args:
                    raise OSError("stage failed")
                return real_openssl(code, *args)

            with mock.patch.object(tg, "_openssl", side_effect=fail_staging):
                with self.assertRaises(OSError):
                    tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            self.assertTrue(out.is_dir())
            self.assertEqual({name: (out / name).read_bytes() for name in before}, before)
            self.assertFalse(stage.exists())
            self.assertFalse(paths["backup"].exists())
            self.assertFalse(paths["journal"].exists())
            refreshed = tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1", dns="after-crash.test")
            self.assertEqual(refreshed["days"], 397)
            self.assertNotEqual((out / "server.crt").read_bytes(), before["server.crt"])
            self.assertEqual(no_swap_leftovers(out.parent), [])

    def test_dl53_leaf_output_cannot_alias_the_signing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            before = (ca / "key.pem").read_bytes()
            with self.assertRaises(Exception):
                tg.issue_target_leaf_cert(ca, out_dir=ca, bind="127.0.0.1")
            self.assertEqual((ca / "key.pem").read_bytes(), before)
            self.assertTrue((ca / "ca.crt").is_file())

    def test_dl53_mismatched_ca_writes_zero_leaf_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            other = foreign_ca(root)
            (ca / "key.pem").write_bytes((other / "key.pem").read_bytes())
            (ca / "key.pem").chmod(0o600)
            out = root / "leaf"
            with self.assertRaises(Exception):
                tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            self.assertFalse((out / "server.crt").exists())
            self.assertFalse((out / "key.pem").exists())

    def test_dl53_shell_adapter_issues_a_leaf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            command = (
                'source "$1"; dl_target_leaf_cert issue-target-leaf --ca-dir "$2" '
                '--out-dir "$3" --bind 127.0.0.1 --dns mega2.example.test'
            )
            run = subprocess.run(
                ["bash", "-c", command, "dl53", str(ROOT / "scripts/deploy_local/sh_40_ops.sh"),
                 str(ca), str(root / "leaf")],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            payload = json.loads(run.stdout)
            self.assertEqual(payload["days"], 397)
            self.assertTrue((root / "leaf" / "server.crt").is_file())
            self.assertEqual((root / "leaf" / "key.pem").stat().st_mode & 0o777, 0o600)
            capped = subprocess.run(
                ["bash", "-c", command + " --days 9000", "dl53",
                 str(ROOT / "scripts/deploy_local/sh_40_ops.sh"), str(ca), str(root / "leaf-capped")],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertEqual(capped.returncode, 2)
            self.assertEqual(json.loads(capped.stderr)["error"]["code"], "TLS_ARGUMENT_INVALID")
            self.assertFalse((root / "leaf-capped").exists())


class D53GateTests(D53IsolatedCase):
    def test_dl53_prepare_target_and_cutover_clis_stay_closed(self):
        for argv, code in (
            (["prepare-target"], "MIGRATE_TARGET_NOT_YET_ENABLED"),
            (["revoke-cutover"], "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED"),
            (["cutover"], "MIGRATE_CUTOVER_NOT_YET_ENABLED"),
        ):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], code)


if __name__ == "__main__":
    unittest.main()
