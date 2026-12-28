#!/usr/bin/env bash
# Render only. Serve fixtures from an isolated loopback directory.
set -euo pipefail
cd "$(dirname "$0")/.."
unset COMPOSE_PROJECT_NAME
export COMPOSE_PROFILES=upgrade NO_PROXY=127.0.0.1 no_proxy=127.0.0.1
source ./deploy-local.sh
make_tmp
trap cleanup_tmp EXIT
STATE_DIR="$TMP_DIR/state"
mkdir "$TMP_DIR/http" "$STATE_DIR"

required=mega2,postgres,redis,rustfs,rustfs-init
for bad in "" "${required#*,}" "$required,other" "$required,mega2" "$required,megaui-next" \
  "$required,mega2-data-migrate,mega2-data-migrate" "$required,mega2-snowflake-cutover,mega2-snowflake-cutover"; do
  mode_of_csv "$bad"
  assert_eq "$MODE" invalid "reject $bad"
done
SERVICES="$required"
assert_eq "$(printf 'services:\n  mega2-data-migrate:\n    image: old\n' | previous_override -)" \
  'services: {}' "empty saved settings"
for task in mega2-data-migrate mega2-snowflake-cutover; do
  mode_of_csv "$task,$required"
  assert_eq "$MODE" storage "$task alone"
done

python3 - "$TMP_DIR" <<'PY' &
from http.server import HTTPServer, SimpleHTTPRequestHandler
from functools import partial
from pathlib import Path
import sys
root = Path(sys.argv[1])
server = HTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(root / "http")))
(root / "port.tmp").write_text(str(server.server_port))
(root / "port.tmp").rename(root / "port")
server.serve_forever()
PY
TEST_SRV_PID=$!
for ((i=0; i<100; i++)); do
  [[ ! -f "$TMP_DIR/port" ]] || break
  sleep 0.05
done
url="http://127.0.0.1:$(cat "$TMP_DIR/port")"

# Keep old and new shapes independent of when each official file gains the jobs.
fixtures() {
  python3 - "$TMP_DIR" <<'PY'
import json, sys
from pathlib import Path
root = Path(sys.argv[1])
config = json.loads((root / "config.json").read_text())
services = config.pop("services")
app = services["mega2"]
jobs = ("mega2-data-migrate", "mega2-snowflake-cutover")
for job in jobs:
    services.pop(job, None)
    app.get("depends_on", {}).pop(job, None)
env = app["environment"]
env["MEGA_DATABASE__DB_URL"] += "?application_name=127.0.0.1:15433"
env["MEGA_REDIS__URL"] += "/4"
if "megaui-collab" in services:
    services["megaui-collab"]["environment"]["MEGA_COLLAB_AUTHZ_URL"] = (
        env["MEGA_OAUTH__WEBSITE_API_BASE_URL"] + "/api/internal/collab/access?source=localhost:7001")

def save(name):
    # Use block service headers for the installer's text inventory.
    lines = ["name: " + config["name"], "services:"]
    for key, service in services.items():
        lines.append("  " + key + ":")
        for field, value in service.items():
            lines.append("    " + field + ": " + json.dumps(value).replace("$", "$$"))
    for key in ("volumes", "networks"):
        if key in config:
            lines.append(key + ": " + json.dumps(config[key]))
    (root / "http" / name).write_text("\n".join(lines) + "\n")

save("legacy.yml")
services[jobs[0]] = dict(image=app["image"], volumes=app["volumes"])
services[jobs[1]] = dict(image=app["image"], profiles=["upgrade"], environment=env, volumes=app["volumes"],
                        command=["service", "migrate", "--confirm-snowflake-cutover"])
if "network_mode" in app:
    services[jobs[1]]["network_mode"] = app["network_mode"]
save("upgrade.yml")
PY
}

