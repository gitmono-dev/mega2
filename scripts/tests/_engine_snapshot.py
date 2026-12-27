"""Shared engine snapshot for tests that drive apply_stack directly.

apply_stack refuses to touch anything until ENGINE_SNAPSHOT names the daemon it
is about to mutate. Tests that call it without going through check_host have to
supply one; this is the one place that builds it.
"""

import json
import os
import textwrap


def engine_snapshot_exports(endpoint="unix:///var/run/docker.sock", daemon_id="test-daemon"):
    """Shell assignments that satisfy the mandatory snapshot guard.

    Returns a string safe to prepend to a sourced-installer test script. The
    snapshot is the exact JSON shape `dl_engine_check` reads back.
    """
    snapshot = json.dumps(
        {
            "DaemonID": daemon_id,
            "ServerAPIVersion": "1.47",
            "endpoint": endpoint,
            "mode": "rootful",
        },
        sort_keys=True,
    )
    return textwrap.dedent(
        f"""\
        ENGINE_SNAPSHOT={json.dumps(snapshot)}
        ENGINE_ENDPOINT={json.dumps(endpoint)}
        export ENGINE_SNAPSHOT ENGINE_ENDPOINT
        """
    )


def engine_snapshot_env(base, endpoint="unix:///var/run/docker.sock", daemon_id="test-daemon"):
    """Copy of `base` with the snapshot and endpoint exported."""
    env = dict(base)
    env.update(
        {
            "ENGINE_SNAPSHOT": json.dumps(
                {
                    "DaemonID": daemon_id,
                    "ServerAPIVersion": "1.47",
                    "endpoint": endpoint,
                    "mode": "rootful",
                },
                sort_keys=True,
            ),
            "ENGINE_ENDPOINT": endpoint,
        }
    )
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = endpoint
    return env


def stub_engine_check(daemon_id="test-daemon"):
    """Shell function that makes `dl_engine_check` accept the test snapshot.

    Real installs re-read the daemon; tests have no daemon, so the pin is
    stubbed to succeed exactly when the snapshot still names `daemon_id`.
    """
    return textwrap.dedent(
        f"""\
        dl_engine_check() {{
          python3 - "$@" <<'PY'
        import json, sys
        snap = json.load(sys.stdin)
        sys.exit(0 if snap.get("DaemonID") == {json.dumps(daemon_id)} else 1)
        PY
        }}
        """
    )
