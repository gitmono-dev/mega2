"""DL-77: writes-open, steady pin and the open update CLI."""
import contextlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import download_pull
from deploy_local.py import manifest
from deploy_local.py import updater
from deploy_local.py.manifest import ManifestSyncError, manifest_path, pending_sync_path


ROOT = Path(__file__).resolve().parents[2]
OPS = ROOT / "scripts" / "deploy_local" / "sh_40_ops.sh"
WIZARD = ROOT / "scripts" / "deploy_local" / "sh_10_wizard.sh"
BUNDLE = ROOT / "deploy-local.sh"


def write_manifest(root, **overrides):
    document = {
        "schema_version": 1,
        "deployment_id": "dep-fixture",
        "project": "mega2",
        "authority_root": str(Path(root)),
        "manifest_version": 1,
        "generation": 3,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    document.update(overrides)
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def authority_fixture(deploy_dir, **overrides):
    root = Path(deploy_dir) / "secrets" / "mega2"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    write_manifest(root, authority_root=str(root), **overrides)
    return root


class Boom:
    def __init__(self):
        self.calls = 0

    def __call__(self, directory):
        # Fail after manifest replacement, not during the preceding intent sync.
        doc = json.loads((Path(directory) / "deployment-manifest.json").read_text(encoding="utf-8"))
        if not doc.get("writes_open_tx"):
            return
        self.calls += 1
        if self.calls == 1:
            raise OSError("directory sync failed")


class InspectDocker:
    def __init__(self, tags):
        self.tags = dict(tags)

    def run(self, *args):
        parts = [str(item) for item in args]
        if parts[:2] == ["image", "inspect"] and parts[2] in self.tags:
            return 0, json.dumps({"Id": self.tags[parts[2]]}), ""
        return 1, "", "no such image"


def arm_commit_evidence(spec, root, pg, docker):
    pinned, pinned_ids = updater._candidate_pins(spec, {})
    document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
    document["pinned_images"] = pinned
    document["generation"] = int(spec["generation"]) + 1
    document["writes_open_tx"] = spec["tx_id"]
    document["writes_open_unlocked"] = False
    write_manifest(root, **document)
    fence = updater.new_fence(spec)
    fence["subphase"] = "writes-open"
    fence["writes_open_commit"] = {
        "tx_id": spec["tx_id"],
        "project": spec["project"],
        "generation": document["generation"],
        "pinned_ids": pinned_ids,
    }
    fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
    fence["outbox_fingerprint"] = pg.outbox_fingerprint()
    updater.write_fence(root, fence)
    for svc in spec["services"]:
        if svc.get("existed", True):
            docker.tags["mega2-active/%s/%s:current" % (spec["project"], svc["name"])] = pinned_ids[svc["name"]]
    return document, fence


CANDIDATE_DIGEST = "7cfc08c81cabfd5aa1c0d7673bbabb76e87ec891e799f33cfe3ebc40e1f9e00e"
# Both fixture images are PostgreSQL images, so their psql runs the statements
# of the deployed services. Only the candidate (version 18) changes anything.
MEGA2_SCRIPT = """
trap 'exit 0' TERM
v=$(postgres --version)
psql "$MEGA_DATABASE__DB_URL" -v ON_ERROR_STOP=1 -c "INSERT INTO boot_log VALUES ('$v')" || exit 7
while :; do sleep 0.2; done
"""
WEBSITE_SCRIPT = """
case "$(postgres --version)" in *" 18."*) ;; *) exit 0;; esac
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 <<'SQL' || exit 8
CREATE TABLE IF NOT EXISTS pages_v18 (id int);
DELETE FROM pages WHERE body = 'dropped by the migration';
UPDATE pages SET body = 'rewritten' WHERE body = 'original';
ALTER TABLE pages ADD COLUMN IF NOT EXISTS lang text DEFAULT 'en';
INSERT INTO __drizzle_migrations SELECT 2, 'v18' WHERE NOT EXISTS (SELECT 1 FROM __drizzle_migrations WHERE id = 2);
SQL
[ -n "$DEPLOYED_SERVICE" ] && exit 0
[ "$(psql "$DATABASE_URL" -At -c 'SELECT count(*) FROM fail_in_production')" = 0 ] || exit 9
"""
SETUP_SQL = """
CREATE ROLE mega_admin LOGIN NOSUPERUSER CREATEROLE PASSWORD 'probe';
CREATE ROLE mega_app LOGIN NOSUPERUSER PASSWORD 'probe';
CREATE ROLE web_app LOGIN NOSUPERUSER PASSWORD 'probe';
CREATE ROLE web_migrator LOGIN NOSUPERUSER PASSWORD 'probe';
CREATE ROLE "odd-Role" NOLOGIN;
GRANT mega_app, web_app, web_migrator TO mega_admin WITH ADMIN TRUE, INHERIT FALSE, SET FALSE;
GRANT pg_monitor, pg_signal_backend, pg_read_all_data TO mega_admin;
CREATE DATABASE mega OWNER mega_admin;
CREATE DATABASE megaui OWNER mega_admin;
CREATE DATABASE "B" OWNER mega_admin;
CREATE ROLE app LOGIN;
GRANT CONNECT ON DATABASE "B" TO app;
REVOKE CONNECT ON DATABASE "B" FROM PUBLIC;
REVOKE CONNECT ON DATABASE megaui FROM PUBLIC;
GRANT CONNECT ON DATABASE megaui TO web_app, web_migrator;
GRANT CONNECT ON DATABASE mega TO web_migrator;
GRANT CONNECT ON DATABASE megaui TO "odd-Role" WITH GRANT OPTION;
ALTER DATABASE megaui SET statement_timeout = '61s';
ALTER ROLE web_app IN DATABASE megaui SET search_path = "$user", public;
\\c mega
GRANT CREATE, USAGE ON SCHEMA public TO mega_app, mega_admin;
SET ROLE mega_app;
CREATE TABLE boot_log (version text);
CREATE TABLE seaql_migrations (version text PRIMARY KEY, applied_at bigint);
INSERT INTO seaql_migrations VALUES ('m1', 1);
CREATE TABLE cl_webhook_outbox (id int, payload text);
INSERT INTO cl_webhook_outbox VALUES (1, 'keep');
RESET ROLE;
\\c megaui
GRANT CREATE, USAGE ON SCHEMA public TO web_app, web_migrator, mega_admin;
SET ROLE web_migrator;
CREATE TABLE pages (id serial PRIMARY KEY, body text);
INSERT INTO pages (body) VALUES ('original'), ('dropped by the migration');
CREATE TABLE __drizzle_migrations (id int, hash text);
INSERT INTO __drizzle_migrations VALUES (1, 'v16');
CREATE TABLE fail_in_production (reason text);
GRANT SELECT ON ALL TABLES IN SCHEMA public TO web_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO mega_admin;
RESET ROLE;
SET ROLE mega_admin;
GRANT web_migrator TO mega_admin WITH INHERIT FALSE, SET TRUE;
RESET ROLE;
\\c B
GRANT CREATE ON SCHEMA public TO mega_admin;
"""


class EngineWorld:
    """One deployment on the real Docker engine with real PostgreSQL servers."""

    def __init__(self, case, topology):
        self.case = case
        self.topology = topology
        self.postgres_repo = os.environ.get("MEGA2_INSTALLER_TEST_POSTGRES_REPO", "postgres")
        self.postgres_image = self.postgres_repo + ":16"
        self.project = "w5ctail" + os.urandom(3).hex()
        self.pg_name = self.project + "-pg"
        self.auth = "mega2-auth-" + self.project
        self.data = self.project + "-pgdata"
        self.iso = tempfile.TemporaryDirectory()
        case.addCleanup(self.iso.cleanup)
        case.addCleanup(self.remove)
        self.home = Path(self.iso.name).resolve()
        os.chmod(self.home, 0o700)
        self.root = self.home / "secrets" / self.project
        self.root.mkdir(parents=True, mode=0o700)
        os.chmod(self.root, 0o700)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.start()

    def docker(self, *argv, check=True, stdin=None):
        proc = subprocess.run(["docker", *argv], input=stdin, capture_output=True, text=True)
        if check and proc.returncode != 0:
            self.case.fail("%s\n%s\n%s" % (argv, proc.stdout, proc.stderr))
        return proc.stdout.strip()

    def dsn(self, role, database, host=None):
        return "postgresql://%s:probe@%s/%s" % (role, host or self.admin_address, database)

    def sql(self, database, text):
        return self.docker("exec", "-i", self.pg_name, "psql", "-X", "-q", "-At", "-U", "postgres", "-d", database,
                           "-v", "ON_ERROR_STOP=1", stdin=text)

    def start(self):
        compose = ["--label", "com.docker.compose.project=" + self.project]
        builtin = self.topology == "builtin"
        labels = compose + ["--label", "com.docker.compose.service=postgres"] if builtin else []
        self.docker("network", "create", self.project)
        self.docker("run", "-d", "--name", self.pg_name, *labels, "--restart", "unless-stopped",
                    "--network", self.project, "--network-alias", "postgres", "-e", "POSTGRES_PASSWORD=probe",
                    "-v", self.data + ":/var/lib/postgresql/data", "-p", "127.0.0.1:%d:5432" % self.port, self.postgres_image)
        # Real update tools run on the daemon's default bridge. Give them a
        # direct route to fixture PostgreSQL without relying on Docker Desktop's
        # host.docker.internal forwarding of a loopback-only published port.
        self.docker("network", "connect", "bridge", self.pg_name)
        bridge_ip = self.docker("inspect", "--format",
                                '{{(index .NetworkSettings.Networks "bridge").IPAddress}}', self.pg_name)
        self.case.assertTrue(bridge_ip, "PostgreSQL has no Docker bridge address")
        self.admin_address = bridge_ip + ":5432"
        for _ in range(120):
            # The bootstrap server accepts only Unix sockets before its final restart.
            probe = subprocess.run(["docker", "exec", self.pg_name, "pg_isready", "-h", "127.0.0.1"], capture_output=True)
            if probe.returncode == 0:
                break
            time.sleep(0.25)
        else:
            self.case.fail("PostgreSQL did not start")
        self.sql("postgres", SETUP_SQL)
        self.deployment_id = "dep-" + self.project
        self.manifest = write_manifest(self.root, project=self.project, deployment_id=self.deployment_id)
        owned = ["--label", "com.mega2.deployment_id=" + self.deployment_id,
                 "--label", "com.mega2.authority_root=" + str(self.root),
                 "--label", "com.mega2.project=" + self.project, "--label", "com.mega2.authority_schema=1"]
        self.docker("volume", "create", *owned, self.auth)
        self.docker("run", "-d", "--name", self.auth, "--restart", "always", *owned,
                    "-v", self.auth + ":" + manifest.PIN_MOUNT_TARGET + ":ro",
                    "--entrypoint", "sleep", self.postgres_image, "3600")
        inside = "postgres:5432" if builtin else None
        for service, restart, env, script in (
            ("mega2", "unless-stopped", {"MEGA_DATABASE__DB_URL": self.dsn("mega_app", "mega", "postgres:5432")}, MEGA2_SCRIPT),
            ("megaui-next", "always", {"DATABASE_URL": self.dsn("web_app", "megaui", "postgres:5432")},
             "trap 'exit 0' TERM; while :; do sleep 0.2; done"),
            ("website-db-init", "no", {"DATABASE_URL": self.dsn("web_migrator", "megaui", "postgres:5432"),
                                       "DEPLOYED_SERVICE": "1"}, WEBSITE_SCRIPT),
        ):
            argv = ["run", "-d", "--name", "%s-%s" % (self.project, service), *compose,
                    "--label", "com.docker.compose.service=" + service, "--restart", restart,
                    "--network", self.project, "--network-alias", service]
            for key, value in env.items():
                argv += ["-e", "%s=%s" % (key, value)]
            self.docker(*argv, self.postgres_image, "sh", "-c", script)
        self.docker("wait", self.project + "-website-db-init")
        self.wait_for_boot(1)
        local = str(self.home / "local-authority")
        manifest.establish_local_authority_record(self.deployment_id, self.project, self.root, manifest.DockerClient(),
                                                  environ={"MEGA2_LOCAL_AUTHORITY_DIR": local})
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.home), "TMPDIR": str(self.home),
            "PYTHONDONTWRITEBYTECODE": "1", "MEGA2_LOCAL_AUTHORITY_DIR": local,
            "MEGA2_DEPLOY_DIR": str(self.home), "MEGA2_PROJECT": self.project,
            "MEGA2_UPDATE_PG_DSN": self.dsn("mega_admin", "mega"),
            "MEGA2_UPDATE_CANDIDATES": json.dumps({"mega2": CANDIDATE_DIGEST, "website-db-init": CANDIDATE_DIGEST}),
            "MEGA2_UPDATE_UNRELATED_DB": "B",
        }
        if not inside:
            self.env.update({
                "MEGA2_UPDATE_BUSINESS_DSN": self.dsn("mega_app", "mega"),
                "MEGA2_UPDATE_MEGAUI_DSN": self.dsn("web_app", "megaui"),
                "MEGA2_UPDATE_MIGRATOR_DSN": self.dsn("web_migrator", "megaui"),
            })
        for key in ("DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT"):
            if os.environ.get(key):
                self.env[key] = os.environ[key]
        # The isolated installer HOME must still find user-installed Compose plugins.
        self.env.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))
        self.env.setdefault("DOCKER_HOST", self.docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}"))

    def wait_for_boot(self, count):
        for _ in range(100):
            if self.sql("mega", "SELECT count(*) FROM boot_log") == str(count):
                return
            time.sleep(0.1)
        self.case.fail("the mega2 service did not reach its database")

    def update(self):
        return subprocess.run([str(BUNDLE), "--non-interactive", "update"], cwd=str(ROOT), env=self.env,
                              capture_output=True, text=True)

    def crash(self, patch):
        """Run the update and lose the process where ``patch`` says."""
        script = ("import os, sys\nsys.path.insert(0, %r)\nfrom deploy_local.py import updater\n"
                  "def after(owner, name, when=lambda *a: True):\n"
                  "    real = getattr(owner, name)\n"
                  "    def crashing(*args, **kwargs):\n"
                  "        result = real(*args, **kwargs)\n"
                  "        if when(*args):\n            os._exit(137)\n"
                  "        return result\n"
                  "    setattr(owner, name, crashing)\n%s\n"
                  "sys.exit(updater.cli(['--non-interactive', 'update']))\n") % (str(ROOT / "scripts"), patch)
        proc = subprocess.run([sys.executable, "-I", "-B", "-c", script], cwd=str(ROOT), env=self.env,
                              capture_output=True, text=True)
        self.case.assertEqual(proc.returncode, 137, proc.stdout + proc.stderr)
        return proc

    def fence(self):
        path = self.root / "update-fence-state.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def state(self):
        """Everything of production that a rolled-back update must leave alone."""
        dump = {}
        for db in ("mega", "megaui", "B"):
            text = self.docker("exec", self.pg_name, "pg_dump", "-U", "postgres", "-d", db)
            dump[db] = [line for line in text.splitlines() if not line.startswith(("\\restrict", "\\unrestrict"))]
        # The restarted old service logs its own start.
        dump["mega"] = [line for line in dump["mega"] if not line.startswith("postgres (PostgreSQL) 16")]
        acl = self.sql("postgres", "SELECT d.datname, COALESCE(a.grantee::regrole::text, ''), a.privilege_type, a.is_grantable "
                       "FROM pg_database d, aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a ORDER BY 1, 2, 3")
        settings = self.sql("postgres", "SELECT setdatabase, setrole, setconfig FROM pg_db_role_setting ORDER BY 1, 2")
        roles = self.sql("postgres", "SELECT rolname, rolconnlimit FROM pg_roles ORDER BY 1")
        roles += self.sql("postgres", "SELECT roleid::regrole, member::regrole, grantor::regrole, admin_option, "
                          "inherit_option, set_option FROM pg_auth_members ORDER BY 1, 2, 3")
        services = {}
        for service in ("mega2", "megaui-next", "website-db-init"):
            row = json.loads(self.docker("inspect", "%s-%s" % (self.project, service)))[0]
            services[service] = (row["Image"], row["State"]["Running"], row["HostConfig"]["RestartPolicy"]["Name"],
                                 row["Config"]["Cmd"], sorted(item for item in row["Config"]["Env"]
                                                              if re.match("MEGA|DATABASE|DEPLOYED", item)))
        return {"dump": dump, "acl": acl, "settings": settings, "roles": roles, "services": services}

    def leftovers(self):
        found = [str(path.name) for path in self.root.iterdir()
                 if re.search(r"tx[0-9a-f]{8}|fence", path.name)]
        found += [tag for tag in self.docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}").splitlines()
                  if self.project in tag and not tag.startswith("mega2-active/")]
        for kind in (("ps", "-a"), ("network", "ls")):
            name = "{{.Names}}" if kind[0] == "ps" else "{{.Name}}"
            found += self.docker(*kind, "--filter", "label=mega2.project=" + self.project, "--format", name).split()
        return found

    def remove(self):
        for listing, removal in (
            (("ps", "-aq", "--filter", "label=mega2.project=" + self.project), ("rm", "-fv")),
            (("ps", "-aq", "--filter", "label=com.docker.compose.project=" + self.project), ("rm", "-fv")),
            (("ps", "-aq", "--filter", "label=com.mega2.project=" + self.project), ("rm", "-fv")),
            (("network", "ls", "-q", "--filter", "label=mega2.project=" + self.project), ("network", "rm")),
        ):
            for ref in self.docker(*listing, check=False).split():
                self.docker(*removal, ref, check=False)
        # The last crash of a test leaves the project lock behind.
        self.docker("rm", "-fv", self.pg_name, self.auth, "mega2-lock-" + self.project, check=False)
        self.docker("volume", "rm", "-f", self.auth, self.data, check=False)
        self.docker("network", "rm", self.project, check=False)
        for tag in self.docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}", check=False).splitlines():
            if re.match(r"mega2-(candidate|rollback|active)/%s/" % self.project, tag):
                self.docker("rmi", tag, check=False)


