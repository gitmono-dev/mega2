"""DL-53: shipped topology fields, authenticated index remap, isolated drill and CA recovery."""
import io
import json
import os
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
from tests import test_migrate_drill_ledger_and_cli_unlock as drill_tests

PASSPHRASE = b"drill-passphrase"
KDF_ITERS = 600000
ROOT = Path(__file__).resolve().parents[2]


def drill_drivers(work_root, **kwargs):
    return dict(work_root=str(work_root), kdf_iters=KDF_ITERS,
                expected_generation=3, **drill_tests.CloneSite().drivers(**kwargs))


def compose_doc(platform="linux-docker", project="mega2"):
    orb = platform == "macos-orbstack"
    internal = "http://rustfs:9000" if orb else "http://127.0.0.1:29000"
    public = "http://%s-rustfs.orb.local:9000" % project if orb else "http://127.0.0.1:29000"
    rustfs = {"environment": {"RUSTFS_ADDRESS": "0.0.0.0:9000"}}
    if orb:
        rustfs["container_name"] = project + "-rustfs"
    else:
        rustfs["ports"] = ["127.0.0.1:29000:9000"]
    return {
        "services": {
            "rustfs": rustfs,
            "mega2": {
                "command": ["mega2", "--host", "0.0.0.0" if orb else "127.0.0.1", "-p", "8000" if orb else "9000"],
                **({"ports": ["127.0.0.1:9000:8000"]} if orb else {"network_mode": "host"}),
                "environment": {
                    "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": internal,
                    "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL": public,
                }
            },
            "megaui-next": {
                **({"ports": ["127.0.0.1:7001:7001"]} if orb else {"network_mode": "host"}),
                "environment": {
                    "PORT": "7001",
                    "S3_ENDPOINT": internal,
                    "S3_PUBLIC_URL": public + "/mega2",
                }
            },
        },
        "x-rustfs-topology": {"platform": platform, "project": project},
    }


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
        header_fields=dict({"bundle_kind": "drill", "source_generation": 3, "project": "mega2"}, **(header or {})),
    )
    return mg.write_bundle_archive(Path(root) / "drill.tar", envelope)


def make_ca(root):
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    tg._issue_ca(root, root / "ca")
    return root / "ca"


def foreign_ca(root):
    foreign = Path(root) / "foreign"
    foreign.mkdir(mode=0o700)
    tg._issue_ca(foreign, foreign / "ca")
    return foreign / "ca"


