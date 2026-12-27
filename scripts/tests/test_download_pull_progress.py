"""DL-12 and DL-126 locked downloads and pull planning."""
import contextlib
import io
from unittest import mock
import fcntl
import json
import os
from pathlib import Path
import pty
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SCRIPTS))
from deploy_local.py import download_pull, events


class Clock:
    def __init__(self):
        self.now = 5.0

    def __call__(self):
        return self.now

    def advance(self, delta):
        self.now += delta


class DownloadPullTests(unittest.TestCase):
    def resolved_plan(self, **kwargs):
        # Supply a real candidate and inspect records for the policy matrix.
        digest = "sha256:" + "ab" * 32
        kwargs.setdefault("platform", "linux/arm64")
        evidence = {}
        definitions = {}
        for image, service in kwargs["services"].items():
            reference = image.split(":")[0] + "@" + digest
            evidence[image] = {"Os": "linux", "Architecture": "arm64", "RepoDigests": [reference]}
            definitions[service] = {"image": image if service == "mega2" and kwargs["policy"] == "missing" else reference}
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "candidate-compose.yml"
            candidate.write_text(json.dumps({"services": definitions}), encoding="utf-8")
            return download_pull.plan_pull(**kwargs, inspect=evidence, candidate=candidate)

    def test_dl12_locked_download_is_exclusive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "compose.yml"
            log_path = root / "trace.log"
            code = (
                "import os, sys, time\n"
                "sys.path.insert(0, os.environ['DL_SCRIPTS'])\n"
                "from deploy_local.py import download_pull, events\n"
                "from pathlib import Path\n"
                "root = Path(os.environ['DL_ROOT'])\n"
                "dest = root / 'compose.yml'\n"
                "log_path = root / 'trace.log'\n"
                "payload = b'services:\\n  demo: {}\\n' + os.environ['DL_BYTE'].encode() * 0\n"
                "payload = b'services:\\n  ' + os.environ['DL_BYTE'].encode() + b': {}\\n'\n"
                "def trace(word):\n"
                "    with log_path.open('a', encoding='utf-8') as handle:\n"
                "        handle.write('{0} {1} {2:.6f}\\n'.format(word, os.getpid(), time.monotonic()))\n"
                "        handle.flush()\n"
                "bus = events.EventBus(persist=False)\n"
                "download_pull.download_compose('http://example.test/compose.yml', dest, [payload], bus=bus,\n"
                "    run_id=str(os.getpid()), hold=0.25, trace=trace)\n"
            )
            env = dict(os.environ, DL_SCRIPTS=str(SCRIPTS), DL_ROOT=str(root))
            procs = [
                subprocess.Popen([sys.executable, "-I", "-B", "-W", "error", "-c", code], env=dict(env, DL_BYTE=letter))
                for letter in ("A", "B", "C")
            ]
            for proc in procs:
                self.assertEqual(proc.wait(timeout=15), 0)
            body = dest.read_bytes()
            self.assertIn(body, (
                b"services:\n  A: {}\n",
                b"services:\n  B: {}\n",
                b"services:\n  C: {}\n",
            ))
            rows = [line.split() for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([row[0] for row in rows], ["start", "end"] * 3)
            for index in range(0, 6, 2):
                self.assertEqual(rows[index][1], rows[index + 1][1])
                if index:
                    self.assertLessEqual(float(rows[index - 1][2]), float(rows[index][2]))
            self.assertTrue((root / "compose.yml.lock").is_file())

    def test_dl12_length_mismatch_keeps_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "compose.yml"
            dest.write_bytes(b"KEEP")
            os.chmod(dest, 0o644)
            sibling = Path(tmp) / "compose.yml.restore"
            sibling.write_bytes(b"SIBLING")
            before = dest.stat()
            bus = events.EventBus(persist=False)
            result = download_pull.download_compose(
                "http://example.test/compose.yml", dest, [b"short"], bus=bus, expected_length=10,
            )
            after = dest.stat()
            self.assertFalse(result["ok"])
            self.assertEqual(dest.read_bytes(), b"KEEP")
            self.assertEqual(after.st_ino, before.st_ino)
            self.assertEqual(stat.S_IMODE(after.st_mode), 0o644)
            self.assertEqual(sibling.read_bytes(), b"SIBLING")
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_dl12_compose_progress_includes_byte_rate(self):
        clock = Clock()

        def chunks():
            for chunk in (b"services:\n", b"  demo: {}\n"):
                clock.advance(0.5)
                yield chunk

        bus = events.EventBus(persist=False, clock=clock)
        with tempfile.TemporaryDirectory() as tmp:
            download_pull.download_compose(
                "https://user:tok3n@example.test/compose.yml?X-Amz-Signature=DEMO",
                Path(tmp) / "compose.yml", chunks(),
                bus=bus, clock=clock,
            )
        progress = [record for record in bus.records if record["event"].startswith("compose.")]
        self.assertGreaterEqual(len(progress), 2)
        self.assertTrue(all(record["total"] is None and "percent" not in record for record in progress))
        self.assertEqual(progress[0]["bytes_per_sec"], 20)
        self.assertTrue(all(isinstance(record["bytes_per_sec"], float) for record in progress))
        blob = json.dumps(bus.records)
        self.assertNotIn("X-Amz-Signature", blob)
        self.assertNotIn("tok3n", blob)
        self.assertNotIn("user:", blob)
        self.assertTrue(all("?" not in record["message"] for record in progress))

    def test_dl12_first_deploy_parses_sha256(self):
        digest = "sha256:" + ("ab" * 32)
        other = "sha256:" + ("cd" * 32)
        parsed = download_pull.platform_digest(
            [{"RepoDigests": ["example/mega2@" + digest], "Id": "sha256:" + ("ef" * 32),
              "Os": "linux", "Architecture": "arm64"}],
            repository="example/mega2:latest", platform="linux/arm64",
        )
        self.assertEqual(parsed, digest)
        chosen = download_pull.platform_digest(
            {"RepoDigests": ["r:5000/other@" + other, "r:5000/app@" + digest],
             "Os": "linux", "Architecture": "arm64"},
            repository="r:5000/app:v1", platform="linux/arm64",
        )
        self.assertEqual(chosen, digest)
        with self.assertRaises(ValueError):
            download_pull.platform_digest(
                {"RepoDigests": ["example/mega2@" + digest], "Os": "linux", "Architecture": "amd64"},
                repository="example/mega2", platform="linux/arm64",
            )
        with self.assertRaises(ValueError):
            download_pull.platform_digest(
                {"RepoDigests": ["example/mega2@" + digest]},
                repository="example/mega2", platform="linux/arm64",
            )

    def test_dl12_missing_policy_keeps_local_image(self):
        plan = self.resolved_plan(
            images=["example/mega2:latest", "postgres:18"],
            help_text="pull [SERVICE...]",
            policy="missing",
            local_images={"example/mega2:latest": {"platform": "linux/arm64"}},
            pinned={},
            services={"postgres:18": "db", "example/mega2:latest": "mega2"},
        )
        self.assertFalse(plan["has_policy"])
        by_image = {item["image"]: item for item in plan["items"]}
        self.assertEqual(by_image["example/mega2:latest"]["action"], "keep-local")
        self.assertIsNone(by_image["example/mega2:latest"]["argv"])
        self.assertEqual(by_image["postgres:18"]["action"], "pull")
        self.assertNotIn("--policy", by_image["postgres:18"]["argv"])
        self.assertEqual(by_image["postgres:18"]["argv"][-1], "db")

    def test_dl12_shared_layer_is_unknown(self):
        images = ["example/mega2:latest", "example/web:latest"]
        self.assertEqual(download_pull.attribute_layer("Using cache", images), "unknown")
        self.assertEqual(download_pull.attribute_layer("shared example/mega2:latest example/web:latest", images), "unknown")
        self.assertEqual(download_pull.attribute_layer("layer example/mega2:latest", images), "example/mega2:latest")

    def test_dl12_retry_exhaustion_does_not_delete_containers(self):
        seen = []

        def runner(argv):
            seen.append(list(argv))
            return False

        planned = ["docker", "compose", "--progress", "plain", "-f", "candidate-compose.yml", "pull", "mega2"]
        result = download_pull.pull_image("mega2", runner, attempts=3, argv=planned)
        self.assertFalse(result["ok"])
        self.assertFalse(result["container_delete"])
        self.assertEqual(seen, [planned, planned, planned])
        self.assertEqual(result["commands"], [planned, planned, planned])
        for argv in seen:
            self.assertNotIn("rm", argv)
            self.assertNotIn("down", argv)
            self.assertNotIn("volume", argv)
            self.assertIn("candidate-compose.yml", argv)

    def test_dl12_pinned_match_omits_pull(self):
        image = "example/mega2:latest"
        plan = self.resolved_plan(
            images=[image], help_text="pull --policy missing", policy="always",
            local_images={image: {"platform": "linux/arm64"}},
            pinned={image: {"digest": "sha256:" + "ab" * 32, "drift": False}},
            services={image: "mega2"}, platform="linux/arm64",
        )
        self.assertEqual(plan["items"][0]["action"], "omit-pull")
        self.assertIsNone(plan["items"][0]["argv"])
        drifted = self.resolved_plan(
            images=[image], help_text="pull --policy missing", policy="always",
            local_images={image: {"platform": "linux/arm64"}},
            pinned={image: {"digest": "sha256:" + "ab" * 32, "drift": True}},
            services={image: "mega2"}, platform="linux/arm64",
        )
        self.assertEqual(drifted["items"][0]["action"], "pull")
        absent = self.resolved_plan(
            images=[image], help_text="pull --policy missing", policy="always",
            local_images={},
            pinned={image: {"digest": "sha256:" + "ab" * 32, "drift": False}},
            services={image: "mega2"}, platform="linux/arm64",
        )
        self.assertEqual(absent["items"][0]["action"], "pull")

    def test_dl12_shell_download_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.yml"
            payload = b"services:\n  demo: {}\n"
            source.write_bytes(payload)
            dest = root / "dest.yml"
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp,
                       MEGA2_DEPLOY_DIR=str(root / "deploy"))
            script = ROOT / "deploy-local.sh"
            self.assertTrue(script.is_file(), script)
            run = subprocess.run(
                [str(script), "download", "--url", source.as_uri(), "--dest", str(dest)],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(dest.read_bytes(), payload)

    def test_dl12_content_length_mismatch_keeps_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "compose.yml"
            dest.write_bytes(b"KEEP_ORIG")
            bus = events.EventBus(persist=False)
            result = download_pull.download_compose(
                "http://example.test/compose.yml", dest, [b"abc"], bus=bus, content_length="10",
            )
            self.assertFalse(result["ok"])
            self.assertEqual(result["reason"], "length")
            self.assertEqual(dest.read_bytes(), b"KEEP_ORIG")
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_dl12_shell_download_with_events_reaches_download_pull(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.yml"
            payload = b"services:\n  demo: {}\n"
            source.write_bytes(payload)
            dest = root / "out" / "dest.yml"
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, MEGA2_DEPLOY_DIR=str(root / "deploy"))
            script = ROOT / "deploy-local.sh"
            run = subprocess.run(
                [str(script), "download", "--url", source.as_uri(), "--dest", str(dest), "--events"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(dest.read_bytes(), payload)
            recs = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
            self.assertTrue(any(r["event"].startswith("compose.") for r in recs))
            self.assertEqual([r["seq"] for r in recs], list(range(1, len(recs) + 1)))

    def test_dl12_legacy_never_policy_and_invalid_digest(self):
        plan = download_pull.plan_pull(
            images=["example/mega2:latest"], help_text="pull [SERVICE...]",
            policy="never", local_images={"example/mega2:latest"}, pinned={},
        )
        self.assertEqual(plan["items"][0]["action"], "keep-local")
        with self.assertRaises(ValueError):
            download_pull.plan_pull(
                images=["example/missing:latest"], help_text="pull --policy always",
                policy="never", local_images=set(), pinned={},
                services={"example/missing:latest": "mega2"},
            )
        refused = None
        try:
            download_pull.plan_pull(
                images=["app"], help_text="pull --policy always", policy="never",
                local_images={}, pinned={}, services={"app": "web"},
            )
        except ValueError as exc:
            refused = str(exc)
        self.assertTrue(refused and refused.startswith("LOCAL_IMAGE_MISSING"))
        with self.assertRaises(ValueError):
            download_pull.platform_digest([])
        with self.assertRaises(ValueError):
            download_pull.platform_digest([{"RepoDigests": ["x@sha256:" + "z" * 64]}])
        with self.assertRaises(ValueError):
            download_pull.platform_digest({"RepoDigests": [], "Id": "sha256:" + "cd" * 32})

    def test_dl12_lengths_query_service_and_plan_pull_cli(self):
        digest = "sha256:" + "ab" * 32
        image = "postgres:18"
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "compose.yml"
            dest.write_bytes(b"KEEP")
            bus = events.EventBus(persist=False, events=True)
            result = download_pull.download_compose(
                "https://example.test/demo.yml?X-Amz-Signature=DEMO", dest, [b"abc"],
                bus=bus, expected_length=3, content_length=10,
            )
            self.assertFalse(result["ok"])
            self.assertEqual(dest.read_bytes(), b"KEEP")
            self.assertEqual(list(Path(tmp).glob("*.part")), [])
            blob = json.dumps(bus.records)
            self.assertNotIn("DEMO", blob)
            self.assertNotIn("X-Amz-Signature", blob)
        self.assertEqual(
            download_pull.attribute_layer("Using cache example/app:10", ["example/app:1", "other/web:2"]),
            "unknown",
        )
        bad = self.resolved_plan(
            images=[image], help_text="", policy="always", local_images=set(),
            pinned={image: {"digest": "bad"}}, services={image: "db"},
        )
        self.assertEqual(bad["items"][0]["action"], "pull")
        self.assertNotIn("--pull", bad["up_argv"])
        self.assertEqual(bad["items"][0]["argv"][-1], "db")
        pinned = {image: {"digest": digest, "drift": False}}
        omit = self.resolved_plan(
            images=[image], help_text="pull --policy always", policy="always",
            local_images={image: {"platform": "linux/arm64"}}, pinned=pinned, services={image: "db"},
        )
        self.assertEqual(omit["items"][0]["action"], "omit-pull")
        self.assertEqual(omit["up_argv"][-2:], ["--pull", "never"])
        self.assertEqual(Path(omit["up_argv"][3]).name, "candidate-compose.yml")
        with tempfile.TemporaryDirectory() as tmp:
            pin = Path(tmp) / "pins.json"
            pin.write_text(json.dumps(pinned), encoding="utf-8")
            local = Path(tmp) / "local.json"
            local.write_text(json.dumps([image]), encoding="utf-8")
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, MEGA2_DEPLOY_DIR=str(Path(tmp) / "deploy"))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "download", "plan-pull", "--images", image,
                 "--policy", "always", "--pinned", str(pin), "--local", str(local),
                 "--services", image + "=db"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            plan = json.loads(run.stdout)
            self.assertEqual(plan["items"][0]["action"], "omit-pull")
            self.assertEqual(plan["up_argv"][-2:], ["--pull", "never"])

    def test_dl12_cli_rejects_non_mapping_bodies(self):
        script = ROOT / "deploy-local.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "dest.yml"
            dest.write_bytes(b"services:\n  keep: {}\n")
            os.chmod(dest, 0o644)
            before = dest.stat()
            for name, body in (
                ("list.yml", b"- name: demo\n"),
                ("portal.html", b"<html><body>Login: portal</body></html>\n"),
                ("text.yml", b"just: text\n"),
                ("broken.yml", b"services: [\n"),
            ):
                source = root / name
                source.write_bytes(body)
                run = subprocess.run(
                    [str(script), "download", "--url", source.as_uri(), "--dest", str(dest)],
                    cwd=str(ROOT),
                    env=dict(os.environ, TMPDIR=tmp, HOME=tmp, MEGA2_DEPLOY_DIR=str(root / "deploy")),
                    capture_output=True, text=True, check=False, timeout=180,
                )
                self.assertNotEqual(run.returncode, 0, name + run.stderr)
                self.assertEqual(dest.read_bytes(), b"services:\n  keep: {}\n")
                self.assertEqual(dest.stat().st_ino, before.st_ino)
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o644)

    def test_dl12_platform_evidence_is_required(self):
        image = "app"
        unknown = self.resolved_plan(
            images=[image], help_text="", policy="missing",
            local_images={image: {}}, pinned={}, services={image: "web"}, platform="linux/arm64",
        )
        self.assertEqual(unknown["items"][0]["action"], "pull")
        other = self.resolved_plan(
            images=[image], help_text="", policy="missing",
            local_images={image: {"platform": "linux/amd64"}}, pinned={},
            services={image: "web"}, platform="linux/arm64",
        )
        self.assertEqual(other["items"][0]["action"], "pull")
        matched = download_pull.plan_pull(
            images=[image], help_text="", policy="missing",
            local_images={image: {"platform": "linux/arm64"}}, pinned={},
            services={image: "web"}, platform="linux/arm64",
        )
        self.assertEqual(matched["items"][0]["action"], "keep-local")
        bare = self.resolved_plan(
            images=[image], help_text="", policy="missing",
            local_images={image}, pinned={}, services={image: "web"}, platform="linux/arm64",
        )
        self.assertEqual(bare["items"][0]["action"], "pull")

    def test_dl12_shipped_templates_and_leading_events(self):
        templates = sorted(ROOT.glob("*compose.yml"))
        self.assertEqual(len(templates), 4)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "download.yml"
            for template in templates:
                run = subprocess.run(
                    [str(ROOT / "deploy-local.sh"), "--events", "download", "--url",
                     template.as_uri(), "--dest", str(target)], cwd=tmp, text=True,
                    capture_output=True, timeout=180,
                )
                self.assertEqual(run.returncode, 0, template.name + run.stderr)
                self.assertEqual(target.read_bytes(), template.read_bytes())
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
                self.assertEqual(json.loads(run.stdout.splitlines()[-1])["event"], "compose.ready")

    def test_dl12_complete_yaml_before_publication(self):
        valid = b"---\nservices:\n  web:\n    command: |\n      echo 'hello'\n    ports:\n      - '80:80'\n...\n"
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "compose.yml"
            bus = events.EventBus(persist=False)
            self.assertTrue(download_pull.download_compose("file:///src", dest, [valid], bus=bus)["ok"])
            dest.chmod(0o644)
            inode = dest.stat().st_ino
            for suffix in (b"", b"  a: [\n", b'  a: "x\n', b"  a: null\n", b"  a: {}\n  a: {}\n",
                           b"  a:\n    volumes: [x\n", b"  a: {}\n---\nservices: {}\n"):
                result = download_pull.download_compose("file:///src", dest, [b"services:\n" + suffix], bus=bus)
                self.assertFalse(result["ok"], suffix)
                self.assertTrue(result["dest_unchanged"])
                self.assertEqual(dest.stat().st_ino, inode)
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o644)
                self.assertEqual(dest.read_bytes(), valid)
                self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_dl12_sync_error_reports_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dest = Path(tmp) / "dest"
            src.write_bytes(b"services:\n  web: {}\n")
            dest.write_bytes(b"original")
            before = dest.stat().st_ino
            output = io.StringIO()
            with mock.patch.object(download_pull, "_sync_dir", side_effect=OSError("sync failed")), \
                    contextlib.redirect_stdout(output):
                rc = download_pull._cli_download(["--events", "--url", src.as_uri(), "--dest", str(dest)])
            self.assertEqual(rc, 1)
            self.assertNotEqual(before, dest.stat().st_ino)
            self.assertEqual(dest.read_bytes(), src.read_bytes())
            self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["event"], "compose.durability_uncertain")
            self.assertNotIn("compose.failed", output.getvalue())

    def test_dl12_public_digest_first_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            help_file = root / "help"
            help_file.write_text("pull --policy always")
            candidate = root / "candidate-compose.yml"
            evidence = root / "inspect.json"
            image = "registry:5000/app:latest"
            digest = "sha256:" + "ab" * 32
            reference = "registry:5000/app@" + digest
            record = {"Os": "linux", "Architecture": "arm64", "RepoDigests": [reference]}
            args = [str(ROOT / "deploy-local.sh"), "download", "plan-pull", "--images", image,
                    "--services", image + "=web", "--platform", "linux/arm64", "--policy", "always",
                    "--candidate", str(candidate), "--help-text", str(help_file)]

            def invoke():
                return subprocess.run(args, cwd=tmp, text=True, capture_output=True, timeout=180)

            missing = invoke()
            self.assertEqual(missing.returncode, 2)
            self.assertIn("DIGEST_REQUIRED", missing.stderr)
            args.extend(["--inspect", str(evidence)])
            evidence.write_text(json.dumps({image: [record]}))
            candidate.write_text("services:\n  web:\n    image: other@" + digest)
            mismatch = invoke()
            self.assertEqual(mismatch.returncode, 2)
            self.assertIn("CANDIDATE_MISMATCH", mismatch.stderr)
            candidate.write_text("services:\n  web:\n    image: " + reference)
            success = invoke()
            self.assertEqual(success.returncode, 0, success.stderr)
            item = json.loads(success.stdout)["items"][0]
            self.assertEqual(item["reference"], reference)
            self.assertEqual(item["argv"], ["docker", "compose", "--progress", "plain", "-f", str(candidate),
                                            "pull", "--policy", "always", "web"])
            for bad in (dict(record, Architecture="amd64"), dict(record, RepoDigests=["other@" + digest]),
                        dict(record, RepoDigests=[reference, "registry:5000/app@sha256:" + "cd" * 32]),
                        [record, record]):
                evidence.write_text(json.dumps({image: bad}))
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(download_pull.main(args[2:]), 2)
                self.assertIn(json.loads(err.getvalue())["error"]["code"], ("PLATFORM_MISMATCH", "DIGEST_REQUIRED"))

    def test_dl12_invalid_plan_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "input.json"
            for flag, text, expected in (("--pinned", "{", "INVALID_JSON"), ("--pinned", "[]", "INVALID_PINNED"),
                                         ("--local", '"myapp:10"', "INVALID_LOCAL"), ("--local", "[1]", "INVALID_LOCAL"),
                                         ("--local", '{"app:1": "yes"}', "INVALID_LOCAL"),
                                         ("--local", '{"app:1": {"platform": 1}}', "INVALID_LOCAL")):
                path.write_text(text)
                for policy in ("missing", "never"):
                    with contextlib.redirect_stderr(io.StringIO()) as err:
                        rc = download_pull.main(["plan-pull", "--images", "app:1", "--policy", policy, flag, str(path)])
                    self.assertEqual(rc, 2)
                    self.assertEqual(json.loads(err.getvalue())["error"]["code"], expected)

    def test_dl12_mixed_pins_only_omit_matching_service(self):
        plan = self.resolved_plan(images=["a", "b"], help_text="pull --policy missing", policy="missing",
                                  local_images={"a": {"platform": "linux/arm64"}},
                                  pinned={"a": {"digest": "sha256:" + "ab" * 32, "drift": False}},
                                  services={"a": "web", "b": "db"})
        self.assertEqual([item["action"] for item in plan["items"]], ["omit-pull", "pull"])
        self.assertIsNone(plan["items"][0]["argv"])
        self.assertEqual(plan["items"][1]["argv"][-4:], ["pull", "--policy", "missing", "db"])
        self.assertNotIn("--pull", plan["up_argv"])

    def test_dl12_pty_render_has_no_residual_escapes(self):
        script = ROOT / "deploy-local.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.yml"
            source.write_bytes(b"services:\n  demo: {}\n")
            for columns, extra in ((100, {}), (40, {"NO_COLOR": "1"})):
                dest = root / ("dest-{0}.yml".format(columns))
                master, slave = pty.openpty()
                try:
                    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
                    env = {
                        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                        "HOME": str(root),
                        "TMPDIR": str(root),
                        "TERM": "xterm",
                        "COLUMNS": str(columns),
                        "MEGA2_DEPLOY_DIR": str(root / "deploy"),
                        "LANG": "C",
                    }
                    env.update(extra)
                    proc = subprocess.Popen(
                        [str(script), "download", "--url", source.as_uri(), "--dest", str(dest), "--events"],
                        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=slave,
                    )
                    stdout, _ = proc.communicate(timeout=180)
                    chunks = []
                    os.set_blocking(master, False)
                    while True:
                        try:
                            piece = os.read(master, 4096)
                        except (BlockingIOError, OSError):
                            break
                        if not piece:
                            break
                        chunks.append(piece)
                    os.close(slave)
                    slave = None
                    rendered = b"".join(chunks).decode("utf-8", "replace")
                finally:
                    if slave is not None:
                        os.close(slave)
                    os.close(master)
                self.assertEqual(proc.returncode, 0, rendered)
                self.assertTrue(rendered.strip(), columns)
                self.assertNotIn("\x1b", rendered)
                self.assertTrue(dest.is_file())
                self.assertTrue(stdout.decode("utf-8").splitlines())