class EngineUpdateTests(unittest.TestCase):
    """The public command on a real engine. No updater function is replaced."""

    maxDiff = 4000

    def assertUpdated(self, world, proc, before, generation):
        blob = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, blob)
        self.assertEqual(json.loads(proc.stdout.strip().splitlines()[-1]),
                         {"generation": generation, "unlocked": True, "updated": True})
        after = world.state()
        self.assertEqual(world.sql("megaui", "SELECT body, lang FROM pages"), "rewritten|en")
        self.assertEqual(world.sql("mega", "SELECT payload FROM cl_webhook_outbox"), "keep")
        self.assertEqual(world.sql("mega", "SELECT count(*) FROM boot_log WHERE version LIKE '% 18.%'"), "1")
        for key in ("acl", "settings", "roles"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["dump"]["B"], before["dump"]["B"])
        # The local ID of a fixed digest depends on the platform and Docker image store.
        candidate_ref = world.postgres_repo + "@sha256:" + CANDIDATE_DIGEST
        candidate_id = world.docker("image", "inspect", candidate_ref, "--format", "{{.Id}}")
        for service, old in before["services"].items():
            image = old[0] if service == "megaui-next" else candidate_id
            self.assertEqual(after["services"][service], (image, *old[1:]), service)
        saved = json.loads(world.manifest.read_text(encoding="utf-8"))
        self.assertEqual(saved["generation"], generation)
        self.assertEqual(saved["pg_identity_recorded"],
                         world.sql("postgres", "SELECT system_identifier FROM pg_control_system()"))
        self.assertEqual(saved["pinned_images"]["mega2"]["image_id"], candidate_id)
        self.assertEqual(world.docker("image", "inspect", "mega2-active/%s/mega2:current" % world.project,
                                      "--format", "{{.Id}}"), candidate_id)
        self.assertIn("pull_policy: never", (world.root / "pinned-images-override.yml").read_text(encoding="utf-8"))
        self.assertEqual(world.leftovers(), [])

    def test_dl49_failed_migration_restores_data_and_schema_then_update_succeeds(self):
        world = EngineWorld(self, "builtin")
        world.sql("megaui", "INSERT INTO fail_in_production VALUES ('stop after the migration')")
        before = world.state()
        failed = world.update()
        blob = failed.stdout + failed.stderr
        self.assertNotEqual(failed.returncode, 0, blob)
        self.assertIn("stage B migrator helper failed with status 9", blob)
        self.assertNotIn("rollback is incomplete", blob)
        self.assertEqual(world.state(), before)
        self.assertEqual(world.leftovers(), [])
        saved = json.loads(world.manifest.read_text(encoding="utf-8"))
        self.assertEqual(saved["generation"], 3)
        world.sql("megaui", "DELETE FROM fail_in_production")
        self.assertUpdated(world, world.update(), before, 4)

    def test_dl140_each_crash_before_the_commit_is_reentered_by_the_public_command(self):
        world = EngineWorld(self, "external")
        before = world.state()
        # Each role proves its own login, and the cluster has an independent identity.
        for change, code in (
            ({"MEGA2_UPDATE_MEGA2_MIGRATOR_DSN": world.dsn("web_migrator", "mega").replace(":probe@", ":wrong@")},
             "password authentication failed"),
            ({"MEGA2_UPDATE_PG_SYSTEM_IDENTIFIER": "1"}, "PG_IDENTITY_METADATA_MISMATCH"),
        ):
            with mock.patch.dict(world.env, change):
                refused = world.update()
            self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
            self.assertIn(code, refused.stderr)
            self.assertEqual(world.leftovers(), [])
        self.assertEqual(world.state(), before)
        after_intent = "after(updater, 'phase_updating_intent')"
        after_fencing = "after(updater, 'phase_fencing')"
        in_stage_b = ("after(updater._CliDocker, 'run', lambda self, argv=None, *a: "
                      "bool(argv) and argv[0] == 'run' and any('stage-b-website' in str(p) for p in argv))")
        world.crash(after_intent)
        self.assertEqual(world.fence()["subphase"], "updating_intent")
        recovered = world.crash(after_fencing)
        self.assertIn("UPDATE_RECOVERED phase=updating_intent", recovered.stderr)
        self.assertEqual(world.fence()["subphase"], "fencing_services_and_db")
        self.assertEqual(world.sql("postgres", "SELECT has_database_privilege('web_app', 'megaui', 'CONNECT')"), "f")
        recovered = world.crash(in_stage_b)
        self.assertIn("UPDATE_RECOVERED phase=fencing_services_and_db", recovered.stderr)
        self.assertEqual(world.fence()["subphase"], "stage_b_mutating")
        self.assertNotEqual(world.state()["dump"]["megaui"], before["dump"]["megaui"])
        world.sql("postgres", "ALTER DATABASE megaui SET work_mem = '64MB'; ALTER DATABASE megaui RESET statement_timeout; "
                  "ALTER ROLE web_app IN DATABASE megaui SET search_path = other; ALTER ROLE web_app CONNECTION LIMIT 3")
        # This run restores the data first. The snapshot is taken before it changes anything again.
        world.crash("after(updater, 'recover_interrupted_update')")
        self.assertEqual(world.state(), before)
        # Only the tool containers of the lost process remain. The next run removes them.
        self.assertEqual([item for item in world.leftovers() if not item.startswith("mega2-upd-")], [])

    def test_dl77_commit_rolls_forward_after_a_failed_directory_sync_and_a_crash(self):
        world = EngineWorld(self, "external")
        before = world.state()
        in_directory_sync = """
real = updater._manifest().sync_manifest_durable
def failing(path, document, dir_sync=None):
    if not document.get('writes_open_tx'):
        return real(path, document, dir_sync=dir_sync)
    def broken(directory):
        raise OSError('directory sync failed')
    try:
        return real(path, document, dir_sync=broken)
    except Exception:
        os._exit(137)
updater._manifest().sync_manifest_durable = failing
"""
        world.crash(in_directory_sync)
        self.assertEqual(world.fence()["subphase"], "writes-open")
        self.assertTrue(pending_sync_path(world.manifest).exists())
        self.assertEqual(world.sql("postgres", "SELECT has_database_privilege('web_app', 'megaui', 'CONNECT')"), "f")
        # The commit is durable from here on, so the next runs only roll forward.
        world.crash("after(updater, '_open_production_entry')")
        self.assertFalse(pending_sync_path(world.manifest).exists())
        self.assertFalse(json.loads(world.manifest.read_text(encoding="utf-8"))["writes_open_unlocked"])
        self.assertUpdated(world, world.update(), before, 4)



    def test_dl90_installed_server_is_unreachable_until_the_update_ends(self):
        """Each crash leaves the bundled PostgreSQL off the network. The next command still reaches it."""
        world = EngineWorld(self, "builtin")
        before = world.state()

        def published():
            with socket.socket() as sock:
                sock.settimeout(2)
                return sock.connect_ex(("127.0.0.1", world.port)) == 0

        def networks():
            return json.loads(world.docker("inspect", world.pg_name))[0]["NetworkSettings"]["Networks"]

        aliases = networks()[world.project]["Aliases"]
        self.assertTrue(published())
        world.crash("after(updater, 'phase_fencing')")
        self.assertFalse(published())
        self.assertEqual(networks(), {})
        # The next run recovers, starts over, and is lost inside the commit.
        recovered = world.crash("after(updater._CliDocker, '_ran', lambda self, message, *argv: argv[0] == 'rename')")
        self.assertIn("UPDATE_RECOVERED phase=fencing_services_and_db", recovered.stderr)
        self.assertEqual(world.fence()["subphase"], "writes-open")
        # Only the renamed container exists now, and it still defines the service.
        kept = [name for name in world.docker("ps", "-a", "--format", "{{.Names}}").splitlines()
                if name.startswith(world.project) and name.endswith("-mega2-replaced")]
        self.assertEqual(len(kept), 1)
        self.assertUpdated(world, world.update(), before, 4)
        self.assertTrue(published())
        self.assertEqual(networks()[world.project]["Aliases"], aliases)


