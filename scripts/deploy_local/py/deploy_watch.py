"""Live ps --all / inspect matrix, init semantics, triage order, and process reaping."""
import importlib
import json
import math
import os
import select
import signal
import subprocess
import sys
import threading
import time


def load(name):
    if __package__:
        return importlib.import_module("." + name, __package__)
    package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    root = os.path.dirname(package_dir)
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module("deploy_local.py." + name)


events = load("events")
manifest = load("manifest")

PS_ARGV = ["docker", "compose", "ps", "--all", "--format", "json"]
_PENDING = {"created": "Created", "restarting": "Restarting"}
_TAIL_LIMIT = 64 * 1024
_DRAIN_BUDGET = 256 * 1024
_OUTPUT_STREAM_LIMIT = 256 * 1024
_GROUP_WAIT = 1.0
_VALID_CONDITIONS = {
    "service_started",
    "service_healthy",
    "service_completed_successfully",
}


def parse_ps(text):
    body = (text or "").strip()
    if not body:
        return []
    if body.startswith("["):
        parsed = json.loads(body)
        if not isinstance(parsed, list):
            raise ValueError("ps array expected")
        return parsed
    rows = []
    for line in body.splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def container_id(row):
    if not isinstance(row, dict):
        return None
    for key in ("ID", "Id", "id"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def match_container(rows, wanted):
    if not wanted:
        return None
    found = None
    for row in rows:
        if container_id(row) == wanted:
            if found is not None:
                raise ValueError("duplicate container id")
            found = row
    return found


def _state_of(record):
    rec = record if isinstance(record, dict) else {}
    raw_state = rec.get("State")
    if isinstance(raw_state, dict):
        status = str(raw_state.get("Status") or raw_state.get("State") or "").strip().lower()
        exit_code = raw_state.get("ExitCode")
        raw_health = raw_state.get("Health")
    else:
        status = str(raw_state or rec.get("Status") or "").strip().lower()
        exit_code = rec.get("ExitCode")
        raw_health = rec.get("Health")
    if isinstance(raw_health, dict):
        health = str(raw_health.get("Status") or "").strip().lower() or None
    elif isinstance(raw_health, str):
        health = raw_health.strip().lower() or None
    else:
        health = None
    return status, exit_code, health


def _stamp(record, *keys):
    rec = record if isinstance(record, dict) else {}
    for key in keys:
        value = rec.get(key)
        if value not in (None, ""):
            return str(value)
    raw_state = rec.get("State")
    if isinstance(raw_state, dict):
        for key in keys:
            value = raw_state.get(key)
            if value not in (None, ""):
                return str(value)
    return ""


def row_identity(record):
    """Stable observation identity: container ID plus start/finish stamps and exit."""
    status, exit_code, _health = _state_of(record)
    return (
        container_id(record) or "",
        _stamp(record, "StartedAt", "Started"),
        _stamp(record, "FinishedAt", "Finished"),
        status,
        "" if exit_code is None else str(exit_code),
    )


def init_status(name, record, condition=None):
    """Map one ps row to a matrix state. `created`/`restarting` are pending."""
    status, exit_code, health = _state_of(record)
    if not status:
        return "Unknown"
    completion = condition == "service_completed_successfully" or name == "website-db-init"
    if status == "running":
        if health == "healthy":
            return "Running/Healthy"
        if health == "unhealthy":
            return "Unhealthy"
        return "Running"
    if status in _PENDING:
        return _PENDING[status]
    if name == "rustfs-init":
        if status in ("exited", "dead"):
            return "Failed"
        return status
    if completion:
        if status == "exited" and exit_code == 0:
            return "Completed"
        if status in ("exited", "dead"):
            return "Failed"
        return status
    if status in ("exited", "dead"):
        if exit_code not in (None, 0):
            return "Failed"
        if status == "dead":
            return "Failed"
        return "Exited"
    return status


def dependency_ready(status, condition):
    if condition == "service_healthy":
        return status == "Running/Healthy"
    if condition == "service_completed_successfully":
        return status == "Completed"
    if condition == "service_started":
        return status in ("Running", "Running/Healthy", "Completed", "Exited")
    return False


def waiting_for_all(depends_on, statuses):
    unmet = []
    for dep, condition in (depends_on or {}).items():
        if not dependency_ready(statuses.get(dep), condition):
            unmet.append(dep)
    return unmet


def waiting_for(depends_on, statuses):
    unmet = waiting_for_all(depends_on, statuses)
    if unmet:
        return "Waiting for {0}".format(unmet[0])
    return None


def _blocker_name(raw):
    if not isinstance(raw, str):
        return None
    if raw.startswith("Waiting for "):
        return raw[len("Waiting for "):]
    return raw


def _entry_blockers(item):
    blockers = item.get("blockers")
    if isinstance(blockers, (list, tuple)):
        return [name for name in blockers if name]
    one = _blocker_name(item.get("waiting_for"))
    return [one] if one else []


def triage(entries):
    pending = [dict(item) for item in entries]
    ordered = []
    while pending:
        names = {item["name"] for item in pending}
        ready = [
            item for item in pending
            if not any(blocker in names for blocker in _entry_blockers(item))
        ]
        if not ready:
            ready = pending[:1]
        ready.sort(key=lambda item: (0 if item.get("failed") else 1, pending.index(item)))
        pick = ready[0]
        ordered.append(pick["name"])
        pending.remove(pick)
    return ordered


def _terminate_and_wait(target, timeout=5):
    poll = getattr(target, "poll", None)
    if callable(poll) and poll() is None:
        terminate = getattr(target, "terminate", None)
        if callable(terminate):
            terminate()
    try:
        wait = getattr(target, "wait", None)
        if callable(wait):
            wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill = getattr(target, "kill", None)
        if callable(kill):
            kill()
        wait = getattr(target, "wait", None)
        if callable(wait):
            wait(timeout=timeout)


def _group_alive(pid):
    if not pid:
        return False
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _kill_group(pid, sig):
    if not pid:
        return
    try:
        os.killpg(pid, sig)
    except OSError:
        pass


def _close_pipes(target):
    for name in ("stdout", "stderr", "stdin"):
        stream = getattr(target, name, None)
        if stream is None:
            continue
        try:
            stream.close()
        except OSError:
            pass


def _wait_group_gone(pid, timeout=_GROUP_WAIT):
    deadline = time.monotonic() + timeout
    while _group_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not _group_alive(pid)


def _reap_group(pid, leader=None):
    """Terminate one process group, including descendants of an exited leader."""
    if not pid:
        return True
    poll = getattr(leader, "poll", None) if leader is not None else None
    if leader is not None and callable(poll) and poll() is None:
        _kill_group(pid, signal.SIGTERM)
        try:
            leader.wait(timeout=2)
        except Exception:
            pass
    if _group_alive(pid):
        _kill_group(pid, signal.SIGKILL)
        _wait_group_gone(pid)
    if leader is not None:
        try:
            wait = getattr(leader, "wait", None)
            if callable(wait):
                wait(timeout=1)
        except Exception:
            pass
        _close_pipes(leader)
    return not _group_alive(pid)


def reap(proc):
    """Terminate the up session and every tracked child group, then verify."""
    if proc is None:
        return True
    children = list(getattr(proc, "children", []) or [])
    if callable(getattr(proc, "poll", None)):
        try:
            _terminate_and_wait(proc)
        except (OSError, subprocess.TimeoutExpired):
            try:
                kill = getattr(proc, "kill", None)
                if callable(kill):
                    kill()
            except Exception:
                pass
    for child in children:
        pid = getattr(child, "pid", None)
        if pid:
            _reap_group(pid, child)
        else:
            try:
                _terminate_and_wait(child)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    kill = getattr(child, "kill", None)
                    if callable(kill):
                        kill()
                except Exception:
                    pass
    pid = getattr(getattr(proc, "proc", None), "pid", None) or getattr(proc, "pid", None)
    if pid is not None and _group_alive(pid):
        _kill_group(pid, signal.SIGKILL)
        try:
            wait = getattr(proc, "wait", None)
            if callable(wait):
                wait(timeout=2)
        except Exception:
            pass
        _wait_group_gone(pid)
    alive = bool(pid is not None and _group_alive(pid))
    for child in children:
        child_pid = getattr(child, "pid", None)
        if child_pid and _group_alive(child_pid):
            alive = True
    return not alive


def _append_tail_text(buf, text):
    if not text:
        return
    buf.append(text)
    joined = "".join(buf)
    encoded = joined.encode("utf-8")
    if len(encoded) > _TAIL_LIMIT:
        trimmed = encoded[-_TAIL_LIMIT:]
        buf[:] = [trimmed.decode("utf-8", "ignore")]


def _normalize_condition(cond):
    if isinstance(cond, dict):
        cond = cond.get("condition") or "service_started"
    if not isinstance(cond, str) or cond not in _VALID_CONDITIONS:
        raise ValueError("COMPOSE_DEPENDS_INVALID")
    return cond


def validate_depends(depends):
    """Refuse a malformed dependency graph before any `up` starts."""
    if not isinstance(depends, dict) or not depends:
        raise ValueError("COMPOSE_DEPENDS_INVALID")
    normalized = {}
    for name, raw in depends.items():
        if not isinstance(name, str) or not name:
            raise ValueError("COMPOSE_DEPENDS_INVALID")
        if raw in (None, ""):
            normalized[name] = {}
            continue
        if isinstance(raw, list):
            mapped = {}
            for item in raw:
                if not isinstance(item, str) or not item:
                    raise ValueError("COMPOSE_DEPENDS_INVALID")
                mapped[item] = "service_started"
            normalized[name] = mapped
            continue
        if not isinstance(raw, dict):
            raise ValueError("COMPOSE_DEPENDS_INVALID")
        mapped = {}
        for dep, cond in raw.items():
            if not isinstance(dep, str) or not dep:
                raise ValueError("COMPOSE_DEPENDS_INVALID")
            mapped[dep] = _normalize_condition(cond)
        normalized[name] = mapped
    return normalized


def _dep_map(depends, name):
    raw = depends.get(name) if isinstance(depends, dict) else None
    if not isinstance(raw, dict):
        return {}
    mapped = {}
    for dep, cond in raw.items():
        mapped[dep] = _normalize_condition(cond) if not isinstance(cond, str) or cond not in _VALID_CONDITIONS else cond
    return mapped


def _condition_map(depends):
    """Condition under which each service is depended on (its completion rule)."""
    conditions = {}
    for name in depends:
        for dep, cond in _dep_map(depends, name).items():
            if dep not in conditions or cond == "service_completed_successfully":
                conditions[dep] = cond
    return conditions


def _observed_names(depends):
    names = set(depends)
    for raw in depends.values():
        if isinstance(raw, dict):
            names.update(dep for dep in raw if isinstance(dep, str) and dep)
    return names


def _service_settled(name, status, depends, statuses):
    if status in (None, "Unknown", "Created", "Restarting", "Failed", "Unhealthy", "Exited"):
        return False
    if waiting_for(_dep_map(depends, name), statuses):
        return False
    condition = _condition_map(depends).get(name)
    if condition == "service_completed_successfully" or name == "website-db-init":
        return status == "Completed"
    if name == "rustfs-init":
        return status in ("Running", "Running/Healthy")
    return status in ("Running", "Running/Healthy", "Completed")


def _merge_inspect(record, inspect_fn):
    if record is None or inspect_fn is None:
        return record
    cid = container_id(record)
    if not cid:
        return record
    try:
        inspected = inspect_fn(cid)
    except Exception:
        return record
    if not isinstance(inspected, dict):
        return record
    merged = dict(record)
    state = inspected.get("State") if isinstance(inspected.get("State"), dict) else inspected
    if isinstance(state, dict):
        merged["State"] = dict(state)
        for key in ("StartedAt", "FinishedAt", "ExitCode", "Status"):
            if key in state and key not in merged:
                merged[key] = state[key]
    return merged


def watch_deploy(*, proc, ps_fn, timeout, bus, clock, sleep, interval=0.01, depends=None,
                 inspect_fn=None, target_ids=None, baseline_ids=None, baseline_rows=None,
                 deadline=None, pinned_ids=None):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("INVALID_ARGUMENT")
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not math.isfinite(interval) or interval <= 0:
        raise ValueError("INVALID_ARGUMENT")
    started = clock()
    if deadline is None:
        deadline = started + timeout
    polls = 0
    commands = []
    drained = bytearray()
    sanitized = []
    statuses = {}
    waits = {}
    depends = validate_depends(depends) if depends else {}
    conditions = _condition_map(depends)
    observed_names = _observed_names(depends)
    target_ids = dict(target_ids or {})
    pinned = set(pinned_ids or ())
    if target_ids and not pinned_ids:
        pinned = set(target_ids)
    baseline_ids = {name: set(ids) for name, ids in dict(baseline_ids or {}).items()}
    baseline_ident = {}
    for name, rows in dict(baseline_rows or {}).items():
        enriched = [_merge_inspect(row, inspect_fn) for row in rows]
        baseline_ident[name] = {row_identity(row): row for row in enriched}
        for row in enriched:
            status, _code, _health = _state_of(row)
            cid = container_id(row)
            if cid and status in ("exited", "dead"):
                baseline_ids.setdefault(name, set()).add(cid)
    seen_live = {name: set() for name in set(observed_names) | set(baseline_ids)}
    observed = {"statuses": statuses, "tail": ""}
    published = {"done": False}

    def _secret_list():
        redactor = getattr(bus, "redactor", None)
        secrets = list(getattr(redactor, "secrets", None) or [])
        return secrets

    def _publish_output():
        if published["done"]:
            return
        published["done"] = True
        raw = bytes(drained)
        secrets = _secret_list()
        redactor = events.secrets_mgr.StreamingRedactor(secrets)
        if len(raw) <= _OUTPUT_STREAM_LIMIT:
            text = raw.decode("utf-8", "replace")
        else:
            # A multi-megabyte unterminated line cannot be sealed and wrapped
            # inside the watch budget. Keep the diagnostic tail, including the
            # holdback a split secret needs, and drop the discarded prefix.
            hold = redactor._hold()
            start = max(0, len(raw) - _TAIL_LIMIT - hold - 8)
            text = raw[start:].decode("utf-8", "replace")
        flushed = redactor.push(text, final=True) if text else ""
        if not flushed:
            return
        _append_tail_text(sanitized, flushed)
        observed["tail"] = "".join(sanitized)
        bus.emit(phase="deploy", event="deploy.output", status="running", message=flushed,
                 kind="deploy.output", terminal=False)

    def _drain_remaining():
        idle = 0
        while True:
            chunk = proc.drain()
            if chunk:
                drained.extend(chunk)
                idle = 0
                continue
            complete = getattr(proc, "drain_complete", None)
            if not callable(complete) or complete():
                break
            idle += 1
            if idle > 200:
                break
            time.sleep(0.01)

    def _record_for(name, rows):
        wanted = target_ids.get(name)
        found = None
        if wanted:
            found = match_container(rows, wanted)
            if found is None and name in pinned:
                return None
            if found is None:
                matches = [
                    row for row in rows
                    if (row.get("Service") == name or row.get("Name") == name) and container_id(row)
                ]
                if len(matches) == 1:
                    replacement = container_id(matches[0])
                    if replacement and replacement != wanted:
                        target_ids[name] = replacement
                        found = matches[0]
        if found is None:
            matches = [row for row in rows if row.get("Service") == name or row.get("Name") == name]
            if len(matches) == 1:
                cid = container_id(matches[0])
                if not cid:
                    return None
                target_ids[name] = cid
                found = matches[0]
            elif len(matches) > 1:
                live = [
                    row for row in matches
                    if container_id(row) and _state_of(row)[0] not in ("exited", "dead")
                ]
                if len(live) == 1:
                    target_ids[name] = container_id(live[0])
                    found = live[0]
        if found is not None:
            status, _code, _health = _state_of(found)
            if status in ("exited", "dead"):
                replacements = [
                    row for row in rows
                    if (row.get("Service") == name or row.get("Name") == name)
                    and container_id(row)
                    and container_id(row) != container_id(found)
                ]
                if len(replacements) == 1:
                    repl_status, _repl_code, _repl_health = _state_of(replacements[0])
                    if repl_status not in ("exited", "dead"):
                        target_ids[name] = container_id(replacements[0])
                        found = replacements[0]
        return _merge_inspect(found, inspect_fn)

    def _stale(name, record):
        if record is None:
            return False
        status, _code, _health = _state_of(record)
        if status not in ("exited", "dead"):
            return False
        cid = container_id(record)
        if not cid or cid not in (baseline_ids.get(name) or ()):
            return False
        if cid in (seen_live.get(name) or ()):
            return False
        previous = (baseline_ident.get(name) or {})
        if previous:
            ident = row_identity(record)
            if ident not in previous and not any(item[0] == cid for item in previous):
                return False
            for old in previous:
                if old[0] == cid and old != ident:
                    return False
        return True

    def _drain_once():
        chunk = proc.drain()
        if chunk:
            drained.extend(chunk)
        return chunk

    def _drain_available():
        while _drain_once():
            if clock() >= deadline:
                break

    def _pause(seconds):
        wait_drain = getattr(proc, "wait_drain", None)
        if callable(wait_drain):
            wait_drain(seconds)
            _drain_available()
            return
        sleep(seconds)
        _drain_available()

    def _finish(timed_out, ps_error=None, exit_code=None):
        reaped = reap(proc)
        _drain_remaining()
        _publish_output()
        bus.flush_ui()
        failed = any(status in ("Failed", "Unhealthy") for status in statuses.values())
        unsettled = bool(depends) and any(
            not _service_settled(name, statuses.get(name), depends, statuses) for name in depends
        )
        if failed or ps_error:
            code = 1
        elif timed_out:
            code = 1
        elif exit_code not in (None, 0):
            code = exit_code
        elif any(status == "Unknown" for status in statuses.values()) or unsettled:
            code = 1
        else:
            code = 0
        result = {
            "timed_out": bool(timed_out),
            "reaped": reaped,
            "polls": polls,
            "commands": commands,
            "drained": bytes(drained),
            "tail": "".join(sanitized),
            "statuses": dict(statuses),
            "error": ps_error,
            "volumes_deleted": False,
            "exit_code": code,
        }
        observed["statuses"] = dict(statuses)
        observed["tail"] = result["tail"]
        return result

    saw_exit = False
    try:
        while True:
            _drain_available()
            if clock() >= deadline:
                return _finish(True)
            polls += 1
            commands.append(list(PS_ARGV))
            try:
                rows = parse_ps(ps_fn(list(PS_ARGV)))
            except (TimeoutError, subprocess.TimeoutExpired):
                return _finish(True)
            except (RuntimeError, ValueError, json.JSONDecodeError) as exc:
                return _finish(False, ps_error=str(exc) or "PS_FAILED")
            _drain_once()
            try:
                records = {name: _record_for(name, rows) for name in observed_names}
            except ValueError as exc:
                return _finish(False, ps_error=str(exc) or "PS_FAILED")
            for name in observed_names:
                record = records[name]
                status, _code, _health = _state_of(record or {})
                cid = container_id(record) if record is not None else None
                if cid and status not in ("", "exited", "dead"):
                    seen_live.setdefault(name, set()).add(cid)
                    if cid in (baseline_ids.get(name) or ()):
                        baseline_ids[name].discard(cid)
                if _stale(name, record):
                    new_status = "Created"
                elif record is None:
                    new_status = "Unknown"
                else:
                    new_status = init_status(name, record, conditions.get(name))
                if statuses.get(name) != new_status:
                    statuses[name] = new_status
                    bus.emit(
                        phase="deploy",
                        event="deploy.status",
                        status="error" if new_status in ("Failed", "Unhealthy") else "ok",
                        message="{0}: {1}".format(name, new_status),
                        service=name,
                        state=new_status,
                        terminal=True,
                        kind="deploy.status",
                    )
            for name in depends:
                waiting = waiting_for(_dep_map(depends, name), statuses)
                qualified = "{0}: {1}".format(name, waiting) if waiting else None
                if qualified and waits.get(name) != qualified:
                    waits[name] = qualified
                    bus.emit(
                        phase="deploy", event="deploy.status", status="running",
                        message=qualified, service=name, terminal=False, kind="deploy.wait",
                    )
                elif not waiting and waits.get(name):
                    waits.pop(name, None)
                    bus.emit(
                        phase="deploy", event="deploy.status", status="ok",
                        message="{0}: dependencies ready".format(name), service=name,
                        terminal=True, kind="deploy.wait",
                    )
            failed = any(status in ("Failed", "Unhealthy") for status in statuses.values())
            exit_code = proc.poll()
            if failed:
                return _finish(False, exit_code=exit_code)
            if exit_code is not None:
                if not saw_exit:
                    saw_exit = True
                    continue
                if exit_code != 0:
                    return _finish(False, exit_code=exit_code)
                if not depends or all(
                    _service_settled(name, statuses.get(name), depends, statuses) for name in depends
                ):
                    return _finish(False, exit_code=exit_code)
            remaining = deadline - clock()
            if remaining <= 0:
                return _finish(True)
            _pause(min(interval, remaining))
    except BaseException:
        reap(proc)
        raise
    finally:
        proc_owner = getattr(proc, "observed", None)
        if isinstance(proc_owner, dict):
            proc_owner["statuses"] = dict(statuses)
            proc_owner["tail"] = "".join(sanitized)


def diagnostic_lines(entries, tail, bus, presanitized=False):
    order = triage(entries)
    safe_tail = tail or ""
    if not presanitized:
        safe_tail = bus.redact(safe_tail, final=True)
    labeled = []
    by_name = {item.get("name"): item for item in entries}
    for name in order:
        item = by_name.get(name) or {}
        state = item.get("state") or ("Failed" if item.get("failed") else "")
        labeled.append("{0}:{1}".format(name, state) if state else name)
    bus.emit(
        phase="diagnostics",
        event="diagnostics.order",
        status="error",
        message=" ".join(order) + "\n" + " ".join(labeled) + "\n" + safe_tail,
        terminal=True,
        kind="diagnostics",
    )
    return order


class _Owner:
    def __init__(self):
        self.children = []
        self.observed = {"statuses": {}, "tail": ""}


class _UpProcess:
    """Non-blocking, byte-budgeted drain adapter around the `up` child."""

    def __init__(self, argv, owner=None):
        self.argv = list(argv)
        self.proc = subprocess.Popen(
            self.argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self._fd = self.proc.stdout.fileno()
        os.set_blocking(self._fd, False)
        self.owner = owner
        self.children = owner.children if owner is not None else []
        self.observed = owner.observed if owner is not None else {"statuses": {}, "tail": ""}
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._eof = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, name="dl-watch-drain", daemon=True)
        self._reader.start()

    def _read_loop(self):
        try:
            while not self._stop.is_set():
                try:
                    ready, _, _ = select.select([self._fd], [], [], 0.05)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue
                try:
                    data = os.read(self._fd, 65536)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    break
                if not data:
                    break
                with self._lock:
                    self._buf.extend(data)
        finally:
            self._eof.set()

    def drain(self):
        with self._lock:
            if not self._buf:
                return b""
            chunk = bytes(self._buf[:_DRAIN_BUDGET])
            del self._buf[:len(chunk)]
            return chunk

    def drain_complete(self):
        if not self._eof.is_set():
            return False
        with self._lock:
            return not self._buf

    def wait_drain(self, timeout):
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with self._lock:
                pending = bool(self._buf)
            if pending:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                select.select([self._fd], [], [], min(0.05, remaining))
            except (OSError, ValueError):
                time.sleep(min(0.05, remaining))
        return self.drain()

    def poll(self):
        return self.proc.poll()

    def terminate(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                self.proc.terminate()

    def kill(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                self.proc.kill()

    def wait(self, timeout=None):
        return self.proc.wait(timeout=timeout)

    def close(self):
        self._stop.set()
        if self._reader.is_alive():
            self._reader.join(timeout=1)
        if self.proc.stdout is not None:
            self.proc.stdout.close()


def _cli_error(code, message):
    sys.stderr.write(json.dumps({"error": {"code": code, "message": message}}) + "\n")
    sys.stderr.flush()
    return 2


def _parse(argv, value_options, flag_options, multi_options=("--secret-file", "--compose-file")):
    values = {}
    flags = set()
    index = 0
    while index < len(argv):
        arg = argv[index]
        name = None
        value = None
        if arg == "--":
            values["--"] = list(argv[index + 1:])
            break
        if arg in flag_options:
            flags.add(arg)
            index += 1
            continue
        if arg.startswith("--") and "=" in arg:
            name, _, value = arg.partition("=")
            if name not in value_options:
                raise ValueError("UNKNOWN_ARGUMENT:{0}".format(name))
        elif arg in value_options:
            if index + 1 >= len(argv):
                raise ValueError("UNKNOWN_ARGUMENT:{0}".format(arg))
            name = arg
            value = argv[index + 1]
            index += 1
        else:
            raise ValueError("UNKNOWN_ARGUMENT:{0}".format(arg))
        if name in multi_options:
            values.setdefault(name, []).append(value)
        else:
            values[name] = value
        index += 1
    return values, flags


def _compose_prefix(project, compose_files):
    argv = ["docker", "compose"]
    if project:
        argv.extend(["-p", project])
    for compose_file in compose_files or ():
        argv.extend(["-f", compose_file])
    return argv


def _run_owned(argv, deadline, owner, text=True):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("deadline exceeded")
    child = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=text, start_new_session=True,
    )
    owner.children.append(child)
    try:
        try:
            out, err = child.communicate(timeout=remaining)
        except subprocess.TimeoutExpired:
            _reap_group(child.pid, child)
            raise TimeoutError("probe timed out")
        except BaseException:
            _reap_group(child.pid, child)
            raise
        return child.returncode, out or "", err or ""
    finally:
        if child.poll() is not None and not _group_alive(child.pid):
            if child in owner.children:
                owner.children.remove(child)
            _close_pipes(child)


def _ps_runner(prefix, deadline=None, owner=None):
    def run(ps_argv):
        if owner is None:
            raise RuntimeError("PS_OWNER_REQUIRED")
        limit = deadline() if callable(deadline) else deadline
        if limit is None:
            limit = time.monotonic() + 30
        code, out, _err = _run_owned(prefix + list(ps_argv)[2:], limit, owner, text=True)
        if code != 0:
            raise RuntimeError("PS_FAILED")
        return out
    return run


def _inspect_runner(deadline=None, owner=None):
    def inspect_cid(cid):
        if owner is None or not cid:
            return None
        limit = deadline() if callable(deadline) else deadline
        if limit is None:
            limit = time.monotonic() + 30
        try:
            code, out, _err = _run_owned(
                ["docker", "inspect", "--format", "{{json .State}}", cid],
                limit, owner, text=True,
            )
        except (TimeoutError, OSError):
            return None
        if code != 0 or not (out or "").strip():
            return None
        try:
            state = json.loads(out)
        except json.JSONDecodeError:
            return None
        if isinstance(state, dict):
            return {"State": state, "ID": cid}
        return None
    return inspect_cid


def _entries(depends, statuses):
    entries = []
    names = sorted(_observed_names(depends) | set(depends))
    for name in names:
        status = statuses.get(name)
        dep_map = _dep_map(depends, name) if name in depends else {}
        blockers = waiting_for_all(dep_map, statuses)
        blocker = waiting_for(dep_map, statuses)
        entries.append({
            "name": name,
            "waiting_for": _blocker_name(blocker),
            "blockers": blockers,
            "state": status,
            "failed": status in ("Failed", "Unknown", "Unhealthy") or (
                isinstance(status, str) and status.startswith("Waiting")
            ) or status in ("Created", "Restarting"),
        })
    return entries


def _baseline_snapshot(rows):
    baseline_ids = {}
    baseline_rows = {}
    for row in rows:
        name = row.get("Service") or row.get("Name")
        cid = container_id(row)
        if not name or not cid:
            continue
        status, _code, _health = _state_of(row)
        baseline_rows.setdefault(name, []).append(row)
        if status in ("exited", "dead"):
            baseline_ids.setdefault(name, set()).add(cid)
    return baseline_ids, baseline_rows


def _depends_from_config(document):
    services = document.get("services") if isinstance(document, dict) else None
    if not isinstance(services, dict) or not services:
        raise ValueError("COMPOSE_CONFIG_EMPTY")
    depends = {}
    for name, service in services.items():
        raw = (service or {}).get("depends_on") or {}
        depends[name] = raw
    return validate_depends(depends)


def _emit_failure(bus, depends, statuses, tail, message):
    diagnostic_lines(_entries(depends, statuses), tail or "", bus, presanitized=True)
    bus.emit(phase="deploy", event="deploy.failed", status="error",
             message=message, terminal=True)
    bus.flush_ui()


def _watch_config(prefix, deadline, owner):
    code, rendered, _err = _run_owned(prefix + ["config", "--format", "json"], deadline, owner)
    if code or not rendered.strip():
        raise ValueError("COMPOSE_CONFIG_FAILED")
    document = json.loads(rendered)
    return document, _depends_from_config(document)


def _pinned_watch(values, document, deadline, owner):
    """Compare the original rendered refs before adding the last, project-owned override."""
    project = values.get("--project") or document.get("name") or manifest.default_project()
    root = manifest.authority_root_for(project)
    override = manifest.override_path(root)
    if not manifest.manifest_path(root).exists() and not override.exists():
        return None
    files = values.get("--compose-file") or []
    if not files:
        raise manifest.AuthorityError("INVALID_ARGUMENT", "managed watch requires explicit --compose-file")
    refs = {name: service.get("image") for name, service in document["services"].items()}
    if not all(isinstance(ref, str) and ref for ref in refs.values()):
        raise manifest.AuthorityError("IMAGE_DRIFT_BLOCKED", "managed watch requires every service image")

    class WatchDocker:
        def run(self, *args):
            return _run_owned(["docker", *args], deadline, owner)

    docker = WatchDocker()
    doc = manifest.preflight_existing_pin_refs(root, project, refs, docker)
    if not doc or not doc.get("pinned_images"):
        raise manifest.AuthorityError("IMAGE_DRIFT_BLOCKED", "run manifest deploy to establish pins before watch")
    if not manifest._pinned_override_matches(override, project, sorted(refs)):
        raise manifest.AuthorityError("IMAGE_DRIFT_BLOCKED", "missing or inconsistent pinned override")
    entry = manifest.plan_regular_entry(
        "start", project, files, [], refs, pull="never", authority_root=root,
        manifest_doc=doc, docker=docker, recover_tags=False,
    )
    argv = ["docker", *entry["argv"]]
    prefix = argv[:-4]  # start emits up -d --pull never
    effective, graph = _watch_config(prefix, deadline, owner)
    images = {name: service.get("image") for name, service in effective["services"].items()}
    if images != {name: manifest.pinned_tag(project, name) for name in refs}:
        raise manifest.AuthorityError("IMAGE_DRIFT_BLOCKED", "effective watch images differ from project pins")

    def recheck():
        if manifest.load_manifest(manifest.manifest_path(root)) != entry["manifest"] or not (
            manifest._pinned_override_matches(override, project, sorted(refs))
        ):
            raise manifest.AuthorityError("IMAGE_DRIFT_BLOCKED", "watch pins changed before up")
        manifest._revalidate_pinned_apply(entry, project, refs, root, docker)

    return prefix, argv, graph, recheck


def _cli_watch(argv):
    values, flags = _parse(
        argv,
        ("--timeout", "--interval", "--project", "--compose-file", "--depends", "--log-dir", "--secret-file"),
        ("--events",),
    )
    try:
        timeout = float(values.get("--timeout", "600"))
        interval = float(values.get("--interval", "1"))
    except ValueError:
        return _cli_error("INVALID_ARGUMENT", "--timeout and --interval must be numbers")
    if not math.isfinite(timeout) or not math.isfinite(interval) or timeout <= 0 or interval <= 0:
        return _cli_error("INVALID_ARGUMENT", "--timeout and --interval must be finite and positive")
    deadline = time.monotonic() + timeout
    depends = {}
    if values.get("--depends"):
        try:
            with open(values["--depends"], "r", encoding="utf-8") as handle:
                depends = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return _cli_error("INVALID_ARGUMENT", "--depends must be a JSON object")
        try:
            depends = validate_depends(depends)
        except ValueError:
            return _cli_error("INVALID_ARGUMENT", "--depends must hold a usable service graph")
    prefix = _compose_prefix(values.get("--project"), values.get("--compose-file") or [])
    secret_values = []
    for spec in values.get("--secret-file", []):
        try:
            _key, body = events._read_secret_assignment(spec)
        except Exception:
            return _cli_error("SECRET_FILE_FORMAT", "the secret file was refused")
        value = body[:-1] if body.endswith("\n") else body
        if len(value) < 4:
            return _cli_error("SECRET_TOO_SHORT", "the secret file was refused")
        secret_values.append(value)
    bus = events.EventBus(
        events="--events" in flags,
        persist=bool(values.get("--log-dir")),
        log_dir=values.get("--log-dir"),
        tty=sys.stderr.isatty(),
        secrets=secret_values,
    )
    owner = _Owner()
    proc = None
    previous_handlers = {}
    baseline_ids = {}
    baseline_rows = {}
    inspect_fn = _inspect_runner(deadline=lambda: deadline, owner=owner)

    def _cancel(signum, _frame):
        raise KeyboardInterrupt("watch cancelled")

    try:
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous_handlers[signum] = signal.signal(signum, _cancel)
        tail = list(values.get("--", []))
        up_argv = prefix + ["up", "-d"]
        recheck = None
        try:
            document, graph = _watch_config(prefix, deadline, owner)
            pinned = _pinned_watch(values, document, deadline, owner)
            if pinned:
                prefix, up_argv, graph, recheck = pinned
                if any(arg.split("=", 1)[0] in ("--pull", "--build", "--file", "--project-name",
                                                "--project-directory", "--env-file", "--profile")
                       or arg.startswith(("-f", "-p")) for arg in tail):
                    return _cli_error("INVALID_ARGUMENT", "managed watch controls compose files, project and pull")
            depends = depends or graph
        except TimeoutError:
            _emit_failure(bus, depends, {}, "", "watch timed out")
            return 1
        except (OSError, ValueError, AttributeError):
            return _cli_error("COMPOSE_CONFIG_FAILED", "compose config was not a usable service graph")
        try:
            baseline_text = _ps_runner(prefix, deadline=lambda: deadline, owner=owner)(list(PS_ARGV))
            baseline_ids, baseline_rows = _baseline_snapshot(parse_ps(baseline_text))
            for name, rows in list(baseline_rows.items()):
                baseline_rows[name] = [_merge_inspect(row, inspect_fn) for row in rows]
        except TimeoutError:
            _emit_failure(bus, depends, {}, "", "watch timed out")
            return 1
        except (RuntimeError, ValueError, json.JSONDecodeError) as exc:
            _emit_failure(bus, depends, {}, "", "baseline ps failed")
            bus.emit(phase="deploy", event="deploy.failed", status="error",
                     message=str(exc) or "PS_FAILED", terminal=True)
            return 1
        if recheck:
            recheck()
        proc = _UpProcess(up_argv + tail, owner=owner)
        result = watch_deploy(
            proc=proc, ps_fn=_ps_runner(prefix, deadline=lambda: deadline, owner=owner),
            timeout=timeout, bus=bus, clock=time.monotonic, sleep=time.sleep,
            interval=interval, depends=depends, inspect_fn=inspect_fn,
            baseline_ids=baseline_ids, baseline_rows=baseline_rows, deadline=deadline,
        )
        owner.observed["statuses"] = dict(result["statuses"])
        owner.observed["tail"] = result.get("tail") or ""
        failed = (
            result.get("exit_code") not in (None, 0)
            or result["timed_out"]
            or not result["reaped"]
            or any(status in ("Failed", "Unhealthy") for status in result["statuses"].values())
        )
        if failed:
            diagnostic_lines(
                _entries(depends, result["statuses"]),
                result.get("tail") or "",
                bus,
                presanitized=True,
            )
            bus.flush_ui()
            return 1
        bus.emit(phase="deploy", event="deploy.finished", status="final",
                 message="up finished", terminal=True)
        bus.flush_ui()
        return 0
    except manifest.AuthorityError as exc:
        return _cli_error(exc.code, exc.message)
    except KeyboardInterrupt:
        if proc is not None:
            reap(proc)
        else:
            reap(owner)
        statuses = (proc.observed if proc is not None else owner.observed).get("statuses") or {}
        tail = (proc.observed if proc is not None else owner.observed).get("tail") or ""
        _emit_failure(bus, depends, statuses, tail, "watch cancelled")
        return 1
    except Exception as exc:
        if proc is not None:
            reap(proc)
        else:
            reap(owner)
        statuses = (proc.observed if proc is not None else owner.observed).get("statuses") or {}
        tail = (proc.observed if proc is not None else owner.observed).get("tail") or ""
        _emit_failure(bus, depends, statuses, tail, "watch failed")
        bus.emit(phase="deploy", event="deploy.failed", status="error",
                 message=str(exc) or "watch failed", terminal=True)
        return 1
    finally:
        for signum, handler in previous_handlers.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass
        if proc is not None:
            proc.close()
        for child in list(owner.children):
            _reap_group(getattr(child, "pid", None), child)
        bus.close()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        sys.stderr.write("usage: deploy_watch.py watch [options]\n")
        return 2
    command, rest = argv[0], argv[1:]
    try:
        if command == "watch":
            return _cli_watch(rest)
    except ValueError as exc:
        return _cli_error(str(exc).split(":", 1)[0], "unsupported argument")
    except OSError as exc:
        return _cli_error("WATCH_FAILED", str(exc.strerror or "io error"))
    return _cli_error("UNKNOWN_SUBCOMMAND", "unknown subcommand: {0}".format(command))


if __name__ == "__main__":
    sys.exit(main())