check_template() {
  resolve_compose_file "$1"
  assert_eq "$DOWNLOADED_COMPOSE" "$2" "download $1"
  platform_of_file "$COMPOSE_FILE"
  assert_eq "$PLATFORM" "${platform%%-*}" "platform $1"
  load_rendered_config
  assert_eq "$MODE" "${variant%-only}" "mode $1"
  assert_eq "$SERVICES" "$(service_csv_of_file "$COMPOSE_FILE")" "full inventory"
  assert_eq "$(docker_compose config --services | LC_ALL=C sort | paste -sd, -)" \
    "$(service_csv_of_file "$COMPOSE_FILE" default)" "default inventory"
  reset_test_builder
  DL_PLATFORM=$PLATFORM DL_MODE=$MODE
  DL_IMAGE_MEGA2=example.invalid/mega2:custom
  DL_PORT_POSTGRES=25433 DL_PORT_REDIS=26380 DL_PORT_RUSTFS=39000
  DL_PORT_WEB=7101 DL_PORT_COLLAB=7102 DL_PORT_MEGA2=9100
  DL_VOL_MEGA2="$TMP_DIR/custom data"
  EXTRA_COMPOSE_FILE="$TMP_DIR/override.yml"
  assert_eq "$(run_builder "$TMP_DIR/config.json" "$EXTRA_COMPOSE_FILE")" changed "override"
  docker_compose config --format json >"$TMP_DIR/default.json"
  docker_compose --profile upgrade config --format json >"$TMP_DIR/upgrade.json"
  python3 - "$TMP_DIR" "$PLATFORM" "$DL_VOL_MEGA2" "$DL_IMAGE_MEGA2" "$1" <<'PY'
import json, sys
from pathlib import Path
root, platform, directory, image, source = sys.argv[1:]
def read(name):
    return json.loads((Path(root) / (name + ".json")).read_text())["services"]

original, default, full = map(read, ("config", "default", "upgrade"))
migrate, cut = "mega2-data-migrate", "mega2-snowflake-cutover"
assert set(full) == set(original)
assert set(default) == set(full) - {cut}
if source.endswith("/legacy.yml"):
    assert not {migrate, cut}.intersection(full)
if source.endswith("/upgrade.yml"):
    assert {migrate, cut}.issubset(full)
host = platform == "linux"
for name in {"mega2", migrate, cut}.intersection(full):
    assert full[name]["image"] == image
    if name != cut or any(v["target"] == "/var/lib/mega2" for v in original[cut].get("volumes", [])):
        mounts = [v for v in full[name]["volumes"] if v["target"] == "/var/lib/mega2"]
        assert len(mounts) == 1 and mounts[0]["type"] == "bind" and mounts[0]["source"] == directory
app = full["mega2"]["environment"]
for key, old, new, bridge in [
    ("MEGA_DATABASE__DB_URL", "15433", "25433", "postgres:5432"),
    ("MEGA_REDIS__URL", "16380", "26380", "redis:6379"),
]:
    before = original["mega2"]["environment"][key]
    assert ("127.0.0.1:" + new if host else bridge) in app[key]
    assert app[key] == (before.replace(":" + old, ":" + new, 1) if host else before)
    if cut in full:
        assert full[cut]["environment"][key] == app[key]
if source.endswith("/upgrade.yml"):
    for key in ("MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL", "MEGA_OAUTH__WEBSITE_API_BASE_URL"):
        if key in app:
            assert full[cut]["environment"][key] == app[key]
if "megaui-next" in full:
    for service, key in [("website-db-init", "DATABASE_ADMIN_URL"), ("website-db-init", "DATABASE_URL"),
                         ("megaui-next", "DATABASE_URL")]:
        assert ("127.0.0.1:25433" if host else "postgres:5432") in full[service]["environment"][key]
    assert app["MEGA_OAUTH__ALLOWED_CORS_ORIGINS"] == "http://localhost:7101,http://127.0.0.1:7101"
    endpoint = "http://127.0.0.1:7101" if host else "http://megaui-next:7001"
    assert app["MEGA_OAUTH__WEBSITE_API_BASE_URL"] == endpoint
    authz = full["megaui-collab"]["environment"].get("MEGA_COLLAB_AUTHZ_URL")
    if source.startswith("http:"):
        assert authz == endpoint + "/api/internal/collab/access?source=localhost:7001"
    elif authz:
        assert authz.startswith(endpoint + "/")
PY
  ok "$platform $variant $1"
}

for platform in linux macos-orbstack; do
  for variant in storage-only megaui; do
    check_template "$platform-$variant-compose.yml" 0
    fixtures
    check_template "$url/legacy.yml" 1
    check_template "$url/upgrade.yml" 1
    # A previously saved override must not add jobs to a legacy template.
    resolve_compose_file "$TMP_DIR/http/legacy.yml"
    load_rendered_config
    previous_override "$TMP_DIR/override.yml" >"$TMP_DIR/previous.yml"
    EXTRA_COMPOSE_FILE="$TMP_DIR/previous.yml"
    docker_compose config --format json >"$TMP_DIR/previous.json"
    python3 - "$TMP_DIR/previous.json" "$SERVICES" "$DL_VOL_MEGA2" <<'PY'
import json, sys
with open(sys.argv[1]) as f:
    services = json.load(f)["services"]
assert sorted(services) == sys.argv[2].split(",")
assert [m["source"] for m in services["mega2"]["volumes"] if m["target"] == "/var/lib/mega2"] == [sys.argv[3]]
PY
    for edit in 's/"upgrade"/"other"/' '/^    profiles:/d' 's/"upgrade"/"upgrade", "other"/'; do
      sed "$edit" "$TMP_DIR/http/upgrade.yml" >"$TMP_DIR/invalid.yml"
      resolve_compose_file "$TMP_DIR/invalid.yml"
      if (load_rendered_config) 2>"$TMP_DIR/error"; then
        fail "invalid cutover profile accepted"
      fi
      grep -q upgrade "$TMP_DIR/error" || fail "unexpected profile error"
    done
  done
done