class ReplacingEngine:
    """The part of the Docker CLI that replaces one container. It can stop at any step."""

    def __init__(self):
        self.boxes = {"1" * 64: self.box("1" * 64, "mega2-mega2-1", updater.OLD_IMAGE, ["front", "back"], "running")}
        self.stop_after = None
        self.changes = []

    @staticmethod
    def box(ref, name, image, networks, status):
        return {"Id": ref, "Name": "/" + name, "Image": image,
                "Config": {"Labels": {"com.docker.compose.project": "mega2", "com.docker.compose.service": "mega2"},
                           "Env": ["SECRET=kept"], "Cmd": ["serve"]},
                "State": {"Status": status, "Running": status == "running"},
                "HostConfig": {"NetworkMode": "front", "RestartPolicy": {"Name": "always"}},
                "NetworkSettings": {"Networks": {item: {"Aliases": ["mega2"]} for item in networks}}, "Mounts": []}

    def find(self, ref):
        return next((box for box in self.boxes.values() if ref in (box["Id"], box["Name"][1:])), None)

    def run(self, *args, **_kwargs):
        args = list(args[0]) if len(args) == 1 and isinstance(args[0], list) else [str(arg) for arg in args]
        head = args[0]
        if head == "ps":
            if "label=mega2.stage-b" in args:
                return 0, "", ""
            fmt = args[-1]
            return 0, "".join(fmt.replace("{{.ID}}", box["Id"]).replace("{{.Names}}", box["Name"][1:])
                              .replace('{{.Label "com.docker.compose.service"}}', "mega2") + "\n"
                              for box in self.boxes.values()), ""
        if args[:2] == ["image", "inspect"]:
            return 0, json.dumps({} if "--format" in args else [{"Id": args[-1]}]), ""
        if head == "image":
            return 0, "", ""
        if head == "inspect":
            box = self.find(args[-1])
            return (0, json.dumps([box]), "") if box else (1, "", "no such container")
        if head == "create":
            ref = "%064x" % (len(self.changes) + 100)
            name = args[args.index("--name") + 1]
            if self.find(name):
                return 1, "", "name is in use"
            self.boxes[ref] = self.box(ref, name, args[-2], [args[args.index("--network") + 1]], "created")
        elif args[:2] == ["network", "connect"]:
            self.find(args[-1])["NetworkSettings"]["Networks"][args[-2]] = {"Aliases": ["mega2"]}
        else:
            box = self.find(args[-2] if head == "rename" else args[-1])
            if head == "rename":
                box["Name"] = "/" + args[-1]
            elif head == "rm":
                del self.boxes[box["Id"]]
            elif head in ("stop", "start"):
                box["State"] = {"Status": "running" if head == "start" else "exited", "Running": head == "start"}
            elif head == "update":
                box["HostConfig"]["RestartPolicy"]["Name"] = args[1].split("=", 1)[1]
        self.changes.append(head)
        if self.stop_after == head:
            self.stop_after = None
            raise KeyboardInterrupt("the process is lost")
        return 0, "", ""