class D53RemapAndIntranetTests(unittest.TestCase):
    def test_dl53_linux_to_orbstack_uses_shipped_fields_and_keeps_bucket_path(self):
        before = compose_doc("linux-docker")
        after = mg.rewrite_compose_topology(
            before, source_platform="linux-docker", target_platform="macos-orbstack", project="mega2",
        )
        mega2 = after["services"]["mega2"]["environment"]
        web = after["services"]["megaui-next"]["environment"]
        self.assertEqual(mega2["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")
        self.assertEqual(mega2["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"], "http://mega2-rustfs.orb.local:9000")
        self.assertEqual(web["S3_ENDPOINT"], "http://rustfs:9000")
        self.assertEqual(web["S3_PUBLIC_URL"], "http://mega2-rustfs.orb.local:9000/mega2")
        self.assertEqual(after["services"]["rustfs"]["container_name"], "mega2-rustfs")
        self.assertNotIn("ports", after["services"]["rustfs"])
        self.assertTrue(mg.internal_endpoint_preserved(before, after))

    def test_dl53_orbstack_to_linux_restores_host_endpoint_and_publication(self):
        before = compose_doc("macos-orbstack")
        after = mg.rewrite_compose_topology(
            before, source_platform="macos-orbstack", target_platform="linux-docker", project="mega2",
        )
        mega2 = after["services"]["mega2"]["environment"]
        web = after["services"]["megaui-next"]["environment"]
        self.assertEqual(mega2["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://127.0.0.1:29000")
        self.assertEqual(mega2["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"], "http://127.0.0.1:29000")
        self.assertEqual(web["S3_PUBLIC_URL"], "http://127.0.0.1:29000/mega2")
        self.assertEqual(after["services"]["rustfs"]["ports"], ["127.0.0.1:29000:9000"])
        self.assertNotIn("container_name", after["services"]["rustfs"])
        self.assertTrue(mg.internal_endpoint_preserved(before, after))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.rewrite_compose_topology({"services": {}}, source_platform="linux-docker",
                                        target_platform="macos-orbstack", project="mega2")
        self.assertEqual(caught.exception.code, "RUSTFS_INTERNAL_ENDPOINT")

    def test_dl53_index_authenticates_raw_bytes_and_selects_the_real_arm64_child(self):
        document = index_document()
        inputs = index_inputs(document)
        resolved = mg.resolve_index_platform(inputs["index_document"], index_digest=inputs["index_digest"],
                                             recorded_index_digest=inputs["recorded_index_digest"],
                                             target_arch="arm64")
        self.assertEqual(resolved["digest"], "sha256:" + "2" * 64)
        self.assertEqual(resolved["platform"]["architecture"], "arm64")
        self.assertEqual(resolved["index_digest"], inputs["index_digest"])
        self.assertEqual(mg.normalize_arch("aarch64"), "arm64")
        for kwargs in (
            {"index_digest": None, "recorded_index_digest": None},
            {"index_digest": "sha256:" + "b" * 64, "recorded_index_digest": inputs["index_digest"]},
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
        for bad in ("mega2/rustfs:latest", "bad repo@sha256:" + "c" * 64,
                    "mega2/rustfs@sha256:" + "c" * 64 + "\n"):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.validate_map_image(bad)
            self.assertEqual(caught.exception.code, "MAP_IMAGE_INVALID")

    def test_dl53_map_image_is_accepted_by_the_parser_and_migrate_cli(self):
        mapped = "mega2/rustfs@sha256:" + "c" * 64
        for argv in (["import", "--intent=drill", "drill.tar", "--map-image", mapped],
                     ["import", "--intent=drill", "drill.tar", "--map-image=" + mapped]):
            self.assertEqual(mg.parse_migrate_args(argv)["map_image"], mapped)
        with tempfile.TemporaryDirectory() as tmp:
            archive = archive_for(tmp, {"payload/var/lib/mega2/data.txt": "payload"})
            single = index_document(("amd64",))
            drivers = drill_drivers(Path(tmp) / "work", target_arch="arm64", passphrase=PASSPHRASE,
                                    **index_inputs(single))
            out, err = io.StringIO(), io.StringIO()
            rc = mg.migrate_cli(["import", "--intent=drill", str(archive), "--map-image", mapped],
                                out=out, err=err, drivers=drivers)
            self.assertEqual(rc, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertEqual(result["platform"]["digest"], "sha256:" + "c" * 64)
            self.assertIn("@sha256:" + "c" * 64, result["verify_clone"]["services"]["mega2-verify-clone"]["image"])

    def test_dl53_archive_metadata_and_passphrase_file_drive_the_public_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            document = index_document()
            inputs = index_inputs(document)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"}, header={
                "index_document": document,
                "index_digest": inputs["index_digest"],
                "recorded_index_digest": inputs["recorded_index_digest"],
                "target_arch": "arm64",
                "compose": compose_doc("linux-docker"),
                "source_platform": "linux-docker",
                # The exporter's guess about the destination is ignored.
                "target_platform": "linux-docker",
            })
            secret = root / "passphrase.txt"
            secret.write_text(PASSPHRASE.decode("utf-8") + "\n", encoding="utf-8")
            secret.chmod(0o600)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(mg, "local_platform", return_value="macos-orbstack"), \
                    mock.patch.object(mg, "local_arch", return_value="arm64"):
                rc = mg.migrate_cli(
                    ["import", "--intent=drill", str(archive), "--passphrase-file", str(secret)],
                    out=out, err=err, drivers=drill_drivers(root / "work"),
                )
            self.assertEqual(rc, 0, err.getvalue())
            result = json.loads(out.getvalue())
            self.assertEqual(result["platform"]["digest"], "sha256:" + "2" * 64)
            self.assertEqual(result["compose"]["x-rustfs-topology"]["platform"], "macos-orbstack")
            self.assertIn("sha256:" + "2" * 64, result["verify_clone"]["services"]["mega2-verify-clone"]["image"])

    def test_dl53_missing_child_refuses_before_restore_even_with_retain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"})
            work = root / "work"
            drivers = drill_drivers(work, target_arch="arm64", passphrase=PASSPHRASE,
                                    **index_inputs(index_document(("amd64",))))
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

    def test_dl53_intranet_drill_uses_one_authenticated_isolated_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"})
            inputs = index_inputs(index_document())
            target = root / "work" / "restore"
            payload = target / "var/lib/mega2"
            approved = []

            def probe(compose):
                # The probe only observes: the mount is already part of what it approves.
                service = compose["services"]["mega2-verify-clone"]
                self.assertEqual(service["volumes"], [f"{payload}:/var/lib/mega2:rw"])
                self.assertTrue(payload.is_dir())
                self.assertTrue(mg.verify_clone_is_isolated(compose))
                approved.append(json.loads(json.dumps(compose)))
                return {"public": False, "internal": True}

            drivers = drill_drivers(
                root / "work", target_arch="arm64", archive=str(archive), passphrase=PASSPHRASE,
                compose=compose_doc("linux-docker"), source_platform="linux-docker",
                target_platform="macos-orbstack",
                target_root=str(target), intranet_probe=probe, **inputs,
            )
            result = mg.run_intranet_drill({"archive": str(archive)}, drivers=drivers)
            self.assertTrue(result["ok"])
            self.assertEqual(approved, [result["verify_clone"]])
            self.assertEqual(result["outbox"]["worker"]["payload_root"], str(payload))
            self.assertEqual(result["outbox"]["before"], result["outbox"]["after"])
            self.assertEqual(result["verify_clone"], result["intranet"]["compose"])
            service = result["verify_clone"]["services"]["mega2-verify-clone"]
            self.assertEqual(service["environment"]["MEGA2_OFFLINE"], "1")
            self.assertEqual(service["environment"]["MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")
            self.assertIn("sha256:" + "2" * 64, service["image"])
            self.assertTrue(mg.verify_clone_is_isolated(result["verify_clone"]))
            for probe in ({"internal": True}, {"public": True, "internal": True}, {"public": False, "internal": 1}):
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.assert_offline_network(probe)
                self.assertEqual(caught.exception.code, "DRILL_NETWORK_NOT_ISOLATED")

    def test_dl53_importing_host_decides_the_target_platform_in_both_directions(self):
        for source, target, endpoint in (
            ("linux-docker", "macos-orbstack", "http://rustfs:9000"),
            ("macos-orbstack", "linux-docker", "http://127.0.0.1:29000"),
        ):
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(mg, "local_arch", return_value="arm64"):
                root = Path(tmp)
                raw = json.dumps(index_document(), indent=3).encode("utf-8")
                with mock.patch.object(mg, "local_platform", return_value=source):
                    header = mg.drill_export_header_metadata(metadata={
                        "compose": compose_doc(source), "index_document": raw,
                        "recorded_index_digest": "sha256:" + mg.hashlib.sha256(raw).hexdigest(),
                    })
                archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "payload"}, header=header)
                with mock.patch.object(mg, "local_platform", return_value=target):
                    result = mg.run_drill_import({"archive": str(archive)}, drivers=drill_drivers(
                        root / "work", passphrase=PASSPHRASE))
                self.assertEqual(result["compose"]["x-rustfs-topology"]["platform"], target)
                self.assertEqual(result["compose"]["services"]["mega2"]["environment"][
                    "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], endpoint)
                # The clone itself lives on a private bridge, where only the service name resolves.
                self.assertEqual(result["verify_clone"]["services"]["mega2-verify-clone"]["environment"][
                    "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"], "http://rustfs:9000")

    def test_dl53_export_keeps_the_exact_index_bytes(self):
        raw = (json.dumps(index_document(), indent=2) + "\n").encode("utf-8")
        digest = "sha256:" + mg.hashlib.sha256(raw).hexdigest()
        header = mg.drill_export_header_metadata(metadata={"index_document": raw, "recorded_index_digest": digest})
        carried = json.loads(json.dumps(header))["index_document"]
        self.assertEqual(carried.encode("utf-8"), raw)
        resolved = mg.resolve_index_platform(carried, index_digest=None, recorded_index_digest=digest,
                                             target_arch="arm64")
        self.assertEqual(resolved["digest"], "sha256:" + "2" * 64)
        for bad, recorded in ((raw + b" ", digest), (b"not json", None), (b"\xff", None)):
            with self.assertRaises(mg.MigrateError) as caught:
                mg.drill_export_header_metadata(metadata={"index_document": bad, "recorded_index_digest": recorded})
            self.assertEqual(caught.exception.code, "MANIFEST_INDEX_MISMATCH")
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "index.json"
            local.write_bytes(raw)
            self.assertEqual(mg.canonical_index_bytes(str(local)), str(local).encode("utf-8"))

    def intranet_archive(self, root, files=None, **header):
        compose = compose_doc("linux-docker")
        compose["services"]["rustfs"]["image"] = "rustfs@sha256:" + "f" * 64
        return archive_for(root, files or {"payload/var/lib/mega2/data.txt": "payload"}, header=dict(
            {"intranet": True, "compose": compose, "source_platform": "linux-docker"}, **header))

    def test_dl53_shipped_probe_builds_and_removes_its_internal_network(self):
        for public_ok, code in ((False, None), (True, "DRILL_NETWORK_NOT_ISOLATED")):
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(mg, "local_platform", return_value="linux-docker"):
                root = Path(tmp)
                archive = self.intranet_archive(root)
                live = {"network": [], "container": []}
                calls = []

                def runner(argv):
                    calls.append(argv)
                    out, rc = "", 0
                    if argv[:2] == ["network", "create"]:
                        self.assertIn("--internal", argv)
                        live["network"].append(argv[-1])
                    elif argv[:2] == ["run", "-d"]:
                        self.assertEqual(argv[argv.index("--network") + 1], live["network"][0])
                        self.assertEqual(argv[argv.index("--network-alias") + 1], "rustfs")
                        live["container"].append("peer")
                    elif argv[:2] == ["run", "--rm"]:
                        self.assertEqual(live["container"], ["peer"])
                        self.assertEqual(argv[argv.index("--network") + 1], live["network"][0])
                        rc = 0 if "rustfs:9000" in argv[-1] or public_ok else 7
                    elif argv[:2] == ["ps", "-aq"]:
                        out = "\n".join(live["container"])
                    elif argv[:2] == ["rm", "-f"]:
                        live["container"].clear()
                    elif argv[:2] == ["network", "ls"]:
                        out = "\n".join(live["network"])
                    elif argv[:2] == ["network", "rm"]:
                        self.assertEqual(live["container"], [])
                        live["network"].clear()
                    else:
                        raise AssertionError(argv)
                    return {"returncode": rc, "stdout": out, "stderr": ""}

                out, err = io.StringIO(), io.StringIO()
                rc = mg.migrate_cli(["import", "--intent=drill", str(archive)], out=out, err=err,
                                    drivers=drill_drivers(root / "work", passphrase=PASSPHRASE, probe_runner=runner,
                                                          run_id="net-1"))
                if code is None:
                    self.assertEqual(rc, 0, err.getvalue())
                    result = json.loads(out.getvalue())
                    self.assertEqual(result["intranet"]["compose"], result["verify_clone"])
                    self.assertEqual(result["intranet"]["probe"]["network"], "mega2-drill-net-1")
                else:
                    self.assertEqual(rc, 2)
                    self.assertEqual(json.loads(err.getvalue())["error"]["code"], code)
                self.assertEqual(live, {"network": [], "container": []})
                self.assertEqual(list((root / "work").glob("mega2-drill-*")), [])

    def test_dl53_only_a_measured_denial_counts_as_isolation(self):
        compose = mg.intranet_drill_compose("mega2", image="mega2@sha256:" + "a" * 64, network_name="net")

        def probe(public, internal=0):
            asked = []

            def runner(argv):
                asked.append(argv[-1])
                return {"returncode": internal if "rustfs:9000" in argv[-1] else public, "stderr": "why"}

            return mg.intranet_probe(compose, runner=runner), asked

        for code in (6, 7, 28):
            observed, asked = probe(code)
            self.assertEqual((observed["public"], observed["internal"]), (False, True), code)
            self.assertEqual(len(asked), 2)
        # An HTTP error is an answer: the network was reached.
        self.assertIs(probe(22)[0]["public"], True)
        self.assertIs(probe(7, internal=22)[0]["internal"], True)
        self.assertIs(probe(7, internal=7)[0]["internal"], False)
        # docker or curl failed to run, or failed in a way that proves neither.
        for code in (125, 126, 127, 137, 1, 2, 35, 60):
            for codes in ((code, 0), (7, code)):
                with self.assertRaises(mg.MigrateError) as caught:
                    probe(*codes)
                self.assertEqual(caught.exception.code, "DRILL_NETWORK_PROBE_REQUIRED", codes)
        with self.assertRaises(mg.MigrateError):
            mg.intranet_probe(compose, runner=lambda argv: {"stderr": ""})

    def test_dl95_a_failed_teardown_keeps_the_ledger_until_docker_is_clean(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mg, "local_platform", return_value="linux-docker"):
            root = Path(tmp)
            archive = self.intranet_archive(root)
            live = {"network": [], "container": []}
            broken = {"network rm": True}

            def runner(argv):
                out, rc = "", 0
                if argv[:2] == ["network", "create"]:
                    live["network"].append(argv[-1])
                elif argv[:2] == ["run", "-d"]:
                    live["container"].append("peer")
                elif argv[:2] == ["run", "--rm"]:
                    rc = 0 if "rustfs:9000" in argv[-1] else 7
                elif argv[:2] == ["ps", "-aq"]:
                    out = "\n".join(live["container"])
                elif argv[:2] == ["rm", "-f"]:
                    live["container"].clear()
                elif argv[:2] == ["network", "ls"]:
                    out = "\n".join(live["network"])
                elif argv[:2] == ["network", "rm"]:
                    if broken["network rm"] == "silent":
                        pass
                    elif broken["network rm"]:
                        rc = 1
                    else:
                        live["network"].clear()
                return {"returncode": rc, "stdout": out, "stderr": "daemon is restarting" if rc else ""}

            runs = root / "runs"
            drivers = drill_drivers(root / "work", passphrase=PASSPHRASE, probe_runner=runner,
                                    run_id="stuck", runs_root=str(runs))
            err = io.StringIO()
            self.assertEqual(mg.migrate_cli(["import", "--intent=drill", str(archive)], out=io.StringIO(), err=err,
                                            drivers=drivers), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], "DRILL_NETWORK_SETUP_FAILED")
            path = mg.drill_run_path(runs, "stuck")
            ledger = mg.read_drill_run(path)
            self.assertEqual((ledger["status"], ledger["docker"]), ("failed", True))
            self.assertEqual(live["network"], ["mega2-drill-stuck"])
            # Two passes: docker still refuses, then docker claims success but keeps the network.
            for state in (True, "silent"):
                broken["network rm"] = state
                with self.assertRaises(mg.MigrateError) as caught:
                    mg.drill_cleanup(runs, runner=runner)
                self.assertEqual(caught.exception.code, "DRILL_NETWORK_SETUP_FAILED")
                self.assertTrue(path.is_file())
            broken["network rm"] = False
            self.assertEqual(mg.drill_cleanup(runs, runner=runner)["cleaned"], ["stuck"])
            self.assertEqual(live, {"network": [], "container": []})
            self.assertFalse(path.exists())
            self.assertEqual([item for item in (root / "work").glob("mega2-drill-*")], [])
            self.assertEqual(mg.drill_cleanup(runs, runner=runner)["scanned"], 0)

    def test_dl95_cleanup_removes_the_docker_assets_of_a_crashed_drill(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            path = mg.plan_drill_run(runs, run_id="crashed", owner_pid=1, boot="old")
            document = mg.read_drill_run(path)
            document["docker"] = True
            mg.write_drill_run(path, document)
            calls = []
            gone = set()

            def runner(argv):
                calls.append(argv)
                kind = "network" if argv[0] == "network" else "container"
                if argv[-1] == "id-1":
                    gone.add(kind)
                listed = argv[-2] == "--filter" and kind not in gone
                return {"returncode": 0, "stdout": "id-1\n" if listed else "", "stderr": ""}

            report = mg.drill_cleanup(runs, boot="new", runner=runner)
            self.assertEqual(report["cleaned"], ["crashed"])
            label = "label=io.mega2.drill-run=crashed"
            self.assertEqual(calls, [["ps", "-aq", "--filter", label], ["rm", "-f", "id-1"],
                                     ["network", "ls", "-q", "--filter", label], ["network", "rm", "id-1"],
                                     ["ps", "-aq", "--filter", label], ["network", "ls", "-q", "--filter", label]])

    def test_dl34_refused_archives_never_reach_the_runtime(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(mg, "local_platform", return_value="linux-docker"):
            root = Path(tmp)
            calls = []

            def runner(argv):
                calls.append(argv)
                return {"returncode": 0, "stdout": "", "stderr": ""}

            def refuse(archive, **extra):
                err = io.StringIO()
                drivers = drill_drivers(root / "work", passphrase=PASSPHRASE, probe_runner=runner, **extra)
                self.assertEqual(mg.migrate_cli(["import", "--intent=drill", str(archive)],
                                                out=io.StringIO(), err=err, drivers=drivers), 2)
                self.assertFalse((root / "work").exists())
                return json.loads(err.getvalue())["error"]["code"]

            archive = self.intranet_archive(root)
            serial = json.loads(archive.read_text(encoding="utf-8"))
            for field, value in (("project", "other"), ("intranet", False), ("image", "attacker:latest")):
                forged = json.loads(json.dumps(serial))
                forged["header"][field] = value
                archive.write_text(json.dumps(forged), encoding="utf-8")
                self.assertEqual(refuse(archive), "BUNDLE_SNAPSHOT_MISMATCH")
            archive = self.intranet_archive(root, physical_identity_member=mg.EXPORT_IDENTITY_MEMBER)
            self.assertEqual(refuse(archive), "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
            archive = self.intranet_archive(root)
            self.assertEqual(refuse(archive, start_outbox_worker=None), "VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED")
            self.assertEqual(calls, [])

    def test_dl34_the_authenticated_bytes_are_the_ones_unpacked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = archive_for(root, {"payload/var/lib/mega2/data.txt": "first"})
            drivers = mg.preflight_drill_import({"archive": str(archive)}, drill_drivers(
                root / "work", passphrase=PASSPHRASE))
            archive_for(root, {"payload/var/lib/mega2/data.txt": "swapped"})
            result = mg.run_drill_import({"archive": str(archive)}, drivers=drivers)
            restored = Path(result["restore"]["payload_root"]) / "data.txt"
            self.assertEqual(restored.read_text(encoding="utf-8"), "first")

    def test_dl53_intranet_drill_requires_a_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = archive_for(tmp, {"payload/var/lib/mega2/data.txt": "payload"})
            with self.assertRaises(mg.MigrateError) as caught:
                mg.run_intranet_drill({"archive": str(archive)}, drivers={
                    "passphrase": PASSPHRASE, "work_root": str(Path(tmp) / "work"),
                })
            self.assertEqual(caught.exception.code, "DRILL_NETWORK_PROBE_REQUIRED")


class D53TargetCaTests(unittest.TestCase):
    def test_dl53_target_external_ca_pair_is_verified_before_any_leaf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            state = tg.verify_target_external_ca(ca)
            self.assertTrue(state["public_key"].startswith("-----BEGIN PUBLIC KEY-----"))
            other = foreign_ca(root)
            (ca / "key.pem").write_bytes((other / "key.pem").read_bytes())
            (ca / "key.pem").chmod(0o600)
            with self.assertRaises(Exception) as caught:
                tg.verify_target_external_ca(ca)
            self.assertIn("MISMATCH", str(caught.exception))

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


class D53GateTests(unittest.TestCase):
    def test_dl53_prepare_target_and_cutover_clis_validate_inputs(self):
        self.assertTrue(mg.MIGRATE_TARGET_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_REVOKE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        for argv, code in (
            (["prepare-target"], "SOURCE_GRANT_KEY_REQUIRED"),
            (["revoke-cutover"], "REVOKE_TARGET_REQUIRED"),
            (["cutover"], "MIGRATE_ENTRY_UNWIRED"),
        ):
            out, err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=out, err=err), 2)
            self.assertEqual(json.loads(err.getvalue())["error"]["code"], code)
            self.assertNotIn("MIGRATE_TARGET_NOT_YET_ENABLED", err.getvalue())
            self.assertNotIn("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", err.getvalue())


def write_ca(root, *, days=30, name="ca"):
    ca = Path(root) / name
    ca.mkdir(mode=0o700, parents=True)
    config = Path(root) / ("%s.cnf" % name)
    config.write_text(
        "[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n[dn]\nCN=Short CA\n"
        "[ca]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n"
        "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n",
        encoding="utf-8",
    )
    key = ca / "key.pem"
    subprocess.run(
        ["openssl", "genrsa", "-out", str(key), "2048"],
        check=True, capture_output=True,
    )
    key.chmod(0o600)
    subprocess.run(
        ["openssl", "req", "-new", "-x509", "-sha256", "-days", str(days),
         "-config", str(config), "-extensions", "ca", "-key", str(key),
         "-out", str(ca / "ca.crt")],
        check=True, capture_output=True,
    )
    (ca / "ca.crt").chmod(0o644)
    return ca


def _openssl_checked(args):
    run = subprocess.run(["openssl", *args], check=False, capture_output=True)
    if run.returncode != 0:
        raise AssertionError(run.stderr.decode("utf-8", "replace"))
    return run


def write_public_chain(root, *, bind="127.0.0.1", dns="mega2.example.test"):
    """Root -> intermediate -> leaf. Returns paths and the leaf key."""
    root = Path(root)
    work = root / "chain"
    work.mkdir(mode=0o700)
    root_key, root_crt = work / "root.key", work / "root.crt"
    inter_key, inter_crt = work / "inter.key", work / "inter.crt"
    leaf_key, leaf_crt = work / "leaf.key", work / "leaf.crt"
    _openssl_checked(["genrsa", "-out", str(root_key), "2048"])
    _openssl_checked(["req", "-new", "-x509", "-sha256", "-days", "30", "-key", str(root_key),
                      "-subj", "/CN=DL150 Root", "-out", str(root_crt)])
    _openssl_checked(["genrsa", "-out", str(inter_key), "2048"])
    _openssl_checked(["req", "-new", "-key", str(inter_key), "-subj", "/CN=DL150 Intermediate",
                      "-out", str(work / "inter.csr")])
    inter_ext = work / "inter.cnf"
    inter_ext.write_text("[v3]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n"
                         "keyUsage=critical,keyCertSign,cRLSign\n", encoding="utf-8")
    _openssl_checked(["x509", "-req", "-in", str(work / "inter.csr"), "-CA", str(root_crt),
                      "-CAkey", str(root_key), "-set_serial", "0x11", "-days", "20", "-sha256",
                      "-extfile", str(inter_ext), "-extensions", "v3", "-out", str(inter_crt)])
    _openssl_checked(["genrsa", "-out", str(leaf_key), "2048"])
    leaf_key.chmod(0o600)
    _openssl_checked(["req", "-new", "-key", str(leaf_key), "-subj", "/CN=Mega public",
                      "-out", str(work / "leaf.csr")])
    leaf_ext = work / "leaf.cnf"
    leaf_ext.write_text(
        "[v3]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\nsubjectAltName=IP:%s,DNS:%s\n" % (bind, dns),
        encoding="utf-8",
    )
    _openssl_checked(["x509", "-req", "-in", str(work / "leaf.csr"), "-CA", str(inter_crt),
                      "-CAkey", str(inter_key), "-set_serial", "0x22", "-days", "10", "-sha256",
                      "-extfile", str(leaf_ext), "-extensions", "v3", "-out", str(leaf_crt)])
    full = work / "fullchain.crt"
    full.write_bytes(leaf_crt.read_bytes() + inter_crt.read_bytes())
    direct = work / "direct.crt"
    _openssl_checked(["x509", "-req", "-in", str(work / "leaf.csr"), "-CA", str(root_crt),
                      "-CAkey", str(root_key), "-set_serial", "0x33", "-days", "10", "-sha256",
                      "-extfile", str(leaf_ext), "-extensions", "v3", "-out", str(direct)])
    return {
        "root": root_crt,
        "inter": inter_crt,
        "leaf": leaf_crt,
        "full": full,
        "direct": direct,
        "key": leaf_key,
    }


class D150TargetCaRenewalTests(unittest.TestCase):
    """DL-150: the 398-day CA floor, the multi-key conflict and the system trust mode."""

    def test_dl150_short_lived_target_ca_refuses_before_any_leaf_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = write_ca(root, days=30)
            out = root / "leaf-short"
            with self.assertRaises(Exception) as caught:
                tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            self.assertIn("TLS_CA_RENEWAL_BLOCKED", str(caught.exception))
            self.assertFalse(out.exists())
            with self.assertRaises(Exception) as caught:
                tg.target_ca_preflight(ca)
            self.assertIn("TLS_CA_RENEWAL_BLOCKED", str(caught.exception))

    def test_dl150_ca_just_below_398_days_writes_zero_leaf_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = write_ca(root, days=397)
            remaining = tg.certificate_remaining_days(ca / "ca.crt")
            self.assertLess(remaining, tg.TARGET_CA_MIN_DAYS)
            out = root / "leaf-397"
            with self.assertRaises(Exception) as caught:
                tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            self.assertIn("TLS_CA_RENEWAL_BLOCKED", str(caught.exception))
            self.assertFalse(out.exists())
            self.assertFalse((out / "server.crt").exists())

    def test_dl150_ca_at_or_above_398_days_can_issue_a_leaf(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = write_ca(root, days=400)
            remaining = tg.certificate_remaining_days(ca / "ca.crt")
            self.assertGreaterEqual(remaining, tg.TARGET_CA_MIN_DAYS)
            leaf = tg.issue_target_leaf_cert(ca, out_dir=root / "leaf-400", bind="127.0.0.1")
            self.assertEqual(leaf["days"], 397)
            self.assertTrue(Path(leaf["cert"]).is_file())

    def test_dl150_multiple_keys_conflict_refuses_before_any_leaf_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = make_ca(root)
            out = root / "leaf-conflict"
            (ca / "ca.key").write_text("decoy-key", encoding="utf-8")
            with self.assertRaises(Exception) as caught:
                tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            self.assertIn("TLS_CA_KEY_CONFLICT", str(caught.exception))
            self.assertFalse(out.exists())
            (ca / "ca.key").unlink()
            subprocess.run(["openssl", "genrsa", "-out", str(ca / "backup.pem"), "2048"],
                           check=True, capture_output=True)
            self.assertIn("backup.pem", tg.target_ca_key_conflicts(ca))
            with self.assertRaises(Exception) as caught:
                tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            self.assertIn("multi-key conflict", str(caught.exception))
            self.assertFalse(out.exists())
            (ca / "backup.pem").unlink()
            original = (ca / "key.pem").read_bytes()
            extra = root / "extra.key"
            subprocess.run(["openssl", "genrsa", "-out", str(extra), "2048"], check=True, capture_output=True)
            (ca / "key.pem").write_bytes(original + extra.read_bytes())
            (ca / "key.pem").chmod(0o600)
            with self.assertRaises(Exception):
                tg.issue_target_leaf_cert(ca, out_dir=out, bind="127.0.0.1")
            self.assertFalse(out.exists())
            (ca / "key.pem").write_bytes(original)
            (ca / "key.pem").chmod(0o600)
            (ca / "ca.pem").write_bytes((ca / "ca.crt").read_bytes())
            self.assertEqual(tg.target_ca_key_conflicts(ca), [])
            leaf = tg.issue_target_leaf_cert(ca, out_dir=root / "leaf", bind="127.0.0.1")
            self.assertEqual(leaf["days"], 397)

    def test_dl150_target_without_ca_crt_verifies_through_the_system_trust_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            chain = write_public_chain(root)
            env_cert = str(chain["root"])
            with mock.patch.dict(os.environ, {"SSL_CERT_FILE": env_cert}, clear=False):
                mode = tg.target_external_tls_mode(
                    cert_file=chain["direct"], key_file=chain["key"], bind="127.0.0.1",
                    dns="mega2.example.test",
                )
                self.assertEqual(mode["trust"], "system")
                self.assertNotIn("-CAfile", mode["verify_argv"])
                full = tg.target_external_tls_mode(
                    cert_file=chain["full"], key_file=chain["key"], bind="127.0.0.1",
                    dns="mega2.example.test",
                )
                self.assertEqual(full["trust"], "system")
                self.assertIn("-untrusted", full["verify_argv"])
                with self.assertRaises(Exception) as caught:
                    tg.target_external_tls_mode(
                        cert_file=chain["leaf"], key_file=chain["key"], bind="127.0.0.1",
                        dns="mega2.example.test",
                    )
                self.assertTrue(str(caught.exception))
            with mock.patch.dict(os.environ, {"SSL_CERT_FILE": str(root / "missing-root.crt")}, clear=False):
                with self.assertRaises(Exception):
                    tg.target_external_tls_mode(
                        cert_file=chain["direct"], key_file=chain["key"], bind="127.0.0.1",
                    )
            with self.assertRaises(Exception) as caught:
                tg.target_external_tls_mode(
                    cert_file=chain["direct"], key_file=chain["key"], bind="10.0.0.7",
                )
            self.assertIn("TLS_SAN_MISSING", str(caught.exception))
            chain["key"].chmod(0o644)
            with self.assertRaises(Exception) as caught:
                tg.target_external_tls_mode(
                    cert_file=chain["direct"], key_file=chain["key"], bind="127.0.0.1",
                )
            self.assertIn("0600", str(caught.exception))
            chain["key"].chmod(0o600)
            partial = root / "partial-ca"
            partial.mkdir(mode=0o700)
            (partial / "key.pem").write_bytes(chain["key"].read_bytes())
            (partial / "key.pem").chmod(0o600)
            with self.assertRaises(Exception) as caught:
                tg.target_external_tls_mode(
                    ca_dir=partial, cert_file=chain["direct"], key_file=chain["key"], bind="127.0.0.1",
                )
            self.assertIn("TLS_CA_INCOMPLETE", str(caught.exception))
            ca = make_ca(root / "private")
            private = tg.target_external_tls_mode(ca_dir=ca, bind="127.0.0.1")
            self.assertEqual(private["trust"], "private-ca")

    def test_dl150_prepare_target_cli_validates_inputs(self):
        self.assertTrue(mg.MIGRATE_TARGET_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_REVOKE_CUTOVER_CLI_OPEN)
        self.assertTrue(mg.MIGRATE_CUTOVER_CLI_OPEN)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(mg.migrate_cli(["prepare-target"], out=out, err=err), 2)
        self.assertEqual(json.loads(err.getvalue())["error"]["code"], "SOURCE_GRANT_KEY_REQUIRED")
        self.assertNotIn("MIGRATE_TARGET_NOT_YET_ENABLED", err.getvalue())
        with self.assertRaises(Exception) as caught:
            mg.prepare_target_preflight(drivers={"target_tls_check": tg.target_external_tls_mode})
        self.assertIn("TLS_ARGUMENT_INVALID", str(caught.exception))
        self.assertNotIn("MIGRATE_TARGET_NOT_YET_ENABLED", str(caught.exception))
        with self.assertRaises(mg.MigrateError) as caught:
            mg.prepare_target_preflight(gate_open=True, drivers={})
        self.assertEqual(caught.exception.code, "TARGET_TLS_CHECK_REQUIRED")
        self.assertNotEqual(caught.exception.code, "MIGRATE_TARGET_NOT_YET_ENABLED")
        for argv, code in (
            (["revoke-cutover"], "REVOKE_TARGET_REQUIRED"),
            (["cutover"], "MIGRATE_ENTRY_UNWIRED"),
        ):
            closed_out, closed_err = io.StringIO(), io.StringIO()
            self.assertEqual(mg.migrate_cli(argv, out=closed_out, err=closed_err), 2)
            self.assertEqual(json.loads(closed_err.getvalue())["error"]["code"], code)
            self.assertNotIn("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", closed_err.getvalue())

    def test_dl150_shell_adapters_report_floor_and_remaining_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = write_ca(root, days=400)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
            command = (
                'source "$1"; printf "floor=%s\\n" "$(dl_target_ca_floor)"; '
                'printf "days=%s\\n" "$(dl_target_ca_remaining_days "$2")"'
            )
            run = subprocess.run(
                ["bash", "-c", command, "dl150", str(ROOT / "scripts/deploy_local/sh_40_ops.sh"),
                 str(ca / "ca.crt")],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("floor=398", run.stdout)
            days = float([line for line in run.stdout.splitlines() if line.startswith("days=")][0].split("=", 1)[1])
            self.assertGreaterEqual(days, 398)

    def test_dl150_cold_bundled_helper_reuses_one_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ca = write_ca(root, days=400)
            bundle = root / "deploy-local.sh"
            bundle.write_bytes((ROOT / "deploy-local.sh").read_bytes())
            bundle.chmod(0o755)
            scratch = root / "tmp"
            scratch.mkdir(mode=0o700)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(scratch), HOME=str(root / "home"))
            (root / "home").mkdir()
            command = (
                'source "$1"; dl_target_ca_remaining_days "$2" >/dev/null; '
                'dl_target_ca_remaining_days "$2" >/dev/null; '
                'printf "runtime=%s\\n" "${SCRIPT_RUNTIME_DIR:-}"; '
                'printf "owned=%s\\n" "${DL_OWNED_RUNTIME_DIR:-}"'
            )
            run = subprocess.run(
                ["bash", "-c", command, "dl150-cold", str(bundle), str(ca / "ca.crt")],
                cwd=str(root), env=env, capture_output=True, text=True, check=False, timeout=60,
            )
            self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
            runtime = [line.split("=", 1)[1] for line in run.stdout.splitlines() if line.startswith("runtime=")][0]
            owned = [line.split("=", 1)[1] for line in run.stdout.splitlines() if line.startswith("owned=")][0]
            self.assertTrue(runtime)
            self.assertEqual(runtime, owned)
            leftovers = list(scratch.glob("deploy-local-py.*"))
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
