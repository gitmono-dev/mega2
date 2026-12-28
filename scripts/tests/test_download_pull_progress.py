"""DL-12 and DL-126 locked downloads and pull planning."""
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
from unittest import mock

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
                subprocess.Popen([sys.executable, "-I", "-B", "-c", code], env=dict(env, DL_BYTE=letter))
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
        arm = {"Os": "linux", "Architecture": "arm", "Variant": "v7",
               "RepoDigests": ["example/mega2@" + digest]}
        self.assertEqual(download_pull.platform_digest(arm, platform="linux/arm/v7"), digest)
        with self.assertRaisesRegex(ValueError, "PLATFORM_MISMATCH"):
            download_pull.platform_digest(arm, platform="linux/arm/v6")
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
        plan = download_pull.plan_pull(
            images=["example/mega2:latest", "postgres:18"],
            help_text="pull [SERVICE...]",
            policy="missing",
            local_images={"example/mega2:latest"},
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
        plan = download_pull.plan_pull(
            images=[image], help_text="pull --policy missing", policy="always",
            local_images={image: {"platform": "linux/arm64"}},
            pinned={image: {"digest": "sha256:" + "ab" * 32, "drift": False}},
            services={image: "mega2"}, platform="linux/arm64",
        )
        self.assertEqual(plan["items"][0]["action"], "omit-pull")
        self.assertIsNone(plan["items"][0]["argv"])
        drifted = download_pull.plan_pull(
            images=[image], help_text="pull --policy missing", policy="always",
            local_images={image: {"platform": "linux/arm64"}},
            pinned={image: {"digest": "sha256:" + "ab" * 32, "drift": True}},
            services={image: "mega2"}, platform="linux/arm64",
        )
        self.assertEqual(drifted["items"][0]["action"], "pull")
        absent = download_pull.plan_pull(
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
        bad = download_pull.plan_pull(
            images=[image], help_text="", policy="always", local_images=set(),
            pinned={image: {"digest": "bad"}}, services={image: "db"},
        )
        self.assertEqual(bad["items"][0]["action"], "pull")
        self.assertNotIn("--pull", bad["up_argv"])
        self.assertEqual(bad["items"][0]["argv"][-1], "db")
        pinned = {image: {"digest": digest, "drift": False}}
        omit = download_pull.plan_pull(
            images=[image], help_text="pull --policy always", policy="always",
            local_images={image}, pinned=pinned, services={image: "db"},
            candidate="candidate-compose.yml",
        )
        self.assertEqual(omit["items"][0]["action"], "omit-pull")
        self.assertEqual(omit["up_argv"][-2:], ["--pull", "never"])
        self.assertIn("candidate-compose.yml", omit["up_argv"])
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

    def test_dl12_legacy_missing_pulls_wrong_platform(self):
        plan = download_pull.plan_pull(
            images=["app"], help_text="pull [SERVICE...]", policy="missing",
            local_images={"app": {"platform": "linux/arm/v6"}}, pinned={},
            services={"app": "web"}, platform="linux/arm/v7",
        )
        self.assertEqual(plan["items"][0]["action"], "pull")
        self.assertEqual(plan["items"][0]["argv"], ["docker", "compose", "--progress", "plain", "pull", "web"])

    def test_dl12_platform_evidence_is_required(self):
        image = "app"
        unknown = download_pull.plan_pull(
            images=[image], help_text="", policy="missing",
            local_images={image: {}}, pinned={}, services={image: "web"}, platform="linux/arm64",
        )
        self.assertEqual(unknown["items"][0]["action"], "pull")
        other = download_pull.plan_pull(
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
        bare = download_pull.plan_pull(
            images=[image], help_text="", policy="missing",
            local_images={image}, pinned={}, services={image: "web"}, platform="linux/arm64",
        )
        self.assertEqual(bare["items"][0]["action"], "pull")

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
                self.assertNotIn("\x1b", rendered)
                self.assertTrue(dest.is_file())
                self.assertTrue(stdout.decode("utf-8").splitlines())

    def _local_pin(self, image, digest, platform=None):
        info = {"digest": digest}
        if platform:
            info["platform"] = platform
        return {image: info}

    def _write_candidate(self, root, body):
        path = Path(root) / "candidate-compose.yml"
        path.write_text(body, encoding="utf-8")
        return path

    def test_dl126_pinned_up_uses_pull_never(self):
        image = "example/mega2:latest"
        digest = "sha256:" + "cd" * 32
        plan = download_pull.plan_pull(
            images=[image], help_text="pull --policy always", policy="always",
            local_images={image}, pinned={image: {"digest": digest, "drift": False}},
            services={image: "mega2"},
        )
        self.assertEqual(plan["items"][0]["action"], "omit-pull")
        self.assertEqual(plan["up_argv"][-2:], ["--pull", "never"])
        absent = download_pull.plan_pull(
            images=[image], help_text="pull --policy always", policy="always",
            local_images=set(), pinned={image: {"digest": digest, "drift": False}},
            services={image: "mega2"},
        )
        self.assertEqual(absent["items"][0]["action"], "pull")
        self.assertNotIn("never", absent["up_argv"])

    def test_dl126_mixed_drift_does_not_set_pull_never(self):
        pinned_image = "example/mega2:latest"
        other = "postgres:18"
        digest = "sha256:" + "ab" * 32
        plan = download_pull.plan_pull(
            images=[pinned_image, other], help_text="pull --policy always", policy="always",
            local_images={pinned_image, other},
            pinned={
                pinned_image: {"digest": digest, "drift": False},
                other: {"digest": digest, "drift": True},
            },
            services={pinned_image: "mega2", other: "db"},
        )
        actions = {item["image"]: item["action"] for item in plan["items"]}
        self.assertEqual(actions[pinned_image], "omit-pull")
        self.assertEqual(actions[other], "pull")
        self.assertNotIn("never", plan["up_argv"])
        self.assertNotIn("--pull", plan["up_argv"])

    def _default_compose(self, body):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = self._write_candidate(temp.name, body)
        patch = mock.patch.dict(os.environ, COMPOSE_FILE=str(path))
        patch.start()
        self.addCleanup(patch.stop)
        return path

    def test_dl126_mixed_syntax_extra_service_refused_before_execution(self):
        image = "example/app:latest"
        digest = "sha256:" + "ab" * 32
        path = self._default_compose(
            "services:\n  app:\n    image: example/app:latest\n    depends_on: [db]\n  db: {image: postgres:18}\n"
        )
        for candidate in (str(path), None):
            with self.subTest(candidate=candidate):
                calls = []
                with self.assertRaisesRegex(ValueError, "CANDIDATE_SERVICE_MISMATCH"):
                    download_pull.execute_pinned_up(
                        images=[image], help_text="", policy="always", local_images=self._local_pin(image, digest),
                        pinned={image: {"digest": digest, "drift": False}}, services={image: "app"},
                        candidate=candidate, runner=lambda argv: calls.append(argv) or True,
                    )
                self.assertEqual(calls, [])

    def test_dl126_lifecycle_matched_pin_runs_up_without_pull(self):
        self._default_compose("services:\n  mega2: {image: example/mega2:latest}\n")
        image = "example/mega2:latest"
        digest = "sha256:" + "cd" * 32
        calls = []
        result = download_pull.execute_pinned_up(
            images=[image], help_text="pull --policy always", policy="always",
            local_images=self._local_pin(image, digest),
            pinned={image: {"digest": digest, "drift": False}},
            services={image: "mega2"}, runner=lambda argv: calls.append(argv) or True,
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["all_matched"])
        self.assertEqual(result["pull_count"], 0)
        self.assertEqual(calls, [["docker", "compose", "up", "-d", "--pull", "never"]])
        self.assertNotIn("rm", calls[0])

    def test_dl126_lifecycle_candidate_matches_every_service(self):
        images = ["example/mega2:latest", "postgres:18"]
        digest = "sha256:" + "ab" * 32
        calls = []
        pinned = {image: {"digest": digest, "drift": False} for image in images}
        local = {}
        local.update(self._local_pin(images[0], digest))
        local.update(self._local_pin(images[1], digest))
        with tempfile.TemporaryDirectory() as tmp:
            candidate = self._write_candidate(
                tmp,
                "services:\n"
                "  mega2:\n"
                "    image: example/mega2:latest\n"
                "    pull_policy: always\n"
                "  db:\n"
                "    image: postgres:18\n"
                "    pull_policy: always\n",
            )
            result = download_pull.execute_pinned_up(
                images=images, help_text="pull --policy always", policy="always",
                local_images=local, pinned=pinned,
                services={images[0]: "mega2", images[1]: "db"},
                candidate=str(candidate), runner=lambda argv: calls.append(argv) or True,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["pull_count"], 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:4], ["docker", "compose", "-f", str(candidate)])
        self.assertEqual(calls[0][-2:], ["--pull", "never"])

    def test_dl126_lifecycle_mixed_set_pulls_only_missing_or_drifted(self):
        matched = "example/mega2:latest"
        drifted = "postgres:18"
        digest = "sha256:" + "ab" * 32
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            candidate = self._write_candidate(
                tmp,
                "services:\n"
                "  mega2:\n"
                "    image: example/mega2:latest\n"
                "    pull_policy: always\n"
                "  db:\n"
                "    image: postgres:18\n"
                "    pull_policy: always\n",
            )
            result = download_pull.execute_pinned_up(
                images=[matched, drifted], help_text="pull --policy always", policy="always",
                local_images={
                    matched: {"digest": digest},
                    drifted: {"digest": digest},
                },
                pinned={
                    matched: {"digest": digest, "drift": False},
                    drifted: {"digest": digest, "drift": True},
                },
                services={matched: "mega2", drifted: "db"},
                candidate=str(candidate), runner=lambda argv: calls.append(argv) or True,
            )
        self.assertTrue(result["ok"])
        self.assertFalse(result["all_matched"])
        self.assertEqual(result["pull_count"], 1)
        self.assertEqual(calls[0][:6], ["docker", "compose", "--progress", "plain", "-f", str(candidate)])
        self.assertEqual(calls[0][-1], "db")
        self.assertNotIn("--platform", calls[0])
        self.assertEqual(calls[1][:4], ["docker", "compose", "-f", str(candidate)])
        self.assertEqual(calls[1][-2:], ["--pull", "missing"])
        self.assertNotIn("never", calls[1])

    def test_dl126_lifecycle_missing_pin_uses_legacy_service_pull(self):
        image = "postgres:18"
        digest = "sha256:" + "cd" * 32
        calls = []
        result = download_pull.execute_pinned_up(
            images=[image], help_text="pull [SERVICE...]", policy="missing",
            local_images=set(), pinned={image: {"digest": digest, "drift": False}},
            services={image: "db"}, runner=lambda argv: calls.append(argv) or True,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["pull_count"], 1)
        self.assertEqual(calls[0], ["docker", "compose", "--progress", "plain", "pull", "db"])
        self.assertNotIn("--policy", calls[0])
        self.assertNotIn("--platform", calls[0])
        self.assertEqual(calls[1], ["docker", "compose", "up", "-d", "--pull", "missing"])

    def test_dl126_lifecycle_failure_never_deletes_or_starts(self):
        image = "postgres:18"
        calls = []
        result = download_pull.execute_pinned_up(
            images=[image], help_text="pull --policy always", policy="always",
            local_images=set(), pinned={image: {"digest": "bad", "drift": False}},
            services={image: "db"}, runner=lambda argv: calls.append(argv) or False,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "PULL_FAILED:{0}".format(image))
        self.assertEqual(result["pull_count"], 3)
        self.assertIsNone(result["up_argv"])
        self.assertEqual(len(calls), 3)
        self.assertTrue(all("rm" not in argv and "down" not in argv and "up" not in argv for argv in calls))

    def test_dl126_lifecycle_up_failure_returns_up_failed(self):
        self._default_compose("services:\n  mega2: {image: example/mega2:latest}\n")
        image = "example/mega2:latest"
        digest = "sha256:" + "cd" * 32
        calls = []

        def runner(argv):
            calls.append(argv)
            return "up" not in argv

        result = download_pull.execute_pinned_up(
            images=[image], help_text="pull --policy always", policy="always",
            local_images=self._local_pin(image, digest),
            pinned={image: {"digest": digest, "drift": False}},
            services={image: "mega2"}, runner=runner,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "UP_FAILED")
        self.assertEqual(calls[-1][-2:], ["--pull", "never"])

    def test_dl126_conflicting_or_untyped_local_identity_refuses_bypass(self):
        image = "example/app:latest"
        pin = "sha256:" + "a" * 64
        other = "sha256:" + "b" * 64
        calls = []
        with self.assertRaises(ValueError) as mismatch:
            download_pull.execute_pinned_up(
                images=[image], help_text="", policy="always",
                local_images={image: {"platform": "linux/amd64", "digest": other}},
                pinned={image: {"digest": pin, "drift": False}},
                services={image: "app"}, platform="linux/amd64",
                runner=lambda argv: calls.append(argv) or True,
            )
        self.assertTrue(str(mismatch.exception).startswith("PIN_IDENTITY_MISMATCH"))
        self.assertEqual(calls, [])
        with self.assertRaises(ValueError) as missing:
            download_pull.execute_pinned_up(
                images=[image], help_text="", policy="always",
                local_images={image: {"platform": "linux/amd64"}},
                pinned={image: {"digest": pin, "drift": False}},
                services={image: "app"}, platform="linux/amd64",
                runner=lambda argv: calls.append(argv) or True,
            )
        self.assertTrue(str(missing.exception).startswith("PIN_IDENTITY_REQUIRED"))
        self.assertEqual(calls, [])
        with self.assertRaises(ValueError) as typed:
            download_pull.plan_pull(
                images=[image], help_text="", policy="always",
                local_images=image + "-other",
                pinned={image: {"digest": pin, "drift": False}},
                services={image: "app"},
            )
        self.assertEqual(str(typed.exception), "LOCAL_IMAGES_INVALID")

    def test_dl126_omitted_candidate_service_refuses_startup(self):
        image = "example/app:latest"
        digest = "sha256:" + "ab" * 32
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            candidate = self._write_candidate(
                tmp,
                "services:\n"
                "  app:\n"
                "    image: example/app:latest\n"
                "    depends_on:\n"
                "      - db\n"
                "  db:\n"
                "    image: postgres:18\n",
            )
            with self.assertRaises(ValueError) as caught:
                download_pull.execute_pinned_up(
                    images=[image], help_text="", policy="always",
                    local_images=self._local_pin(image, digest),
                    pinned={image: {"digest": digest, "drift": False}},
                    services={image: "app", "postgres:18": "db"},
                    candidate=str(candidate),
                    runner=lambda argv: calls.append(argv) or True,
                )
            self.assertEqual(str(caught.exception), "SERVICE_SET_MISMATCH")
            with self.assertRaises(ValueError) as omitted:
                download_pull.execute_pinned_up(
                    images=[image], help_text="", policy="always",
                    local_images=self._local_pin(image, digest),
                    pinned={image: {"digest": digest, "drift": False}},
                    services={image: "app"},
                    candidate=str(candidate),
                    runner=lambda argv: calls.append(argv) or True,
                )
            self.assertEqual(str(omitted.exception), "CANDIDATE_SERVICE_MISMATCH")
        self.assertEqual(calls, [])

    def test_dl126_never_policy_overrides_service_pull_always(self):
        image = "genedna/mega2:latest"
        digest = "sha256:" + "cd" * 32
        template = ROOT / "linux-storage-only-compose.yml"
        model = download_pull._candidate_service_map(template)
        self.assertEqual(model["mega2"]["pull_policy"], "always")
        self.assertEqual(model["mega2-data-migrate"]["pull_policy"], "always")
        calls = []
        images = [
            "postgres:18.7-alpine3.24",
            "redis:8.10.1-alpine3.23",
            "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c",
            "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a",
            image,
        ]
        services = {
            "postgres:18.7-alpine3.24": "postgres",
            "redis:8.10.1-alpine3.23": "redis",
            "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c": "rustfs",
            "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a": "rustfs-init",
            image: ["mega2", "mega2-data-migrate"],
        }
        local = {item: {"digest": digest} for item in images}
        with self.assertRaisesRegex(ValueError, "CANDIDATE_SERVICE_MISMATCH"):
            download_pull.execute_pinned_up(
                images=images, help_text="", policy="never", local_images=local, pinned={},
                services={**services, image: "mega2"}, candidate=str(template),
                runner=lambda argv: self.fail("unverified migration service"),
            )
        result = download_pull.execute_pinned_up(
            images=images, help_text="", policy="never",
            local_images=local, pinned={},
            services=services, candidate=str(template),
            runner=lambda argv: calls.append(argv) or True,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["pull_count"], 0)
        self.assertEqual(calls, [["docker", "compose", "-f", str(template), "up", "-d", "--pull", "never"]])
        self.assertTrue(all(item["action"] == "keep-local" for item in result["items"]))

    def test_dl126_shared_image_keeps_each_explicit_service(self):
        image = "example/mega2:latest"
        services = download_pull._parse_services(f"{image}=mega2,{image}=mega2-data-migrate")
        plan = download_pull.plan_pull(
            images=[image], help_text="", policy="always", local_images={}, pinned={}, services=services,
        )
        self.assertEqual(plan["items"][0]["argv"][-2:], ["mega2", "mega2-data-migrate"])
        with self.assertRaisesRegex(ValueError, "SERVICE_SET_MISMATCH"):
            download_pull.execute_pinned_up(
                images=[image], help_text="", policy="always", local_images={}, pinned={},
                services={image: ["mega2", "mega2"]}, runner=lambda argv: self.fail("duplicate service"),
            )

    def test_dl126_present_local_pin_requires_valid_digest_and_explicit_no_drift(self):
        image = "example/mega2:latest"
        digest = "sha256:" + "cd" * 32
        for pin in ({"digest": "bad", "drift": False}, {"digest": digest}, {"digest": digest, "drift": None}):
            plan = download_pull.plan_pull(
                images=[image], help_text="pull --policy always", policy="always",
                local_images={image}, pinned={image: pin}, services={image: "mega2"},
            )
            self.assertEqual(plan["items"][0]["action"], "pull")
            self.assertNotIn("--pull", plan["up_argv"])
            self.assertEqual(plan["items"][0]["argv"][-1], "mega2")

    def test_dl126_keep_local_and_platform_mismatch_block_bypass(self):
        image = "example/mega2:latest"
        other = "postgres:18"
        digest = "sha256:" + "cd" * 32
        plan = download_pull.plan_pull(
            images=[image, other], help_text="pull [SERVICE...]", policy="missing",
            local_images={image, other}, pinned={image: {"digest": digest, "drift": False}},
            services={other: "db"},
        )
        self.assertEqual(plan["items"][0]["action"], "omit-pull")
        self.assertEqual(plan["items"][1]["action"], "keep-local")
        self.assertNotIn("--pull", plan["up_argv"])
        wrong = download_pull.plan_pull(
            images=[image], help_text="pull --policy always", policy="always",
            local_images={image: {"platform": "linux/arm64", "digest": digest}},
            pinned={image: {"digest": digest, "drift": False}},
            services={image: "mega2"}, platform="linux/amd64",
        )
        self.assertEqual(wrong["items"][0]["action"], "pull")
        self.assertNotIn("--pull", wrong["up_argv"])
        calls = []
        executed = download_pull.execute_pinned_up(
            images=[image], help_text="pull --policy always", policy="always",
            local_images={image: {"platform": "linux/arm64", "digest": digest}},
            pinned={image: {"digest": digest, "drift": False}},
            services={image: "mega2"}, platform="linux/amd64",
            runner=lambda argv: calls.append(argv) or True,
        )
        self.assertTrue(executed["ok"])
        self.assertFalse(executed["all_matched"])
        self.assertEqual(calls[-1][-2:], ["--pull", "missing"])
        self.assertNotIn("never", calls[-1])

    def test_dl126_lifecycle_shell_up_entry(self):
        image = "example/mega2:latest"
        digest = "sha256:" + "cd" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pins = root / "pins.json"
            local = root / "local.json"
            pins.write_text(json.dumps({image: {"digest": digest, "drift": False}}), encoding="utf-8")
            local.write_text(json.dumps({image: {"digest": digest}}), encoding="utf-8")
            record = root / "compose-calls.txt"
            bindir = root / "bin"
            bindir.mkdir()
            stub = bindir / "docker"
            stub.write_text(
                "#!/bin/sh\ncase \"$*\" in *' config '*) echo '{\"services\":{\"mega2\":{\"image\":\"example/mega2:latest\"}}}'; exit 0;; esac\nprintf '%s\\n' \"$*\" >> \"$DL126_RECORD\"\nprintf 'compose-out\\n'\nexit 0\n",
                encoding="utf-8",
            )
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                       MEGA2_DEPLOY_DIR=str(root / "deploy"), DL126_RECORD=str(record))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "download", "up", "--images", image,
                 "--policy", "always", "--pinned", str(pins), "--local", str(local),
                 "--services", image + "=mega2"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            payload = json.loads(run.stdout)
            self.assertTrue(payload["all_matched"])
            self.assertEqual(payload["pull_count"], 0)
            self.assertEqual(record.read_text(encoding="utf-8").splitlines(), ["compose up -d --pull never"])
            self.assertIn("compose-out", run.stderr)

    def test_dl126_plan_pull_execute_is_rejected_without_docker(self):
        image = "example/mega2:latest"
        digest = "sha256:" + "cd" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pins = root / "pins.json"
            local = root / "local.json"
            pins.write_text(json.dumps({image: {"digest": digest, "drift": False}}), encoding="utf-8")
            local.write_text(json.dumps({image: {"digest": digest}}), encoding="utf-8")
            record = root / "compose-calls.txt"
            bindir = root / "bin"
            bindir.mkdir()
            stub = bindir / "docker"
            stub.write_text("#!/bin/sh\ncase \"$*\" in *' config '*) echo '{\"services\":{\"mega2\":{\"image\":\"example/mega2:latest\"}}}'; exit 0;; esac\nprintf '%s\\n' \"$*\" >> \"$DL126_RECORD\"\nexit 0\n", encoding="utf-8")
            stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                       MEGA2_DEPLOY_DIR=str(root / "deploy"), DL126_RECORD=str(record))
            run = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "download", "plan-pull", "--execute",
                 "--images", image, "--policy", "always", "--pinned", str(pins),
                 "--local", str(local), "--services", image + "=mega2"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertFalse(record.exists())
            self.assertIn("UNKNOWN_ARGUMENT", run.stderr)

    def test_dl126_shell_failures_candidate_and_platform(self):
        image = "example/mega2:latest"
        digest = "sha256:" + "cd" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pins = root / "pins.json"
            local = root / "local.json"
            help_text = root / "help.txt"
            pins.write_text(json.dumps({image: {"digest": digest, "drift": False}}), encoding="utf-8")
            local.write_text(json.dumps({image: {"digest": digest, "platform": "linux/amd64"}}), encoding="utf-8")
            help_text.write_text("pull --policy always\n", encoding="utf-8")
            candidate = self._write_candidate(
                root,
                "services:\n  mega2:\n    image: example/mega2:latest\n    pull_policy: always\n",
            )
            bindir = root / "bin"
            bindir.mkdir()
            stub = bindir / "docker"

            def write_stub(body):
                stub.write_text(body, encoding="utf-8")
                stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

            env = dict(os.environ, TMPDIR=tmp, HOME=tmp, PATH=str(bindir) + os.pathsep + os.environ.get("PATH", ""),
                       MEGA2_DEPLOY_DIR=str(root / "deploy"), DL126_RECORD=str(root / "compose-calls.txt"))
            absent = root / "absent-local.json"
            absent.write_text("{}", encoding="utf-8")
            write_stub("#!/bin/sh\ncase \"$*\" in *' config '*) echo '{\"services\":{\"mega2\":{\"image\":\"example/mega2:latest\"}}}'; exit 0;; esac\nprintf '%s\\n' \"$*\" >> \"$DL126_RECORD\"\ncase \"$*\" in *pull*) exit 1 ;; esac\nexit 0\n")
            failed_pull = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "download", "up", "--images", image,
                 "--policy", "always", "--pinned", str(pins), "--local", str(absent),
                 "--services", image + "=mega2", "--candidate", str(candidate),
                 "--help-text", str(help_text)],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(failed_pull.returncode, 1, failed_pull.stderr)
            pulls = (root / "compose-calls.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(pulls), 3)
            self.assertTrue(all("pull" in line and line.endswith("mega2") for line in pulls))
            self.assertTrue(all("candidate-compose.yml" in line for line in pulls))
            self.assertFalse(any(" up " in " {0} ".format(line) for line in pulls))

            (root / "compose-calls.txt").write_text("", encoding="utf-8")
            write_stub("#!/bin/sh\ncase \"$*\" in *' config '*) echo '{\"services\":{\"mega2\":{\"image\":\"example/mega2:latest\"}}}'; exit 0;; esac\nprintf '%s\\n' \"$*\" >> \"$DL126_RECORD\"\ncase \"$*\" in *' up '*) exit 1 ;; esac\nexit 0\n")
            failed_up = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "download", "up", "--images", image,
                 "--policy", "always", "--pinned", str(pins), "--local", str(local),
                 "--services", image + "=mega2", "--candidate", str(candidate),
                 "--platform", "linux/amd64"],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(failed_up.returncode, 1, failed_up.stderr)
            up_calls = (root / "compose-calls.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(up_calls, ["compose -f {0} up -d --pull never".format(candidate)])

            (root / "compose-calls.txt").write_text("", encoding="utf-8")
            write_stub("#!/bin/sh\ncase \"$*\" in *' config '*) echo '{\"services\":{\"mega2\":{\"image\":\"example/mega2:latest\"}}}'; exit 0;; esac\nprintf '%s\\n' \"$*\" >> \"$DL126_RECORD\"\nexit 0\n")
            wrong_platform = subprocess.run(
                [str(ROOT / "deploy-local.sh"), "download", "up", "--images", image,
                 "--policy", "always", "--pinned", str(pins), "--local", str(local),
                 "--services", image + "=mega2", "--candidate", str(candidate),
                 "--platform", "linux/arm64", "--help-text", str(help_text)],
                cwd=str(ROOT), env=env, capture_output=True, text=True, check=False, timeout=180,
            )
            self.assertEqual(wrong_platform.returncode, 0, wrong_platform.stderr)
            platform_calls = (root / "compose-calls.txt").read_text(encoding="utf-8").splitlines()
            self.assertTrue(any("pull" in line and "candidate-compose.yml" in line for line in platform_calls))
            self.assertEqual(platform_calls[-1], "compose -f {0} up -d --pull missing".format(candidate))
            self.assertNotIn("--pull never", platform_calls[-1])