class Dl77Tests(unittest.TestCase):
    def test_dl77_replaced_service_keeps_a_complete_definition_at_every_crash(self):
        def ok(argv, _message="", **_kwargs):
            return engine.run(argv)[1]

        for step in (None, "stop", "rename", "create", "network", "rm", "update", "start"):
            engine = ReplacingEngine()
            engine.stop_after = step
            with self.subTest(step=step), mock.patch.object(updater, "_docker", engine.run), \
                    mock.patch.object(updater, "_docker_ok", ok):
                if step:
                    with self.assertRaises(KeyboardInterrupt):
                        updater._CliDocker("mega2", client=engine).recreate_service(
                            "mega2", updater.CANDIDATE_IMAGE, "always", True)
                # A fresh command finds one owner of the service with every network.
                docker = updater._CliDocker("mega2", client=engine)
                self.assertEqual(sorted(docker.containers["mega2"]["NetworkSettings"]["Networks"]), ["back", "front"])
                docker.recreate_service("mega2", updater.CANDIDATE_IMAGE, "always", True)
                self.assertEqual(len(engine.boxes), 1)
                final = engine.find("mega2-mega2-1")
                self.assertEqual(final["Image"], updater.CANDIDATE_IMAGE)
                self.assertEqual(sorted(final["NetworkSettings"]["Networks"]), ["back", "front"])
                self.assertTrue(final["State"]["Running"])
                self.assertEqual(final["HostConfig"]["RestartPolicy"]["Name"], "always")

    def test_dl77_a_started_container_is_not_removed_as_unfinished(self):
        engine = ReplacingEngine()
        engine.find("mega2-mega2-1")["Name"] = "/mega2-mega2-1-mega2-replaced"
        engine.boxes["2" * 64] = engine.box("2" * 64, "mega2-mega2-1", updater.CANDIDATE_IMAGE, ["front"], "running")
        with mock.patch.object(updater, "_docker", engine.run), self.assertRaises(updater.UpdateError) as caught:
            updater._CliDocker("mega2", client=engine).recreate_service("mega2", updater.CANDIDATE_IMAGE, "always", True)
        self.assertIn("not an unfinished replacement", caught.exception.message)
        self.assertEqual(len(engine.boxes), 2)

    def test_dl77_unlock_refuses_a_locked_outbox_that_changed(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            for db in spec["managed_dbs"]:
                pg.execute('REVOKE CONNECT ON DATABASE "%s" FROM PUBLIC, "mega_app"' % db)
            pg.outbox.append(("written behind the lock",))
            with self.assertRaises(updater.UpdateError) as caught:
                updater.unlock_after_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.message, "outbox changed during the update")
            self.assertEqual(pg.grants, [])
            pg.outbox.pop()
            self.assertTrue(updater.unlock_after_writes_open(spec, root, docker, pg)["unlocked"])

    def test_dl77_unlock_requires_every_committed_service(self):
        spec, docker, pg = updater.open_world(
            services=[updater.make_container("mega2"), updater.make_container("megaui-next")])
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            document = (Path(root) / "deployment-manifest.json").read_bytes()
            lost = dict(spec, services=spec["services"][:1])
            with self.assertRaises(updater.UpdateError) as caught:
                updater.unlock_after_writes_open(lost, root, docker, pg)
            self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
            self.assertIn("megaui-next", caught.exception.message)
            self.assertEqual(pg.grants, [])
            self.assertEqual((Path(root) / "deployment-manifest.json").read_bytes(), document)
            self.assertEqual(updater.load_fence(root)["subphase"], "writes-open")

    def test_dl77_current_and_pinned_images_follow_candidate(self):
        website = "sha256:" + ("f" * 64)
        spec, docker, pg = updater.open_world(
            services=[
                updater.make_container("mega2"),
                updater.make_container("megaui-next", image_id=updater.OLD_IMAGE),
                updater.make_container("website-db-init", image_id=updater.OLD_IMAGE),
            ]
        )
        spec["services"][1]["candidate_image_id"] = spec["candidate_image_id"]
        spec["services"][2]["candidate_image_id"] = website
        docker.seed(spec)
        docker.images.add(website)
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            result = updater.commit_writes_open(spec, root, docker, pg)
            listed = updater._image_ls_map(docker)
            self.assertEqual(listed["mega2-active/mega2/mega2:current"], spec["candidate_image_id"])
            self.assertEqual(listed["mega2-active/mega2/website-db-init:current"], website)
            self.assertEqual(listed["other/project:latest"], preserved)
            document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
            pin = document["pinned_images"]["mega2"]
            self.assertIsInstance(pin, dict)
            self.assertEqual(pin["image_id"], spec["candidate_image_id"])
            self.assertTrue(pin.get("image_ref"))
            self.assertIsInstance(pin.get("repo_digests"), list)
            self.assertEqual(document["pinned_images"]["website-db-init"]["image_id"], website)
            self.assertEqual(document["generation"], 4)
            self.assertEqual(result["pinned"]["mega2"]["image_id"], spec["candidate_image_id"])
            self.assertTrue(download_pull.should_downgrade(document["pinned_images"], {
                "mega2": pin["image_ref"],
                "megaui-next": document["pinned_images"]["megaui-next"]["image_ref"],
                "website-db-init": document["pinned_images"]["website-db-init"]["image_ref"],
            }))
            self.assertFalse(any(str(tag).endswith(":latest") and tag.startswith("mega2-active/") for tag in listed))

    def test_dl77_website_override_clears_env_and_pins_pull(self):
        website = "sha256:" + ("f" * 64)
        spec = updater.base_spec(
            services=[
                updater.make_container("mega2"),
                updater.make_container("megaui-next"),
                updater.make_container("website-db-init"),
            ]
        )
        spec["services"][2]["candidate_image_id"] = website
        text = updater.render_steady_pin(spec)
        self.assertEqual(text.count("  website-db-init:"), 1)
        self.assertIn("pull_policy: never", text)
        self.assertIn("env_file: !override []", text)
        self.assertIn("environment: !override {}", text)
        self.assertIn('command: ["/bin/sh", "-c", "exit 0"]', text)
        self.assertIn("image: %s" % website, text)
        self.assertIn("image: %s" % spec["candidate_image_id"], text)
        self.assertNotIn('command: ["exit", "0"]', text)
        self.assertNotIn(":latest", text)
        block = text.split("  website-db-init:", 1)[1]
        self.assertIn("image: %s" % website, block)
        self.assertIn("pull_policy: never", block)

    def test_dl77_pinned_start_uses_pull_never(self):
        with tempfile.TemporaryDirectory() as deploy:
            os.chmod(deploy, 0o700)
            root = authority_fixture(
                deploy,
                pinned_images={
                    "mega2": {
                        "image_id": updater.CANDIDATE_IMAGE,
                        "image_ref": "genedna/mega2:1.4.0",
                        "repo_digests": [],
                    }
                },
            )
            (root / "pinned-images-override.yml").write_text("services: {}\n", encoding="utf-8")
            env = os.environ.copy()
            env["MEGA2_DEPLOY_DIR"] = deploy
            env["MEGA2_PROJECT"] = "mega2"
            script = r'''
source "$1"
COMPOSE_UP_PULL=1
_dl_compose_pull_flags() {
  printf '%s\n%s\n' "--pull" "$2"
}
pinned_pull=$(dl_pinned_pull_flag mega2 always)
pinned_override=$(dl_pinned_override_for_up mega2)
if [[ -n "$pinned_override" ]]; then
  pinned_pull=never
fi
printf 'pull=%s\n' "$pinned_pull"
printf 'override=%s\n' "$pinned_override"
_dl_compose_pull_flags up "$pinned_pull"
'''
            proc = subprocess.run(
                ["bash", "-c", script, "_", str(OPS)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("pull=never", proc.stdout)
            self.assertIn(str(root / "pinned-images-override.yml"), proc.stdout)
            self.assertIn("--pull\nnever", proc.stdout)
            bare = subprocess.run(
                ["bash", "-c", 'source "$1"; dl_pinned_pull_flag mega2 always', "_", str(OPS)],
                capture_output=True,
                text=True,
                env={**env, "MEGA2_DEPLOY_DIR": str(Path(deploy) / "missing")},
            )
            self.assertEqual(bare.returncode, 0, bare.stderr)
            self.assertEqual(bare.stdout, "always\n")
        wizard = WIZARD.read_text(encoding="utf-8")
        ops = OPS.read_text(encoding="utf-8")
        self.assertIn("dl_pinned_pull_flag", ops)
        self.assertIn("dl_pinned_override_for_up", ops)
        self.assertIn('DL59_PULL_NEVER_FILE="$override"', ops)
        self.assertIn("dl15_run_guarded", ops)
        self.assertIn("_dl15_compose_files", wizard)
        self.assertIn("DL59_PULL_NEVER_FILE", wizard)
        self.assertIn('for file in "${files[@]}"; do', wizard)
        self.assertIn('cmd+=(-f "$file")', wizard)
        self.assertIn('if [[ -n "${DL59_PULL_NEVER_FILE:-}" ]]; then cmd+=(-f "$DL59_PULL_NEVER_FILE"); fi', wizard)
        self.assertIn("_dl_compose_pull_flags", wizard)
        self.assertIn("dl15_run_guarded", wizard)
        with tempfile.TemporaryDirectory() as deploy:
            os.chmod(deploy, 0o700)
            root = authority_fixture(
                deploy,
                pinned_images={
                    "mega2": {
                        "image_id": updater.CANDIDATE_IMAGE,
                        "image_ref": "genedna/mega2:1.4.0",
                        "repo_digests": [],
                    }
                },
            )
            (root / "pinned-images-override.yml").write_text("services: {}\n", encoding="utf-8")
            env = os.environ.copy()
            env["MEGA2_DEPLOY_DIR"] = deploy
            env["MEGA2_PROJECT"] = "mega2"
            script = r'''
source "$1"
eval "$(sed -n '/^_dl_compose_pull_flags()/,/^}/p' "$2")"
COMPOSE_UP_PULL=1
PROJECT=mega2
DEPLOY_PULL_POLICY=always
up_args=(up -d --wait)
pinned_pull="${DEPLOY_PULL_POLICY:-always}"
pinned_override=""
if declare -F dl_pinned_pull_flag >/dev/null 2>&1; then
  pinned_pull=$(dl_pinned_pull_flag "${PROJECT:-mega2}" "${DEPLOY_PULL_POLICY:-always}") || pinned_pull="${DEPLOY_PULL_POLICY:-always}"
  pinned_override=$(dl_pinned_override_for_up "${PROJECT:-mega2}" || true)
fi
if [[ -n "$pinned_override" ]]; then
  pinned_pull=never
  DL59_PULL_NEVER_FILE="$pinned_override"
fi
while IFS= read -r _pull_flag; do
  [[ -n "$_pull_flag" ]] && up_args+=("$_pull_flag")
done < <(_dl_compose_pull_flags up "$pinned_pull")
printf 'argv=%s\n' "${up_args[*]}"
printf 'override=%s\n' "$DL59_PULL_NEVER_FILE"
'''
            started = subprocess.run(
                ["bash", "-c", script, "_", str(OPS), str(WIZARD)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(started.returncode, 0, started.stderr)
            self.assertIn("argv=up -d --wait --pull never", started.stdout)
            self.assertIn(str(root / "pinned-images-override.yml"), started.stdout)

    def test_dl77_unlock_waits_for_durable_sync(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            pending_sync_path(manifest_path(root)).write_text("pending\n", encoding="utf-8")
            result = updater.unlock_after_writes_open(spec, root, docker, pg)
            self.assertTrue(result["pending"])
            self.assertFalse(result["unlocked"])
            self.assertEqual(pg.grants, [])
            self.assertEqual(updater._read_datacl(pg, "mega"), pg.saved_acl["mega"])

    def test_dl77_pre_replace_crash_does_not_unlock(self):
        spec, docker, pg = updater.open_world()
        original = {db: pg.datacl[db] for db in spec["managed_dbs"]}
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = dict(original)
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC, mega_app" % db, [db])
            real_replace = manifest.os.replace

            def boom(src, dst):
                if str(dst).endswith("deployment-manifest.json"):
                    raise OSError("replace failed")
                return real_replace(src, dst)

            manifest.os.replace = boom
            try:
                with self.assertRaises(ManifestSyncError):
                    updater.commit_writes_open(spec, root, docker, pg)
            finally:
                manifest.os.replace = real_replace
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)
            self.assertEqual(updater._read_datacl(pg, "mega"), "{}")
            document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(document["generation"], 3)
            self.assertEqual(document.get("pinned_images"), {})
            with self.assertRaises(updater.UpdateError) as caught:
                updater.resume_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)
            self.assertEqual(pg.production_opens, 0)

    def test_dl77_commit_marker_without_manifest_does_not_unlock(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            fence["writes_open_commit"] = {
                "tx_id": spec["tx_id"],
                "project": spec["project"],
                "generation": 4,
                "pinned_ids": {"mega2": spec["candidate_image_id"]},
            }
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC, mega_app" % db, [db])
            with self.assertRaises(updater.UpdateError) as caught:
                updater.resume_writes_open(spec, root, docker, pg)
            self.assertIn(caught.exception.code, {"UPDATE_PRECHECK_FAILED", "PHASE_REGRESSION"})
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)
            self.assertEqual(pg.outbox, [("outbox-row",)])

    def test_dl77_resume_restores_acl_preimage_once(self):
        spec, docker, pg = updater.open_world()
        original = {db: pg.datacl[db] for db in spec["managed_dbs"]}
        pg.outbox = [("kept",)]
        boom = Boom()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = dict(original)
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC, mega_app" % db, [db])
            with self.assertRaises(ManifestSyncError):
                updater.commit_writes_open(spec, root, docker, pg, dir_sync=boom)
            self.assertEqual(pg.grants, [])
            self.assertEqual(json.loads(manifest_path(root).read_text(encoding="utf-8"))["pg_identity_recorded"], "1")
            self.assertEqual(updater._read_datacl(pg, "mega"), "{}")
            first = updater.resume_writes_open(spec, root, docker, pg, dir_sync=boom)
            grant_sql = [sql for sql, _params in pg.queries if sql.startswith("GRANT CONNECT")]
            self.assertTrue(grant_sql)
            self.assertFalse(any(" TO PUBLIC" in sql for sql in grant_sql))
            self.assertEqual(set(first["grants"]), set(spec["apply_order"]))
            self.assertEqual(first["grants"][0], "megaui")
            self.assertEqual(first["grants"][-1], "mega")
            self.assertEqual(first["restored"]["mega"], original["mega"])
            self.assertEqual(updater._read_datacl(pg, "mega"), original["mega"])
            self.assertEqual(updater._read_datacl(pg, "megaui"), original["megaui"])
            self.assertEqual(updater._read_datacl(pg, "B"), "{public=c/postgres}")
            self.assertTrue(any("pg_catalog.pg_database" in sql for sql, _params in pg.queries))
            self.assertEqual(pg.outbox, [("kept",)])
            self.assertEqual(pg.production_opens, 1)
            self.assertTrue(pg.production_open)
            second = updater.resume_writes_open(spec, root, docker, pg, dir_sync=boom)
            self.assertEqual(pg.grants, first["grants"])
            self.assertTrue(second["duplicate"])
            self.assertEqual(pg.production_opens, 1)
            self.assertEqual(pg.outbox, [("kept",)])
            self.assertEqual(updater._read_datacl(pg, "mega"), original["mega"])

    def test_dl77_second_update_unlocks_again(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            first = updater.commit_writes_open(spec, root, docker, pg)
            self.assertTrue(first["unlocked"])
            self.assertEqual(pg.production_opens, 1)
            spec["tx_id"] = "tx002"
            spec["generation"] = 4
            fence = updater.new_fence(spec)
            fence["subphase"] = "stage_b_mutating"
            fence["orig_managed_db_acl"] = {db: pg.saved_acl[db] for db in spec["managed_dbs"]}
            updater.write_fence(root, fence)
            pg.production_open = False
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC, mega_app" % db, [db])
            grants_before = list(pg.grants)
            second = updater.commit_writes_open(spec, root, docker, pg)
            self.assertTrue(second["unlocked"])
            self.assertFalse(second.get("duplicate"))
            self.assertGreater(len(pg.grants), len(grants_before))
            self.assertEqual(pg.production_opens, 2)
            document = json.loads((Path(root) / "deployment-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(document["writes_open_tx"], "tx002")
            self.assertEqual(document["generation"], 5)
            self.assertIsInstance(document["pinned_images"]["mega2"], dict)

    def test_dl77_failed_tag_removal_is_not_recorded_as_unlocked(self):
        for fault in ("error", "ignored"):
            spec, docker, pg = updater.open_world()
            tag = "mega2-rollback/mega2/mega2:tx001"
            docker.tags[tag] = spec["old_image_id"]
            original = docker.run

            def failing(argv=None, *extra):
                parts = [*argv, *extra] if isinstance(argv, (list, tuple)) else [argv, *extra]
                if parts[0] == "rmi":
                    return (1, "", "image is in use") if fault == "error" else (0, "", "")
                return original(argv, *extra)

            docker.run = failing
            with tempfile.TemporaryDirectory() as root:
                path = write_manifest(root)
                dump = Path(root) / "stage-b-backup-tx001-0.sql"
                dump.write_text("business data", encoding="utf-8")
                with self.assertRaises(updater.UpdateError):
                    updater.commit_writes_open(spec, root, docker, pg)
                self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["writes_open_unlocked"])
                self.assertEqual(updater.load_fence(root)["subphase"], "writes-open")
                self.assertIn(tag, docker.tags)
                docker.run = original
                result = updater.resume_writes_open(spec, root, docker, pg)
                self.assertTrue(result["unlocked"])
                self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["writes_open_unlocked"])
                self.assertNotIn(tag, docker.tags)
                self.assertFalse(dump.exists())
                self.assertFalse(updater.fence_path(root).exists())

    def test_dl77_missing_preimage_fails_closed(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            fence = updater.load_fence(root)
            fence.pop("orig_managed_db_acl", None)
            updater.write_fence(root, fence)
            for db in spec["apply_order"]:
                pg.execute("REVOKE CONNECT ON DATABASE %s FROM PUBLIC, mega_app" % db, [db])
            with self.assertRaises(updater.UpdateError) as caught:
                updater.unlock_after_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(pg.grants, [])
            self.assertFalse(pg.production_open)

    def test_dl77_empty_catalog_fails_closed(self):
        spec, docker, pg = updater.open_world()
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            arm_commit_evidence(spec, root, pg, docker)
            pg.catalog_empty = True
            with self.assertRaises(updater.UpdateError) as caught:
                updater.unlock_after_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
            self.assertEqual(pg.grants, [])
            self.assertFalse((Path(root) / "pinned-images-override.yml").exists())
            self.assertFalse(pg.production_open)

    def test_dl77_drift_guidance_names_update_path(self):
        spec, _docker, _pg = updater.open_world()
        observations = {stage: spec["old_image_id"] for stage in ("stage_a", "before_start", "start")}
        with self.assertRaises(updater.UpdateError) as caught:
            updater.assert_digest_locked(spec, observations)
        self.assertEqual(caught.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("deploy-local.sh update", caught.exception.message)
        self.assertIn("--accept-image-drift", manifest.drift_blocked_hint("alpha", "mega2"))
        self.assertIn("deploy-local.sh update", manifest.drift_blocked_hint("alpha", "mega2"))
        self.assertTrue(manifest._update_cli_enabled())
        authority = tempfile.TemporaryDirectory()
        self.addCleanup(authority.cleanup)
        document = {
            "schema_version": 1,
            "deployment_id": "dep-fixture",
            "project": "alpha",
            "authority_root": authority.name,
            "generation": 3,
            "authority_tx_id": 0,
            "challenge_state": "clean",
            "pinned_images": {
                "mega2": {
                    "image_id": spec["candidate_image_id"],
                    "image_ref": "genedna/mega2:1.4.0",
                    "repo_digests": ["genedna/mega2@sha256:" + spec["candidate_digest"]],
                }
            },
        }
        docker = InspectDocker({"mega2-active/alpha/mega2:current": spec["old_image_id"]})
        with self.assertRaises(manifest.AuthorityError) as drifted:
            manifest.check_image_drift(
                document,
                {"mega2": "genedna/mega2:1.4.0"},
                docker,
                project="alpha",
            )
        self.assertEqual(drifted.exception.code, "IMAGE_DRIFT_BLOCKED")
        self.assertIn("deploy-local.sh update", drifted.exception.message)
        self.assertIn("--accept-image-drift", drifted.exception.message)

    def test_dl77_dry_run_prints_preflight_marker(self):
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryDirectory() as tmp_dir:
            os.chmod(empty, 0o700)
            empty_env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": empty,
                "TMPDIR": tmp_dir,
                "MEGA2_DEPLOY_DIR": empty,
                "MEGA2_PROJECT": "mega2",
            }
            empty_run = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=empty_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(empty_run.returncode, 0, empty_run.stderr)
            self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", empty_run.stdout)
            self.assertEqual(list(Path(empty).iterdir()), [])
            contained = subprocess.run(
                empty_run.args,
                cwd=str(ROOT),
                env=dict(empty_env, TMPDIR=empty),
                capture_output=True,
                text=True,
            )
            self.assertEqual(contained.returncode, 2, contained.stderr)
            self.assertIn("INSECURE_PREVIEW", contained.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", contained.stdout)
            self.assertEqual(list(Path(empty).iterdir()), [])
        with tempfile.TemporaryDirectory() as iso, tempfile.TemporaryDirectory() as tmp_dir:
            os.chmod(iso, 0o700)
            authority_fixture(iso)
            env_keys = {
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
                "HOME": iso,
                "TMPDIR": tmp_dir,
            }
            previous = {key: os.environ.get(key) for key in env_keys}
            os.environ.update(env_keys)
            try:
                out = io.StringIO()
                err = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = updater.cli(["--non-interactive", "update", "--dry-run"])
                self.assertEqual(rc, 0, err.getvalue())
                self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", out.getvalue())
                self.assertNotIn("UPDATE_NOT_YET_ENABLED", out.getvalue() + err.getvalue())
                (Path(iso) / "secrets" / "mega2" / "deployment-manifest.json").write_text("{", encoding="utf-8")
                bad = io.StringIO()
                bad_err = io.StringIO()
                with contextlib.redirect_stdout(bad), contextlib.redirect_stderr(bad_err):
                    bad_rc = updater.cli(["update", "--dry-run"])
                self.assertNotEqual(bad_rc, 0)
                self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", bad.getvalue())
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            authority_fixture(iso)
            (Path(iso) / "secrets" / "mega2" / "restore-fence-state.json").write_text("{}\n", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": iso,
                "TMPDIR": tmp_dir,
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
            }
            residual = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(residual.returncode, 0, residual.stdout + residual.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", residual.stdout)
            (Path(iso) / "secrets" / "mega2" / "restore-fence-state.json").unlink()
            (Path(iso) / "secrets" / "mega2" / "update-fence-state.json").write_text(
                json.dumps({
                    "schema": "mega2.update-fence-state.v1",
                    "op": "update",
                    "tx_id": "tx-residual",
                    "project": "mega2",
                    "subphase": "fencing_services_and_db",
                }) + "\n",
                encoding="utf-8",
            )
            residual_update = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(residual_update.returncode, 0, residual_update.stdout + residual_update.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", residual_update.stdout)
            (Path(iso) / "secrets" / "mega2" / "update-fence-state.json").unlink()
            proc = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", proc.stdout)
            self.assertNotIn("UPDATE_NOT_YET_ENABLED", proc.stdout + proc.stderr)
            self.assertFalse((Path(iso) / "secrets" / "mega2" / "update-fence-state.json").exists())

    def test_dl77_public_update_is_wired(self):
        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            authority_fixture(iso)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": iso,
                "TMPDIR": iso,
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
            }
            proc = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            blob = proc.stdout + proc.stderr
            self.assertNotIn("UPDATE_NOT_YET_ENABLED", blob)
            self.assertNotIn("UPDATE_PLAN_REQUIRED", blob)
            self.assertNotIn("UNKNOWN_ARGUMENT", blob)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("UPDATE_PRECHECK_FAILED", blob)


    def test_dl77_dry_run_refuses_a_pending_sync_and_keeps_it(self):
        with tempfile.TemporaryDirectory() as iso, tempfile.TemporaryDirectory() as preview:
            os.chmod(iso, 0o700)
            root = authority_fixture(iso)
            spec, docker, pg = updater.open_world()
            arm_commit_evidence(spec, root, pg, docker)
            fence = updater.load_fence(root)
            pending_sync_path(manifest_path(root)).write_text("pending\n", encoding="utf-8")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": iso,
                "TMPDIR": preview,
                "MEGA2_DEPLOY_DIR": iso,
                "MEGA2_PROJECT": "mega2",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            blocked = subprocess.run(
                [str(BUNDLE), "--non-interactive", "update", "--dry-run"],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
            self.assertNotIn("UPDATE_DRY_RUN_PREFLIGHT", blocked.stdout)
            self.assertIn("RESIDUAL_FENCE_STATE", blocked.stderr)
            self.assertTrue(pending_sync_path(manifest_path(root)).exists())
            self.assertEqual(updater.load_fence(root), fence)

    def test_dl77_success_clears_transition_and_keeps_pin(self):
        spec, docker, pg = updater.open_world()
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        docker.tags["mega2-rollback/other/api:tx999"] = spec["old_image_id"]
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            (Path(root) / "rollback-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            (Path(root) / "candidate-compose-tx001.yml").write_text("services: {}\n", encoding="utf-8")
            (Path(root) / "rollback-compose-tx999.yml").write_text("services: {}\n", encoding="utf-8")
            docker.tags["mega2-rollback/mega2/mega2:tx001"] = spec["old_image_id"]
            docker.tags["mega2-candidate/mega2/mega2:tx001"] = spec["candidate_image_id"]
            result = updater.commit_writes_open(spec, root, docker, pg)
            self.assertEqual(result["residue"], [])
            self.assertTrue(result["pin"])
            self.assertFalse(updater.fence_path(root).exists())
            self.assertFalse((Path(root) / "rollback-compose-tx001.yml").exists())
            self.assertFalse((Path(root) / "candidate-compose-tx001.yml").exists())
            self.assertTrue((Path(root) / "rollback-compose-tx999.yml").exists())
            listed = updater._image_ls_map(docker)
            self.assertNotIn("mega2-rollback/mega2/mega2:tx001", listed)
            self.assertNotIn("mega2-candidate/mega2/mega2:tx001", listed)
            self.assertEqual(listed["mega2-rollback/other/api:tx999"], spec["old_image_id"])
            self.assertEqual(listed["other/project:latest"], preserved)
            self.assertTrue((Path(root) / "pinned-images-override.yml").is_file())
            self.assertEqual(listed["mega2-active/mega2/mega2:current"], spec["candidate_image_id"])
            pin = (Path(root) / "pinned-images-override.yml").read_text(encoding="utf-8")
            self.assertIn('command: ["/bin/sh", "-c", "exit 0"]', pin)

    def test_dl77_foreign_latest_change_is_not_attributed(self):
        spec, docker, pg = updater.open_world()
        preserved = "sha256:" + ("d" * 64)
        docker.tags["other/project:latest"] = preserved
        original = docker.run

        def mutating(argv=None, *extra):
            result = original(argv, *extra)
            parts = list(argv or []) + list(extra)
            if parts and parts[0] == "tag" and str(parts[-1]).endswith(":current"):
                docker.tags["other/project:latest"] = "sha256:" + ("e" * 64)
            return result

        docker.run = mutating
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            result = updater.commit_writes_open(spec, root, docker, pg)
            self.assertTrue(result["unlocked"])
            self.assertEqual(docker.tags.get("other/project:latest"), "sha256:" + ("e" * 64))

    def test_dl77_own_latest_argv_is_rejected(self):
        spec, docker, pg = updater.open_world()
        original = docker.run

        def mutating(argv=None, *extra):
            result = original(argv, *extra)
            parts = list(argv or []) + list(extra)
            if parts and parts[0] == "tag" and str(parts[-1]).endswith(":current"):
                original(["tag", spec["candidate_image_id"], "mega2-active/mega2/mega2:latest"])
            return result

        docker.run = mutating
        with tempfile.TemporaryDirectory() as root:
            write_manifest(root)
            with self.assertRaises(updater.UpdateError) as caught:
                updater.commit_writes_open(spec, root, docker, pg)
            self.assertEqual(caught.exception.code, "LATEST_TAG_MUTATED")
            self.assertEqual(pg.grants, [])

    def test_dl77_cli_docker_keeps_helpers_and_refuses_foreign_names(self):
        project = "mega2"
        service_id = "a" * 64
        helper_id = "b" * 64
        foreign_id = "c" * 64
        helper_name = "mega2-stage-b-pg-tx001"

        class FakeClient:
            def __init__(self):
                self.calls = []

            def run(self, *args):
                self.calls.append(list(args))
                if args[:2] == ("image", "ls"):
                    return 0, "", ""
                if args[:2] == ("ps", "-aq"):
                    if "label=com.docker.compose.service=mega2" in args:
                        return 0, service_id + "\n", ""
                    return 0, "", ""
                if args[:2] == ("ps", "-a"):
                    if "label=mega2.stage-b" in args:
                        return 0, "%s\t%s\ttx001\n" % (helper_id, helper_name), ""
                    if any(str(arg).startswith("label=com.docker.compose.service=") for arg in args):
                        if "label=com.docker.compose.service=mega2" in args:
                            return 0, "%s %s-mega2\n" % (service_id, project), ""
                        return 0, "", ""
                    if "label=com.docker.compose.project=" + project in args:
                        return 0, "%s mega2 %s-mega2\n" % (service_id, project), ""
                    return 0, "", ""
                if args and args[0] == "inspect":
                    ref = args[-1]
                    if ref in (service_id, "mega2", project + "-mega2"):
                        payload = {
                            "Id": service_id,
                            "Name": "/" + project + "-mega2",
                            "Image": "sha256:" + ("d" * 64),
                            "State": {"Running": False, "Status": "exited"},
                            "HostConfig": {"RestartPolicy": {"Name": "no"}},
                            "Config": {"Labels": {
                                "com.docker.compose.project": project,
                                "com.docker.compose.service": "mega2",
                            }, "Image": "postgres:16"},
                        }
                        return 0, json.dumps([payload]), ""
                    if ref in (helper_id, helper_name):
                        payload = {
                            "Id": helper_id,
                            "Name": "/" + helper_name,
                            "Image": "sha256:" + ("e" * 64),
                            "State": {"Running": True, "Status": "running"},
                            "HostConfig": {"RestartPolicy": {"Name": "no"}},
                            "Config": {"Labels": {
                                "mega2.project": project,
                                "mega2.stage-b": "tx001",
                            }, "Image": "postgres:16"},
                        }
                        return 0, json.dumps([payload]), ""
                    if ref in (foreign_id, "foreign-mega2"):
                        payload = {
                            "Id": foreign_id,
                            "Name": "/foreign-mega2",
                            "Image": "sha256:" + ("f" * 64),
                            "State": {"Running": True, "Status": "running"},
                            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
                            "Config": {"Labels": {
                                "com.docker.compose.project": "other",
                                "com.docker.compose.service": "mega2",
                            }, "Image": "postgres:16"},
                        }
                        return 0, json.dumps([payload]), ""
                    return 1, "", "no such container"
                if args and args[0] in {"stop", "rm", "start", "update"}:
                    return 0, "", ""
                return 1, "", "unexpected docker call"

        client = FakeClient()
        docker = updater._CliDocker(project, client=client)
        self.assertIn("mega2", docker.containers)
        self.assertIn(helper_name, docker.containers)
        self.assertTrue(docker.containers[helper_name]["running"])
        rc, out, err = docker.run(["inspect", helper_name])
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["running"])
        self.assertEqual(payload["restart_policy"], "no")
        stopped = docker.run(["stop", "mega2"])
        self.assertEqual(stopped[0], 0, stopped[2])
        self.assertIn(["stop", service_id], client.calls)
        self.assertNotIn(["stop", "mega2"], client.calls)
        with self.assertRaises(updater.UpdateError) as caught:
            docker.run(["stop", "foreign-mega2"])
        self.assertEqual(caught.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertIn("another project", caught.exception.message)
        self.assertNotIn(["stop", foreign_id], client.calls)
        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            root = authority_fixture(iso)
            spec, _document = updater._cli_spec(root, project, docker)
            names = [item["name"] for item in spec["services"]]
            self.assertEqual(names, ["mega2"])
            self.assertNotIn(helper_name, names)
        unlabeled = "loose-mega2"

        class UnlabeledClient(FakeClient):
            def run(self, *args):
                if args and args[0] == "inspect" and args[-1] == unlabeled:
                    payload = {
                        "Id": "d" * 64,
                        "Name": "/" + unlabeled,
                        "Image": "sha256:" + ("f" * 64),
                        "State": {"Running": True, "Status": "running"},
                        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
                        "Config": {"Labels": {}, "Image": "postgres:16"},
                    }
                    return 0, json.dumps([payload]), ""
                return super().run(*args)

        loose = updater._CliDocker(project, client=UnlabeledClient())
        with self.assertRaises(updater.UpdateError) as missing:
            loose.run(["stop", unlabeled])
        self.assertEqual(missing.exception.code, "UPDATE_PRECHECK_FAILED")
        self.assertIn("not owned", missing.exception.message)
        self.assertNotIn(["stop", "d" * 64], loose._client.calls)

    def test_dl77_adoption_guards_remain(self):
        with tempfile.TemporaryDirectory() as root:
            path = write_manifest(root)
            document = json.loads(path.read_text(encoding="utf-8"))
            info = {
                "allowed": True,
                "authority_root": root,
                "op": "update",
                "state": "v1_ready",
                "manifest": dict(document),
            }
            document["challenge_state"] = "fenced"
            path.write_text(json.dumps(document), encoding="utf-8")
            with self.assertRaises(manifest.AuthorityError) as caught:
                manifest.record_update_adoption(info, docker=None)
            self.assertEqual(caught.exception.code, "WRITE_AUTHORITY_FENCED")
            document["challenge_state"] = "clean"
            path.write_text(json.dumps(document), encoding="utf-8")
            (Path(root) / "backup-fence-state.json").write_text("{}\n", encoding="utf-8")
            with self.assertRaises(manifest.AuthorityError) as residual:
                manifest.record_update_adoption(info, docker=None)
            self.assertEqual(residual.exception.code, "RESIDUAL_FENCE_STATE")


class ShellEntryPointTests(unittest.TestCase):
    """`sh_40_ops.sh` keeps `update` wired into the updater module."""

    def test_dl77_update_entry_point_dispatches(self):
        checked = subprocess.run(["bash", str(OPS), "update", "--check"], capture_output=True, text=True)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("UPDATE_CHECK_READONLY", checked.stdout)
        self.assertNotIn("UPDATE_CHECK_NOT_YET_ENABLED", checked.stdout + checked.stderr)
        self.assertTrue(updater.UPDATE_CLI_OPEN)
        with tempfile.TemporaryDirectory() as iso:
            os.chmod(iso, 0o700)
            authority_fixture(iso)
            env = os.environ.copy()
            env["MEGA2_DEPLOY_DIR"] = iso
            env["MEGA2_PROJECT"] = "mega2"
            env["HOME"] = iso
            env["TMPDIR"] = iso
            plain = subprocess.run(
                ["bash", str(OPS), "update", "--dry-run"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertIn("UPDATE_DRY_RUN_PREFLIGHT", plain.stdout)
            self.assertNotIn("UPDATE_NOT_YET_ENABLED", plain.stdout + plain.stderr)
