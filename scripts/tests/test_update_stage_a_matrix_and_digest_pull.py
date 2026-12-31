"""DL-90: monotonic update phases through the fencing barrier."""
import json
import socket
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import download_pull
from deploy_local.py import updater


def _isolated_update(argv):
    with tempfile.TemporaryDirectory() as raw:
        home = Path(raw)
        os.chmod(home, 0o700)
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "TMPDIR": str(home),
            "MEGA2_DEPLOY_DIR": str(home),
            "MEGA2_PROJECT": "mega2",
        })
        for key in (
            "MEGA2_UPDATE_PG_DSN",
            "MEGA2_PG_DSN",
            "MEGA2_UPDATE_CANDIDATE_DIGEST",
            "MEGA2_UPDATE_CANDIDATES",
        ):
            env.pop(key, None)
        return subprocess.run(argv, capture_output=True, text=True, env=env)


def _allow_authority():
    info = {"allowed": True, "error": None, "v1_ready": True}
    return mock.patch.object(
        updater._manifest(),
        "inspect_local_write_authority",
        return_value=info,
    )


class Dl90Tests(unittest.TestCase):
    def test_dl90_prepared_writes_fence_with_eleven_fields_and_zero_tags(self):
        spec, docker, _pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            result = updater.phase_prepared(spec, root, docker)
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "prepared")
            self.assertEqual(fence["schema"], "mega2.update-fence-state.v1")
            self.assertEqual(tuple(fence["services"][0])[:len(updater.SERVICE_FIELDS)], updater.SERVICE_FIELDS)
            # The residual scan proves a re-entered fence from this exact shape.
            stored = json.loads(updater.fence_path(root).read_text(encoding="utf-8"))
            self.assertTrue(updater._manifest()._services_snapshot_complete(stored))
            self.assertEqual(result["stops"], 0)
            self.assertEqual(result["tags"], [])
            self.assertEqual(result["mode"], "0o600")
            self.assertEqual(updater.fence_path(root).parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(docker.tags, {})
            self.assertTrue(docker.containers["mega2"]["running"])
            self.assertEqual(docker.containers["mega2"]["restart_policy"], "unless-stopped")

    def test_dl90_prepared_crash_reentry_residue_is_zero(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            self.assertTrue(updater.fence_path(root).exists())
            result = updater.reenter_update(spec, root, docker, pg)
            residue = int(result["fence"]) + result["stops"] + result["intent"] + len(result["tags"])
            self.assertEqual(residue, 0)
            self.assertFalse(updater.fence_path(root).exists())
            self.assertTrue(docker.containers["mega2"]["running"])

    def test_dl90_updating_intent_records_acl_intent_before_revoke(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            result = updater.phase_updating_intent(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertTrue(fence["acl_revert_intent"])
            self.assertFalse(fence["stop_barrier_started"])
            self.assertEqual(fence["subphase"], "updating_intent")
            self.assertEqual(set(fence["orig_managed_db_acl"]), set(spec["managed_dbs"]))
            self.assertIn("orig_role_connlimits", fence)
            self.assertEqual(result["revokes"], [])
            self.assertEqual(result["stops"], 0)
            self.assertEqual(result["tags"], [])
            self.assertEqual(result["compose"], [])
            self.assertEqual(pg.revokes, [])
            self.assertTrue(any("pg_database" in sql for sql, _params in pg.queries))
            self.assertTrue(any("pg_class" in sql and "current_database()" in sql for sql, _params in pg.queries))
            self.assertTrue(docker.containers["mega2"]["running"])

    def test_dl90_updating_intent_crash_reentry_restores_and_clears_residue(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            Path(root, "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            saved = dict(pg.datacl)
            updater.disturb_acl(pg, spec)
            result = updater.reenter_update(spec, root, docker, pg)
            residue = int(result["fence"]) + result["stops"] + result["intent"] + len(result["tags"]) + len(result["compose"])
            self.assertEqual(residue, 0)
            self.assertEqual(pg.datacl, saved)
            # Only the grants that the crash left behind are removed, in reverse order.
            self.assertEqual([sql for sql, _params in pg.queries if sql.startswith("REVOKE")], [
                'REVOKE CONNECT ON DATABASE "megaui" FROM "worker"', 'REVOKE CONNECT ON DATABASE "mega" FROM "worker"',
            ])
            self.assertTrue(Path(root, "docker-compose.yml").exists())
            self.assertFalse(updater.fence_path(root).exists())

    def test_dl90_crash_after_intent_before_fencing_restores_exact_acl(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            saved = dict(pg.datacl)
            postgres = pg.postgres_acl
            updater.disturb_acl(pg, spec)
            self.assertNotEqual(pg.datacl["mega"], saved["mega"])
            recovered = updater.recover_acl(root, pg, spec)
            self.assertEqual(recovered["unrestored"], 0)
            self.assertEqual(pg.datacl, saved)
            self.assertEqual(pg.postgres_acl, postgres)
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")
            self.assertFalse(any(sql.startswith("GRANT CONNECT") and "PUBLIC" in sql for sql, _params in pg.queries))

    def test_dl90_crash_before_stop_barrier_restores_acl(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertTrue(fence["acl_revert_intent"])
            self.assertFalse(fence["stop_barrier_started"])
            saved = dict(pg.datacl)
            updater.disturb_acl(pg, spec)
            recovered = updater.recover_acl(root, pg, spec)
            self.assertEqual(recovered["unrestored"], 0)
            self.assertEqual(pg.datacl, saved)
            self.assertEqual(pg.postgres_acl_writes, 0)

    def test_dl90_interrupted_stop_stays_updating_intent_and_reentry_restores_preimage(self):
        spec, docker, pg = updater.open_world()
        spec["services"].append(updater.make_container("second"))
        docker.seed(updater.base_spec(services=[updater.make_container("second")]))
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            saved = dict(pg.datacl)
            preimage = json.loads(json.dumps(updater.load_fence(root)["services"]))
            del docker.containers["second"]
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "updating_intent")
            self.assertTrue(fence["stop_barrier_started"])
            self.assertTrue(pg.host_15433)
            self.assertTrue(pg.rustfs_writable)
            self.assertFalse(docker.containers["mega2"]["running"])
            docker.containers["second"] = updater.make_container("second")
            result = updater.reenter_update(spec, root, docker, pg)
            self.assertEqual(result["fence"], False)
            self.assertEqual(pg.datacl, saved)
            self.assertTrue(docker.containers["mega2"]["running"])
            self.assertEqual(docker.containers["mega2"]["restart_policy"], preimage[0]["restart_policy"])
            self.assertTrue(pg.host_15433)
            self.assertTrue(pg.rustfs_writable)

    def test_dl90_failed_inspect_does_not_publish_fencing(self):
        spec, docker, pg = updater.open_world()
        docker.inspect_lie = True
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")
            self.assertTrue(pg.host_15433)
            self.assertTrue(any(call and call[0] == "inspect" for call in docker.calls))

    def test_dl90_close_failure_does_not_publish_fencing(self):
        spec, docker, pg = updater.open_world()
        pg.fail_close = True
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "updating_intent")
            self.assertTrue(pg.host_15433)
            self.assertTrue(pg.rustfs_writable)

    def test_dl90_fencing_closes_barriers_before_marker(self):
        spec, docker, pg = updater.open_world()
        ghost = updater.make_container("ghost", existed=False)
        spec["services"].append(ghost)
        docker.containers["ghost"] = ghost
        saved_b = pg.datacl["B"]
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            result = updater.phase_fencing(spec, root, docker, pg)
            events = result["events"]
            self.assertLess(events.index("revoke"), events.index("stop"))
            self.assertLess(events.index("stop"), events.index("inspect"))
            self.assertLess(events.index("inspect"), events.index("terminate"))
            self.assertLess(events.index("terminate"), events.index("close"))
            self.assertLess(events.index("close"), events.index("marker"))
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "fencing_services_and_db")
            self.assertTrue(fence["stop_barrier_started"])
            self.assertEqual(result["writers"], 0)
            self.assertEqual(pg.writer_count(spec["managed_dbs"], spec["managed_roles"]), 0)
            self.assertFalse(pg.host_15433)
            self.assertFalse(pg.rustfs_writable)
            self.assertFalse(docker.containers["mega2"]["running"])
            self.assertEqual(docker.containers["mega2"]["restart_policy"], "no")
            self.assertTrue(docker.containers["ghost"]["running"])
            self.assertEqual(result["production_restores"], 0)
            self.assertEqual(pg.datacl["B"], saved_b)
            self.assertTrue(any("FROM PUBLIC" in sql and "mega_app" in sql for sql, _params in pg.queries if "REVOKE CONNECT" in sql))
            self.assertTrue(any("pg_catalog.pg_stat_activity" in sql and "usename = ANY" in sql for sql, _params in pg.queries))
            self.assertFalse(pg.can_connect("mega_app", "mega"))
            self.assertTrue(pg.can_connect("mega_admin", "mega"))

    def test_dl90_control_role_stays_connected_and_database_b_stays_writable(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            updater.phase_fencing(spec, root, docker, pg)
            self.assertTrue(pg.can_connect("mega_admin", "mega"))
            self.assertTrue(pg.can_connect("migrator", "megaui"))
            self.assertFalse(pg.can_connect("mega_app", "mega"))
            self.assertNotIn("B", pg.revokes)
            self.assertTrue(pg.can_connect("app", "B"))
            control_sessions = [item for item in pg.sessions if item["usename"] == "mega_admin"]
            self.assertTrue(control_sessions)
            self.assertEqual(pg.b_probes, ["B"])

    def test_dl90_empty_managed_roles_refuse_before_revoke(self):
        spec, docker, pg = updater.open_world()
        spec["managed_roles"] = []
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")
            self.assertTrue(pg.host_15433)
            self.assertEqual(pg.revokes, [])

    def test_dl90_fencing_without_intent_or_matching_tx_is_refused(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(pg.revokes, [])
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            before = updater.fence_path(root).read_bytes()
            other = dict(spec)
            other["tx_id"] = "other"
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(other, root, docker, pg)
            self.assertEqual(updater.fence_path(root).read_bytes(), before)
            self.assertEqual(pg.revokes, [])

    def test_dl90_persist_failure_refuses_revoke(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            with mock.patch.object(updater.os, "fsync", side_effect=OSError("disk")):
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.phase_updating_intent(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "FENCE_PERSIST_FAILED")
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "prepared")

    def test_dl90_incomplete_preimage_refuses_recovery(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            fence = updater.load_fence(root)
            fence["orig_managed_db_acl"] = {"mega": fence["orig_managed_db_acl"]["mega"]}
            updater.write_fence(root, fence)
            updater.disturb_acl(pg, spec)
            with self.assertRaises(updater.UpdateError):
                updater.recover_acl(root, pg, spec)
            with self.assertRaises(updater.UpdateError):
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "updating_intent")

    def test_dl90_failed_acl_replay_is_counted_unrestored(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            updater.disturb_acl(pg, spec)
            pg.grant_noop = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.recover_acl(root, pg, spec)
            self.assertIn("ACL readback failed", caught.exception.message)
            self.assertNotIn("mega_app", pg.datacl["megaui"])

    def test_dl90_phases_are_monotonic(self):
        walked = updater.advance_phases(list(updater.PHASES))
        self.assertEqual(tuple(walked), updater.PHASES)
        with self.assertRaises(updater.UpdateError) as caught:
            updater.advance_phases(["writes-open", "prepared"])
        self.assertEqual(caught.exception.code, "PHASE_REGRESSION")

    def test_dl90_empty_catalog_fails_closed(self):
        spec, docker, pg = updater.open_world()
        pg.catalog_empty = True
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            with self.assertRaises(updater.UpdateError):
                updater.phase_updating_intent(spec, root, docker, pg)
            self.assertEqual(pg.revokes, [])
            self.assertEqual(updater.load_fence(root)["subphase"], "prepared")

    def test_dl90_precheck_contract_and_dl21_guards_remain(self):
        spec, docker, pg = updater.open_world()
        report = updater.precheck_runtime(spec, docker, pg)
        self.assertIn("preimage", report)
        self.assertEqual(report["preimage"]["orig_managed_db_acl"]["mega"], pg.datacl["mega"])
        self.assertTrue(updater.UPDATE_CHECK_OPEN)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        with tempfile.TemporaryDirectory() as root:
            Path(root, "backup-fence-state.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(updater.UpdateError) as caught:
                updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        pg.signal_backend = False
        with tempfile.TemporaryDirectory() as root:
            with _allow_authority():
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "BACKUP_CONSISTENCY_UNPROVABLE")
        spec, docker, pg = updater.open_world()
        spec["managed_roles"] = ["mega_app", "mega_admin"]
        with tempfile.TemporaryDirectory() as root:
            with _allow_authority():
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.precheck_foundations(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertEqual(updater.pairing_for(updater.base_spec(release_evidence=[]))["status"], "unpaired")

    def test_dl90_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        self.assertTrue(updater.UPDATE_CHECK_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)


class Dl90IsolationTests(unittest.TestCase):
    """The published port of the installed PostgreSQL closes with the barrier."""

    def _world(self):
        sql = updater.make_container("postgres")
        ports = {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "15433"}]}
        sql.update({"HostConfig": {"PortBindings": ports},
                    "NetworkSettings": {"Networks": {"mega2_default": {"Aliases": ["postgres"]}}, "Ports": dict(ports)}})
        return updater.open_world(services=[updater.make_container("mega2"), sql], sql_service="postgres")

    def test_dl90_fencing_closes_the_port_and_every_undo_opens_it(self):
        spec, docker, pg = self._world()
        open_port = ["postgres:15433->5432/tcp"]
        with tempfile.TemporaryDirectory() as root:
            updater.run_stage_a(spec, root, docker, pg)
            self.assertEqual(updater.published_endpoints(docker), [])
            self.assertTrue(docker.containers["postgres"]["running"])
            self.assertEqual(docker.containers["postgres"]["restart_policy"], "no")
            self.assertEqual(list(updater.load_fence(root)["sql_networks"]), ["mega2_default"])
            docker.run(["stop", "postgres"])
            docker.run(["start", "postgres"])
            self.assertEqual(updater.published_endpoints(docker), [])
            updater.recover_interrupted_update(updater.base_spec(services=spec["services"], sql_service="postgres"),
                                               root, docker, pg, updater.load_fence(root))
            self.assertEqual(updater.published_endpoints(docker), open_port)
            self.assertEqual(docker.containers["postgres"]["restart_policy"], "unless-stopped")
            self.assertTrue(docker.containers["mega2"]["running"])
            self.assertFalse(updater.fence_path(root).exists())

    def test_dl90_crash_between_the_record_and_the_barrier_reopens_the_route(self):
        for stop_at in ("update", "network"):
            spec, docker, pg = self._world()
            original = docker.run

            def lost(argv=None, *extra):
                result = original(argv, *extra)
                if argv[0] == stop_at and argv[-1] == "postgres":
                    raise KeyboardInterrupt("the process is lost")
                return result

            docker.run = lost
            with self.subTest(stop_at=stop_at), tempfile.TemporaryDirectory() as root:
                with self.assertRaises(KeyboardInterrupt):
                    updater.run_stage_a(spec, root, docker, pg)
                docker.run = original
                fence = updater.load_fence(root)
                self.assertEqual(fence["subphase"], "updating_intent")
                updater.recover_interrupted_update(spec, root, docker, pg, fence)
                self.assertEqual(updater.published_endpoints(docker), ["postgres:15433->5432/tcp"])
                self.assertEqual(docker.containers["postgres"]["restart_policy"], "unless-stopped")

    def test_dl90_live_barrier_needs_an_isolated_server_and_a_closed_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            spec, docker, _pg = self._world()
            pg = updater._CliPg.__new__(updater._CliPg)
            pg.spec, pg.dsn, pg._inside = spec, "postgresql://mega_admin@127.0.0.1:%d/mega" % port, None
            pg.host_15433 = pg.rustfs_writable = True
            docker.containers["postgres"]["Id"] = "c" * 64
            docker.containers["mega2"].update(running=False, status="exited", restart_policy="no")
            with self.assertRaises(updater.UpdateError) as attached:
                pg.close_write_barriers(docker)
            self.assertIn("not isolated", attached.exception.message)
            with tempfile.TemporaryDirectory() as root:
                updater.isolate_sql_service(spec, root, docker, updater.new_fence(spec))
            with mock.patch.object(updater.time, "sleep"), self.assertRaises(updater.UpdateError) as listening:
                pg.close_write_barriers(docker)
            self.assertIn("still accepts connections", listening.exception.message)
            self.assertTrue(pg.host_15433)
        pg.close_write_barriers(docker)
        self.assertFalse(pg.host_15433)
        # The controller now goes through the container, never through the host port.
        command, _env = pg._client_command("postgresql://mega_admin@127.0.0.1:%d/mega" % port, "s", ["-At"])
        self.assertEqual(command[:2], ["docker", "exec"])
        self.assertIn("c" * 64, command)
        self.assertIn("postgresql://mega_admin@127.0.0.1:5432/mega", command)
        self.assertNotIn(str(port), " ".join(command))


class Dl139Tests(unittest.TestCase):
    def _two_repositories(self):
        """One local image known in two repositories. The foreign digest comes first."""
        spec, docker, pg = updater.open_world()
        wanted, foreign = "a" * 64, "7" * 64
        digests = ["mirror.example/mega2@sha256:" + foreign, "docker.io/genedna/mega2@sha256:" + wanted]
        original = docker.run

        def run(argv=None, *extra):
            parts = list(argv or []) + list(extra)
            if parts[:2] == ["image", "inspect"] and "--format" not in parts:
                docker.calls.append(parts)
                return 0, json.dumps([{"Id": spec["candidate_image_id"], "RepoDigests": digests}]), ""
            return original(argv, *extra)

        docker.run = run
        return spec, docker, wanted, foreign

    def test_dl139_requested_digest_survives_a_foreign_first_repo_digest(self):
        spec, docker, wanted, _foreign = self._two_repositories()
        with mock.patch.dict(os.environ, {"MEGA2_UPDATE_CANDIDATES": json.dumps({"mega2": wanted})}):
            updater._ensure_candidate_image(spec, docker)
        svc = spec["services"][0]
        self.assertEqual((spec["candidate_digest"], svc["candidate_digest"]), (wanted, wanted))
        self.assertEqual(svc["registry_digest"], "sha256:" + wanted)
        self.assertEqual(updater._image_repo_digest(docker, "x", "genedna/mega2")[1], wanted)
        self.assertIsNone(updater._image_repo_digest(docker, "x", "genedna/other")[1])
        # The rollback pin still describes the installed image.
        self.assertEqual(updater._old_pin(svc, spec["old_image_id"])["digest"], "sha256:" + "c" * 64)

    def test_dl139_image_without_the_requested_digest_is_refused(self):
        spec, docker, _wanted, _foreign = self._two_repositories()
        with mock.patch.dict(os.environ, {"MEGA2_UPDATE_CANDIDATES": json.dumps({"mega2": "5" * 64})}):
            with self.assertRaises(updater.UpdateError) as caught:
                updater._ensure_candidate_image(spec, docker)
        self.assertEqual(caught.exception.code, "CANDIDATE_PULL_FAILED")

    def test_dl139_pull_that_returns_another_image_is_drift(self):
        spec, docker, _pg = updater.open_world()
        spec["services"][0]["candidate_image_id"] = spec["candidate_image_id"]
        docker.local_ids["genedna/mega2@sha256:" + spec["candidate_digest"]] = "sha256:" + "4" * 64
        with tempfile.TemporaryDirectory() as root, self.assertRaises(updater.UpdateError) as caught:
            updater.pull_candidates(spec, docker, root)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")

    def test_dl139_prepared_xacts_rechecked_after_kick(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            result = updater.phase_fencing(spec, root, docker, pg)
            self.assertIn("recheck", result["events"])
            self.assertLess(result["events"].index("terminate"), result["events"].index("recheck"))
            self.assertLess(result["events"].index("recheck"), result["events"].index("marker"))
            self.assertEqual(updater.recheck_prepared(pg, spec["managed_dbs"]), 0)
            self.assertTrue(any("pg_catalog.pg_prepared_xacts" in sql for sql, _params in pg.queries))
            pg.prepared = 1
            with self.assertRaises(updater.UpdateError) as caught:
                updater.recheck_prepared(pg, spec["managed_dbs"])
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")

    def test_dl139_pending_2pc_after_kick_restores_and_refuses(self):
        spec, docker, pg = updater.open_world()
        saved = dict(pg.datacl)
        with tempfile.TemporaryDirectory() as root:
            updater.phase_prepared(spec, root, docker)
            updater.phase_updating_intent(spec, root, docker, pg)
            pg.prepared = 1
            with self.assertRaises(updater.UpdateError) as caught:
                updater.phase_fencing(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREPARED_XACTS_PRESENT")
            fence = updater.load_fence(root)
            self.assertEqual(fence["subphase"], "updating_intent")
            self.assertEqual(pg.datacl, saved)
            self.assertTrue(docker.containers["mega2"]["running"])
            self.assertEqual(docker.containers["mega2"]["restart_policy"], "unless-stopped")
            self.assertTrue(pg.host_15433)
            self.assertTrue(pg.rustfs_writable)
            self.assertTrue(pg.can_connect("mega_app", "mega"))

    def test_dl139_empty_prepared_catalog_fails_closed(self):
        spec, _docker, pg = updater.open_world()
        pg.catalog_empty = True
        with self.assertRaises(updater.UpdateError) as caught:
            updater.recheck_prepared(pg, spec["managed_dbs"])
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")

    def test_dl139_pull_uses_sha256_inspects_local_id_and_candidate_tag_only(self):
        spec, docker, _pg = updater.open_world()
        local_id = "sha256:" + ("f" * 64)
        docker.local_ids["genedna/mega2@sha256:" + spec["candidate_digest"]] = local_id
        with tempfile.TemporaryDirectory() as root:
            result = updater.pull_candidates(spec, docker, root)
            pulled = result["results"][0]
            self.assertIn("@sha256:", pulled["ref"])
            self.assertEqual(pulled["tag"], "mega2-candidate/mega2/mega2:tx001")
            self.assertEqual(pulled["image_id"], local_id)
            self.assertNotEqual(pulled["image_id"], "sha256:" + spec["candidate_digest"])
            self.assertEqual(result["latest_mutations"], [])
            self.assertEqual(docker.latest_mutations, [])
            self.assertFalse(any(tag.endswith(":latest") for tag in docker.tags))
            self.assertTrue(any(call[0] == "pull" and "@sha256:" in call[-1] for call in docker.calls))
            self.assertTrue(any(call[:2] == ["image", "inspect"] for call in docker.calls))
            self.assertTrue(any(call[0] == "tag" and call[-1] == "mega2-candidate/mega2/mega2:tx001" for call in docker.calls))
            self.assertTrue(any(call[:2] == ["image", "ls"] and "--format" in call for call in docker.calls))

    def test_dl139_two_services_keep_distinct_digests_and_ids(self):
        spec, docker, _pg = updater.open_world()
        second = updater.make_container("megaui")
        second["repo"] = "genedna/megaui"
        second["candidate_digest"] = "c" * 64
        spec["services"].append(second)
        docker.seed(updater.base_spec(services=[second]))
        first_id = "sha256:" + ("1" * 64)
        second_id = "sha256:" + ("2" * 64)
        docker.local_ids["genedna/mega2@sha256:" + spec["candidate_digest"]] = first_id
        docker.local_ids["genedna/megaui@sha256:" + ("c" * 64)] = second_id
        with tempfile.TemporaryDirectory() as root:
            result = updater.pull_candidates(spec, docker, root)
            by_service = {item["service"]: item for item in result["results"]}
            self.assertEqual(by_service["mega2"]["ref"], "genedna/mega2@sha256:" + spec["candidate_digest"])
            self.assertEqual(by_service["megaui"]["ref"], "genedna/megaui@sha256:" + ("c" * 64))
            self.assertEqual(by_service["mega2"]["image_id"], first_id)
            self.assertEqual(by_service["megaui"]["image_id"], second_id)
            self.assertEqual(by_service["mega2"]["tag"], "mega2-candidate/mega2/mega2:tx001")
            self.assertEqual(by_service["megaui"]["tag"], "mega2-candidate/mega2/megaui:tx001")

    def test_dl139_latest_repoint_and_delete_are_rejected(self):
        spec, docker, _pg = updater.open_world()
        docker.tags["genedna/mega2:latest"] = spec["old_image_id"]
        original = docker.run

        def repoint(argv=None, *extra):
            result = original(argv, *extra)
            parts = list(argv) if isinstance(argv, (list, tuple)) else [argv]
            if parts and parts[0] == "tag" and not str(parts[-1]).endswith(":latest"):
                original(["tag", parts[1], "genedna/mega2:latest"])
            return result

        docker.run = repoint
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.pull_candidates(spec, docker, root)
            self.assertEqual(caught.exception.code, "LATEST_TAG_MUTATED")
        spec, docker, _pg = updater.open_world()
        docker.tags["genedna/mega2:latest"] = spec["old_image_id"]
        original = docker.run

        def delete_latest(argv=None, *extra):
            result = original(argv, *extra)
            parts = list(argv) if isinstance(argv, (list, tuple)) else [argv]
            if parts and parts[0] == "pull":
                docker.tags.pop("genedna/mega2:latest", None)
            return result

        docker.run = delete_latest
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.pull_candidates(spec, docker, root)
            self.assertEqual(caught.exception.code, "LATEST_TAG_MUTATED")

    def test_dl139_floating_pull_and_failed_tag_are_rejected(self):
        spec, docker, _pg = updater.open_world(candidate_digest="")
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.pull_candidates(spec, docker, root)
            self.assertEqual(caught.exception.code, "DIGEST_REQUIRED")
            self.assertEqual(docker.tags, {})
        spec, docker, _pg = updater.open_world()
        docker.tag_fail = True
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.pull_candidates(spec, docker, root)
            self.assertEqual(caught.exception.code, "CANDIDATE_TAG_FAILED")
            self.assertEqual(docker.tags, {})

    def test_dl139_verify_clone_measures_three_classes_and_ignores_caller_strings(self):
        spec, _docker, pg = updater.open_world(evidence="stamp_match", website_evidence="stamp_match")
        pg.clone_evidence["candidate"]["seaql_migrations"] = "seaql-v2"
        measured = updater.verify_clone(pg, spec)
        self.assertTrue(measured["needs_mega2_migration"])
        self.assertFalse(measured["needs_website_db_init_change"])
        self.assertEqual(measured["evidence"]["old"]["queue_control"], "queue-v1")
        self.assertEqual(measured["evidence"]["old"]["seaql_migrations"], "seaql-v1")
        self.assertEqual(measured["evidence"]["candidate"]["seaql_migrations"], "seaql-v2")
        self.assertEqual(measured["evidence"]["candidate"]["qualified_metadata_family"], "family-v1")
        pg.clone_evidence["candidate"]["seaql_migrations"] = "seaql-v1"
        pg.clone_evidence["candidate"]["website_db_init"] = "website-v2"
        website = updater.verify_clone(pg, spec)
        self.assertFalse(website["needs_mega2_migration"])
        self.assertTrue(website["needs_website_db_init_change"])

    def test_dl139_missing_clone_evidence_refuses(self):
        spec, _docker, pg = updater.open_world()
        del pg.clone_evidence["candidate"]["queue_control"]
        with self.assertRaises(updater.UpdateError) as caught:
            updater.verify_clone(pg, spec)
        self.assertEqual(caught.exception.code, "INIT_EVIDENCE_AMBIGUOUS")
        spec, _docker, pg = updater.open_world()
        del pg.clone_evidence["old"]["website_db_init"]
        with self.assertRaises(updater.UpdateError) as caught:
            updater.verify_clone(pg, spec)
        self.assertEqual(caught.exception.code, "INIT_EVIDENCE_AMBIGUOUS")

    def test_dl139_website_flag_is_not_borrowed_and_storage_only_skips_it(self):
        spec, _docker, pg = updater.open_world()
        pg.clone_evidence["candidate"]["qualified_metadata_family"] = "family-v2"
        measured = updater.verify_clone(pg, spec)
        self.assertTrue(measured["needs_mega2_migration"])
        self.assertFalse(measured["needs_website_db_init_change"])
        spec, _docker, pg = updater.open_world(mode="storage-only")
        pg.clone_evidence["candidate"]["website_db_init"] = "website-v2"
        storage = updater.verify_clone(pg, spec)
        self.assertFalse(storage["needs_mega2_migration"])
        self.assertFalse(storage["needs_website_db_init_change"])
        self.assertFalse(storage["has_website_db_init"])
        self.assertIsNone(storage["evidence"]["website"])

    def test_dl139_rows_three_and_four_require_both_migrate_conditions(self):
        missed = 0
        for mode in ("storage-only", "megaui"):
            for supported, url in (
                (False, "postgresql://migrator@db.internal:5432/mega"),
                (True, None),
                (False, None),
            ):
                spec = updater.base_spec(
                    mode=mode,
                    needs_mega2_migration=True,
                    migrator_supported=supported,
                    external_mega2_migrator_url=url,
                )
                try:
                    updater.classify_row(spec)
                except updater.UpdateError as exc:
                    if exc.code != "MEGA2_STANDALONE_MIGRATE_UNSUPPORTED":
                        missed += 1
                else:
                    missed += 1
        self.assertEqual(missed, 0)
        row3 = updater.classify_row(
            updater.base_spec(
                mode="storage-only",
                needs_mega2_migration=True,
                migrator_supported=True,
                external_mega2_migrator_url="postgresql://migrator@db.internal:5432/mega",
            )
        )
        row4 = updater.classify_row(
            updater.base_spec(
                mode="megaui",
                needs_mega2_migration=True,
                migrator_supported=True,
                external_mega2_migrator_url="postgresql://migrator@db.internal:5432/mega",
            )
        )
        website_only = updater.classify_row(
            updater.base_spec(
                mode="megaui",
                needs_mega2_migration=False,
                needs_website_db_init_change=True,
                migrator_supported=False,
            )
        )
        self.assertEqual(row3["row"], 3)
        self.assertEqual(row4["row"], 4)
        self.assertEqual(website_only["row"], 4)
        self.assertEqual(updater.classify_row(updater.base_spec(mode="storage-only"))["row"], 1)
        self.assertEqual(updater.classify_row(updater.base_spec(mode="megaui"))["row"], 2)

    def test_dl139_help_probe_binds_image_ids_after_pull(self):
        spec, docker, pg = updater.open_world()
        local_id = "sha256:" + ("f" * 64)
        docker.local_ids["genedna/mega2@sha256:" + spec["candidate_digest"]] = local_id
        docker.help_by_image[spec["old_image_id"]] = docker.help_text
        docker.help_by_image[local_id] = docker.help_text
        with tempfile.TemporaryDirectory() as root:
            result = updater.run_stage_a(spec, root, docker, pg)
            fence = updater.load_fence(root)
            probe = result["help_probe"]
            self.assertEqual(set(probe), {"old", "candidate"})
            self.assertEqual(probe["old"]["image_id"], spec["old_image_id"])
            self.assertEqual(probe["candidate"]["image_id"], local_id)
            self.assertEqual(fence["help_probe"], probe)
            self.assertEqual(fence["candidate_images"]["mega2"], local_id)
            pull_at = next(i for i, call in enumerate(docker.calls) if call and call[0] == "pull")
            for label in ("old", "candidate"):
                argv = probe[label]["argv"]
                self.assertEqual(argv[0], "run")
                self.assertIn("--network", argv)
                self.assertIn("none", argv)
                self.assertIn(probe[label]["image_id"], argv)
                self.assertIn("--help", argv)
                self.assertTrue(probe[label]["supported"])
                self.assertEqual(probe[label]["rc"], 0)
                self.assertTrue(all(probe[label]["flags"].values()))
                probe_at = docker.calls.index(argv)
                self.assertLess(pull_at, probe_at)
            self.assertNotEqual(probe["old"]["argv"], probe["candidate"]["argv"])
            self.assertFalse(any(call[:2] == ["--help", "old"] or call[:2] == ["--help", "candidate"] for call in docker.calls))

    def test_dl139_help_probe_distinguishes_images_and_checks_rc(self):
        def candidate_lacks_flags(spec, docker):
            docker.help_by_image[spec["old_image_id"]] = docker.help_text
            docker.help_by_image[spec["candidate_image_id"]] = "--mode\n"

        def probe_fails(_spec, docker):
            docker.help_rc = 1

        for break_probe in (candidate_lacks_flags, probe_fails):
            spec, docker, pg = updater.open_world(needs_rebind=True, dep_dl_07=True)
            break_probe(spec, docker)
            with tempfile.TemporaryDirectory() as root:
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.run_stage_a(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, "MEGA2_IDENTITY_REBIND_UNSUPPORTED")
                self.assertFalse(updater.fence_path(root).exists())
                self.assertEqual(docker.tags, {})
                self.assertTrue(docker.containers["mega2"]["running"])
            # Without a rebind the images only record that they lack the command.
            spec, docker, pg = updater.open_world()
            break_probe(spec, docker)
            with tempfile.TemporaryDirectory() as root:
                updater.run_stage_a(spec, root, docker, pg)
                self.assertFalse(updater.load_fence(root)["help_probe"]["candidate"]["supported"])

    def test_dl139_clone_is_measured_before_production_changes(self):
        spec, docker, pg = updater.open_world()
        seen = []
        original = pg.open_verify_clone

        def opened(*args):
            seen.append((updater.fence_path(root).exists(), updater.stop_count(docker), list(pg.revokes)))
            return original(*args)

        pg.open_verify_clone = opened
        with tempfile.TemporaryDirectory() as root:
            updater.run_stage_a(spec, root, docker, pg)
        self.assertEqual(seen, [(False, 0, [])])
        self.assertTrue(pg.clones[0].closed)
        for setup, code in (("clone_start_fail", "INIT_EVIDENCE_AMBIGUOUS"),
                            ("clone_bound", "MEGA2_IDENTITY_REBIND_UNSUPPORTED")):
            spec, docker, pg = updater.open_world()
            setattr(pg, setup, True)
            with tempfile.TemporaryDirectory() as root:
                with self.assertRaises(updater.UpdateError) as caught:
                    updater.run_stage_a(spec, root, docker, pg)
                self.assertEqual(caught.exception.code, code)
                self.assertFalse(updater.fence_path(root).exists())
            self.assertEqual((docker.tags, pg.revokes, updater.stop_count(docker)), ({}, [], 0))
            self.assertTrue(pg.clones[0].closed)

    def test_dl139_residual_fence_is_refused_and_bytes_stay(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            updater.write_fence(
                root,
                {
                    "tx_id": "prior",
                    "subphase": "fencing_services_and_db",
                    "acl_revert_intent": True,
                    "generation": spec["generation"],
                    "project": spec["project"],
                    "managed_dbs": list(spec["managed_dbs"]),
                    "managed_roles": list(spec["managed_roles"]),
                },
            )
            before = updater.fence_path(root).read_bytes()
            with self.assertRaises(updater.UpdateError) as caught:
                updater.run_stage_a(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertEqual(updater.fence_path(root).read_bytes(), before)
            self.assertFalse(any(call and call[0] == "pull" for call in docker.calls))
            self.assertTrue(docker.containers["mega2"]["running"])

    def test_dl139_stage_a_uses_measured_evidence_and_refuses_unsupported_rows(self):
        spec, docker, pg = updater.open_world(
            evidence="stamp_match",
            needs_mega2_migration=False,
            migrator_supported=False,
            external_mega2_migrator_url=None,
        )
        pg.clone_evidence["candidate"]["seaql_migrations"] = "seaql-v2"
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.run_stage_a(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MEGA2_STANDALONE_MIGRATE_UNSUPPORTED")
        spec, docker, pg = updater.open_world(mode="storage-only")
        pg.clone_evidence["candidate"]["queue_control"] = "queue-v2"
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(updater.UpdateError) as caught:
                updater.run_stage_a(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "MEGA2_STANDALONE_MIGRATE_UNSUPPORTED")
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            result = updater.run_stage_a(spec, root, docker, pg)
            self.assertEqual(result["row"]["row"], 2)
            self.assertFalse(result["spec"]["needs_mega2_migration"])
            self.assertFalse(result["spec"]["needs_website_db_init_change"])
            self.assertNotIn("evidence", result["spec"])
            self.assertIn("@sha256:", result["pull"]["results"][0]["ref"])
            self.assertEqual(result["pull"]["results"][0]["tag"], "mega2-candidate/mega2/mega2:tx001")
            self.assertEqual(set(result["help_probe"]), {"old", "candidate"})
            self.assertEqual(updater.load_fence(root)["help_probe"], result["help_probe"])
            self.assertIn("recheck", result["fencing"]["events"])
            self.assertTrue(updater.UPDATE_CLI_OPEN)

    def test_dl139_dl87_downgrade_guard_and_platform_passthrough_remain(self):
        pinned = {"mega2": {"image_ref": "genedna/mega2:1.4.0"}, "postgres": {"image_ref": "postgres:16"}}
        matched = {"mega2": "genedna/mega2:1.4.0", "postgres": "postgres:16"}
        extra = dict(matched)
        extra["views"] = "genedna/views:1"
        self.assertTrue(download_pull.should_downgrade(pinned, matched))
        self.assertFalse(download_pull.should_downgrade(pinned, extra))
        argv = download_pull.compose_pull_argv("mega2", ["compose.yml"], ["mega2"], platform="linux/amd64")
        self.assertIn("--platform", argv)
        self.assertIn("linux/amd64", argv)
        self.assertIn("CANDIDATE_CLEANUP_FAILED", Path(download_pull.__file__).read_text(encoding="utf-8"))

    def test_dl139_cli_stays_closed(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        self.assertTrue(updater.UPDATE_CHECK_OPEN)
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl90_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        plain = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(plain.returncode, 0, plain.stderr)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", plain.stdout + plain.stderr)

    def test_dl139_update_entry_point_dispatches(self):
        sh = Path(__file__).resolve().parents[2] / "scripts" / "deploy_local" / "sh_40_ops.sh"
        checked = subprocess.run(["bash", str(sh), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        closed = _isolated_update(["bash", str(sh), "update"])
        self.assertNotEqual(closed.returncode, 0, closed.stderr)
        self.assertNotIn("UPDATE_NOT_YET_ENABLED", closed.stdout + closed.stderr)
        self.assertIn("UPDATE_PRECHECK_FAILED", closed.stdout + closed.stderr)
        self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", closed.stdout + closed.stderr)
