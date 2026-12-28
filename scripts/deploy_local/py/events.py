"""Single-writer NDJSON v1 bus and secret redaction."""
import fcntl
import hashlib
import importlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.dont_write_bytecode = True

REQUIRED_TEXT = ("ts", "run_id", "phase", "event", "status", "message")
PROTOCOL_KEYS = frozenset({
    "schema_version", "seq", "ts", "run_id", "elapsed", "total",
    "phase", "event", "status", "message", "percent",
    "stage", "code", "key", "provenance", "value", "terminal", "kind",
})
PROTOCOL_VALUES = frozenset({
    "DOCKER_UNREACHABLE", "secret-file", "<redacted>", "preflight",
    "secrets", "secret_resolved", "ok", "error", "running", "final",
    "skipped", "run", "docker", "dry_run", "deploy", "note", "start",
    "finish", "storage-only", "megaui",
})


def load(name):
    if __package__:
        return importlib.import_module("." + name, __package__)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module("deploy_local.py." + name)


secrets_mgr = load("secrets_mgr")
schema = load("options_schema")
config_loader = load("config_loader")

# Fixed protocol enumerations, protocol field names and schema-declared option
# keys are emitted verbatim: a secret edge may never rename them. A secret that
# sits inside one of those constants cannot be protected and emitted at the same
# time, so it is refused before any record, log line or stdout byte exists.
CONTROLLED_VALUES = frozenset(PROTOCOL_VALUES)
CONTROLLED_KEYS = frozenset(PROTOCOL_KEYS) | frozenset(schema.OPTIONS) | frozenset(schema.DEPRECATED_KEY_ALIASES)
# Fixed operator-facing sentences this slice emits verbatim. Masking an edge of
# a known constant would disclose the first or last character of the secret.
CONTROLLED_MESSAGES = frozenset({
    "secret resolved",
    "Cannot connect to the Docker daemon",
    "docker reachable",
    "event-bus dry-run only; installer dry-run not executed",
    "live deploy is not open in this slice",
})
CONTROLLED_CONSTANTS = CONTROLLED_VALUES | CONTROLLED_KEYS | CONTROLLED_MESSAGES


class ProtocolValueRefused(TypeError):
    """A fixed protocol constant holds a registered secret."""


def _is_controlled_value(value):
    return isinstance(value, str) and value in CONTROLLED_VALUES


def _is_controlled_key(value):
    return isinstance(value, str) and value in CONTROLLED_KEYS


def refuse_unprotectable_secret(value, key=None):
    """Refuse a secret that lives inside a constant the bus must emit verbatim."""
    if not isinstance(value, str) or not value:
        return
    for constant in CONTROLLED_CONSTANTS:
        if value in constant:
            raise schema.ConfigError(
                "SECRET_NOT_PROTECTABLE",
                "The secret is part of a fixed protocol constant and cannot be protected.",
                key,
            )


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def total_from_headers(headers):
    if not headers:
        return None
    for key, value in headers.items():
        if str(key).lower() == "content-length" and value not in (None, ""):
            text = str(value).strip()
            if not text or any(ch < "0" or ch > "9" for ch in text):
                return None
            parsed = int(text, 10)
            return parsed if parsed >= 0 else None
    return None


_SGR_RE = re.compile(r"\x1b\[[0-9;:]*m")


def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text):
    return sum(char_width(ch) for ch in strip_ansi(text) if ch != "\t")


def strip_ansi(text):
    return secrets_mgr.strip_terminal_escapes(text)


def strip_controls_keep_sgr(text):
    held = []

    def save(match):
        held.append(match.group(0))
        return "\ue000{0}\ue001".format(len(held) - 1)

    cleaned = strip_ansi(_SGR_RE.sub(save, text))
    for index, seq in enumerate(held):
        cleaned = cleaned.replace("\ue000{0}\ue001".format(index), seq)
    return cleaned


def expand_tabs(text, start=0, tabstop=8):
    out = []
    column = start
    for ch in str(text):
        if ch == "\n":
            out.append(ch)
            column = start
            continue
        if ch == "\t":
            spaces = tabstop - (column % tabstop)
            if spaces == 0:
                spaces = tabstop
            out.append(" " * spaces)
            column += spaces
            continue
        out.append(ch)
        column += char_width(ch)
    return "".join(out)


def wrap_text(text, width, start=0):
    width = max(int(width), 1)
    text = expand_tabs(strip_ansi(text), start=start)
    lines = []
    for paragraph in text.split("\n"):
        current = []
        used = 0
        for ch in paragraph:
            needed = char_width(ch)
            if needed > width and not current:
                lines.append(ch)
                continue
            if current and used + needed > width:
                lines.append("".join(current))
                current = [ch]
                used = needed
            else:
                current.append(ch)
                used += needed
        if current or not paragraph:
            lines.append("".join(current))
    return lines or [""]


def _parse_columns(raw, default=80):
    try:
        value = int(str(raw).strip())
        return value if value >= 1 else default
    except (TypeError, ValueError):
        return default


def detect_columns(env=None, stream=None, default=80):
    """Prefer a positive COLUMNS value, otherwise measure the destination terminal."""
    env = os.environ if env is None else env
    raw = env.get("COLUMNS")
    if raw not in (None, ""):
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            value = 0
        if value >= 1:
            return value
    if stream is not None:
        try:
            fd = stream.fileno()
            measured = os.get_terminal_size(fd).columns
            if measured >= 1:
                return measured
        except (AttributeError, OSError, ValueError):
            pass
    try:
        measured = shutil.get_terminal_size(fallback=(default, 24)).columns
        if measured >= 1:
            return measured
    except (OSError, ValueError):
        pass
    return default


def plain_terminal(columns, no_color, term, tty):
    if no_color or not term or term == "dumb" or not tty:
        return True
    return _parse_columns(columns) < 60


def render_human(message, *, columns, no_color, term, tty, conflict=False):
    if plain_terminal(columns, no_color, term, tty):
        text = strip_ansi(message)
        return "\n".join(wrap_text(text, columns))
    text = strip_controls_keep_sgr(message)
    if conflict:
        text = "\033[31m" + strip_ansi(text) + "\033[0m"
    return text


class RedrawThrottle:
    """Coalesce only consecutive progress frames that share phase and kind.

    Human redraws stay at or below 10 Hz. A terminal emit does not burst-drain
    earlier queued frames at the same timestamp. Ordinary ok/note/warn frames
    are never coalesced. Retained frames stay queued until a later tick, flush,
    or the final close drain.
    """

    def __init__(self, clock=None, sleep=None):
        self.clock = clock or time.monotonic
        self.sleep = sleep
        self.interval = 0.1
        self.last_draw = None
        self.pending = None
        self.queue = []
        self.rendered = []

    def _coalescible(self, pending, frame):
        return (
            pending is not None
            and pending.get("coalesce")
            and frame.get("coalesce")
            and not frame.get("terminal")
            and not pending.get("terminal")
            and pending.get("kind") == frame.get("kind")
            and pending.get("phase") == frame.get("phase")
        )

    def submit(self, frame):
        if self._coalescible(self.pending, frame):
            self.pending = frame
            return self._draw_ready()
        if self.pending is not None:
            self.queue.append(self.pending)
            self.pending = None
        if self.queue:
            self.pending = frame
            return self._draw_ready()
        now = self.clock()
        if self.last_draw is None or now - self.last_draw + 1e-9 >= self.interval:
            self.last_draw = now
            self.rendered.append(frame)
            return [frame]
        self.pending = frame
        return []

    def _draw_ready(self):
        now = self.clock()
        if self.last_draw is not None and now - self.last_draw + 1e-9 < self.interval:
            return []
        return self._take_frame(now)

    def _take_frame(self, now):
        if not self.retained():
            return []
        frame = self.queue.pop(0) if self.queue else self.pending
        if frame is self.pending:
            self.pending = None
        if frame is None:
            return []
        self.last_draw = now
        self.rendered.append(frame)
        return [frame]

    def flush(self):
        return self._draw_ready()

    def force_one(self):
        """A nested flush may consume the interval while the sleeper runs."""
        sleeper = self.sleep or getattr(self.clock, "sleep", None) or time.sleep
        while self.retained():
            ready = self._draw_ready()
            if ready:
                return ready
            last = self.last_draw
            before = self.clock()
            delay = last + self.interval - before
            if delay <= 0:
                continue
            deadline = time.monotonic() + delay
            sleeper(delay)
            if self.clock() == before and self.last_draw == last:
                # A frozen injected clock still needs a real, bounded wait.
                time.sleep(max(0, deadline - time.monotonic()))
                if self.last_draw == last:
                    return self._take_frame(self.clock())
        return []

    def retained(self):
        return bool(self.queue) or self.pending is not None

    def mark_drawn(self):
        self.last_draw = self.clock()


def _owned_by_us(st):
    return st.st_uid == os.geteuid()


def _refuse_symlink(path, label):
    path = Path(path)
    if path.is_symlink():
        raise OSError(label + " must not be a symlink")
    return path


def ensure_private_dir(path):
    path = Path(path)
    parent = path.parent
    _refuse_symlink(parent, "log parent")
    _refuse_symlink(path, "log root")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise OSError("log root must be a real directory")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or not _owned_by_us(st):
            raise OSError("log root is not an owned directory")
        os.fchmod(fd, 0o700)
        st = os.fstat(fd)
        if stat.S_IMODE(st.st_mode) != 0o700:
            raise OSError("log root is not mode 0700")
    finally:
        os.close(fd)
    return path


def open_private_log(path):
    path = Path(path)
    parent = ensure_private_dir(path.parent)
    if path.is_symlink():
        raise OSError("log file must not be a symlink")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(parent, dir_flags)
    try:
        flags = os.O_CREAT | os.O_APPEND | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path.name, flags, 0o600, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or not _owned_by_us(st) or st.st_nlink != 1:
            raise OSError("log file is not a single-link owned regular file")
        os.fchmod(fd, 0o600)
        st = os.fstat(fd)
        if stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1:
            raise OSError("log file is not mode 0600")
        return fd
    except Exception:
        os.close(fd)
        raise


def _write_all(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write to log")
        written += n


def _repair_log_tail(fd):
    """Drop an incomplete trailing record so the next append stays valid NDJSON."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not _owned_by_us(st):
        raise OSError("log file is not a single-link owned regular file")
    size = st.st_size
    if size <= 0:
        return
    window = min(size, 65536)
    os.lseek(fd, size - window, os.SEEK_SET)
    data = b""
    while len(data) < window:
        chunk = os.read(fd, window - len(data))
        if not chunk:
            break
        data += chunk
    if data.endswith(b"\n"):
        return

    def _truncate_at(abs_index):
        os.ftruncate(fd, abs_index)

    newline = data.rfind(b"\n")
    if newline >= 0:
        _truncate_at(size - len(data) + newline + 1)
        return
    cursor = size - len(data)
    while cursor > 0:
        step = min(65536, cursor)
        cursor -= step
        os.lseek(fd, cursor, os.SEEK_SET)
        chunk = os.read(fd, step)
        newline = chunk.rfind(b"\n")
        if newline >= 0:
            _truncate_at(cursor + newline + 1)
            return
    _truncate_at(0)


class EventBus:
    def __init__(self, *, log_dir=None, log_name="deploy-local.log", persist=True, events=False,
                 json_mode=False, columns=80, no_color=False, term="xterm", tty=True,
                 clock=None, stdout=None, stderr=None, secrets=(), sleep=None):
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.run_id = uuid.uuid4().hex
        self.seq = 0
        self.records = []
        self.events = bool(events or json_mode)
        self.json_mode = bool(json_mode)
        self.columns = _parse_columns(columns)
        self.no_color = bool(no_color)
        self.term = term or ""
        self.tty = bool(tty)
        self.stdout = sys.stdout if stdout is None else stdout
        self.stderr = sys.stderr if stderr is None else stderr
        self.human_lines = []
        # A one-shot iterable (a generator) must feed both the refusal check
        # and the redactor, so it is materialized exactly once.
        secrets = list(secrets)
        for secret in secrets + list(secrets_mgr.runtime_secrets()):
            refuse_unprotectable_secret(secret)
        self.redactor = secrets_mgr.StreamingRedactor(secrets)
        self._failed = False
        self._lock = threading.RLock()
        self._closing = False
        self._kind_key = os.urandom(32)
        self.throttle = RedrawThrottle(self.clock, sleep)
        self._field_tails = {}
        self._reserved = {
            "schema_version", "seq", "ts", "run_id", "elapsed", "total",
            "phase", "event", "status", "message", "percent",
        }
        self.persist = bool(persist and log_dir)
        self.log_path = None
        self._log_fd = None
        if self.persist:
            root = ensure_private_dir(log_dir)
            self.log_path = root / log_name
            self._log_fd = open_private_log(self.log_path)

    def close(self):
        fd = None
        try:
            with self._lock:
                self._closing = True
                try:
                    self._drain_ui_locked(final=True)
                finally:
                    fd, self._log_fd = self._log_fd, None
        finally:
            if fd is not None:
                os.close(fd)

    def _append_log(self, payload):
        fd = self._log_fd
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            _repair_log_tail(fd)
            start = os.fstat(fd).st_size
            try:
                _write_all(fd, payload)
                os.fsync(fd)
            except Exception:
                try:
                    os.ftruncate(fd, start)
                    os.fsync(fd)
                except Exception:
                    pass
                raise
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)

    def add_secret(self, secret):
        self.redactor.add(secret)

    def redact(self, text, final=True):
        return self.redactor.push(text, final=final)

    def _elapsed(self):
        value = self.clock() - self.started
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("elapsed must be numeric")
        return float(value)

    def _contains_secret(self, text):
        return secrets_mgr.contains_secret(text, self.redactor.secrets)

    def _controlled(self, value, field):
        """Emit a fixed constant verbatim, or refuse it when it holds a secret."""
        if self._contains_secret(value):
            raise ProtocolValueRefused(
                "controlled {0} value contains a registered secret".format(field)
            )
        return value

    def _clean_field(self, value, field):
        if _is_controlled_value(value):
            return self._controlled(value, field)
        return self._clean_text(value, field=field)

    def _clean_message(self, value):
        if isinstance(value, str) and value in CONTROLLED_MESSAGES:
            return self._controlled(value, "message")
        return self._clean_text(value, field="message")

    def _clean_text(self, value, field="message"):
        raw = strip_ansi("" if value is None else str(value))
        sealed = self.redactor.seal(raw)
        previous = self._field_tails.get(field, "")
        if previous and self.redactor.masks_join(previous, raw):
            sealed = "<redacted>"
        tail = (previous + raw)[-240:]
        self._field_tails[field] = tail
        return sealed

    def _clean_protocol_value(self, value):
        if isinstance(value, str):
            if _is_controlled_value(value) or _is_controlled_key(value):
                return self._controlled(value, "protocol")
            return self._clean_text(value, field="protocol")
        return self._clean_extra(value)

    def _clean_extra(self, value):
        if isinstance(value, str):
            return self._clean_text(value, field="extra")
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise TypeError("non-finite number")
            return value
        if isinstance(value, dict):
            cleaned = {}
            for key, item in value.items():
                raw_key = str(key)
                if _is_controlled_key(raw_key):
                    new_key = self._controlled(raw_key, "key")
                else:
                    new_key = self._clean_text(raw_key, field="extra-key")
                if new_key in cleaned:
                    raise TypeError("sensitive field name")
                cleaned[new_key] = self._clean_extra(item)
            return cleaned
        if isinstance(value, (list, tuple)):
            return [self._clean_extra(item) for item in value]
        raise TypeError("unsupported extra")

    def emit(self, *, phase, event, status, message, total=None, percent=None, kind=None, terminal=None, **extra):
        extra.pop("coalesce", None)
        with self._lock:
            return self._emit_locked(
                phase=phase, event=event, status=status, message=message,
                total=total, percent=percent, kind=kind, terminal=terminal, **extra
            )

    def _emit_locked(self, *, phase, event, status, message, total=None, percent=None, kind=None,
                     terminal=None, coalesce=False, **extra):
        if self._closing:
            raise OSError("event writer closed")
        if self._failed:
            raise OSError("event writer already failed")
        if isinstance(total, bool) or (total is not None and type(total) is not int):
            raise TypeError("total must be an int or null")
        conflict = extra.pop("conflict", False)
        phase_change = extra.pop("phase_change", False)
        elapsed = self._elapsed()
        if isinstance(elapsed, bool) or not isinstance(elapsed, float) or not math.isfinite(elapsed):
            raise TypeError("elapsed must be a finite float")
        record = {
            "schema_version": 1,
            "seq": self.seq + 1,
            "ts": utc_now(),
            "run_id": self.run_id,
            "phase": self._clean_field(phase, "phase"),
            "event": self._clean_field(event, "event"),
            "status": self._clean_field(status, "status"),
            "message": self._clean_message(message),
            "elapsed": elapsed,
            "total": total,
        }
        for key, value in extra.items():
            if isinstance(value, float) and not math.isfinite(value):
                raise TypeError("non-finite number")
            raw_key = str(key)
            if _is_controlled_key(raw_key):
                clean_key = self._controlled(raw_key, "key")
            else:
                clean_key = self._clean_text(raw_key, field="extra-key")
            if clean_key != raw_key:
                if clean_key in self._reserved or clean_key in record:
                    raise TypeError("sensitive field name")
                key_out = clean_key
            elif key in self._reserved:
                continue
            else:
                key_out = key
            if isinstance(value, bool):
                raise TypeError("boolean extra fields are rejected")
            if key_out in record:
                raise TypeError("sensitive field name")
            if raw_key in PROTOCOL_KEYS:
                record[key_out] = self._clean_protocol_value(value)
            else:
                record[key_out] = self._clean_extra(value)
        if total is not None and percent is not None and not isinstance(percent, bool):
            if isinstance(percent, float) and not math.isfinite(percent):
                raise TypeError("non-finite number")
            record["percent"] = int(percent)
        self._validate(record)
        try:
            line = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
        except (TypeError, ValueError):
            raise TypeError("record is not strict JSON") from None
        self.seq = record["seq"]
        self.records.append(record)
        try:
            if self._log_fd is not None:
                self._append_log(line.encode("utf-8"))
            if self.events:
                self.stdout.write(line)
                self.stdout.flush()
        except Exception:
            self._failed = True
            raise
        is_terminal = bool(terminal) or phase_change or record["status"] in ("error", "fail", "final")
        frame = {
            # Only equality is needed for coalescing. Never queue caller text.
            "kind": hashlib.blake2b(str(kind or record["event"]).encode("utf-8", "surrogatepass"),
                                    key=self._kind_key, digest_size=16).hexdigest(),
            "phase": record["phase"],
            "terminal": is_terminal,
            "coalesce": bool(coalesce) and not is_terminal,
            "text": render_human(
                record["message"], columns=self.columns, no_color=self.no_color,
                term=self.term, tty=self.tty, conflict=conflict,
            ),
            "seq": record["seq"],
        }
        for item in self.throttle.submit(frame):
            self._draw_frame(item)
        return record

    def flush_ui(self):
        with self._lock:
            self._drain_ui_locked(final=False)

    def _drain_ui_locked(self, final=False):
        while True:
            drawn = self.throttle.flush()
            if not drawn and final and self.throttle.retained():
                drawn = self.throttle.force_one()
            if not drawn:
                break
            for item in drawn:
                if item is None:
                    continue
                self._draw_frame(item)

    def _draw_frame(self, item):
        self._write_human(item["text"])
        self.throttle.mark_drawn()

    def _write_human(self, text):
        self.human_lines.append(text)
        self.stderr.write(text + "\n")
        self.stderr.flush()

    def _validate(self, record):
        if record["schema_version"] != 1 or type(record["seq"]) is not int:
            raise TypeError("invalid ndjson identity")
        if isinstance(record["elapsed"], bool) or not isinstance(record["elapsed"], float):
            raise TypeError("invalid elapsed")
        if record["total"] is not None and type(record["total"]) is not int:
            raise TypeError("invalid total")
        for key in REQUIRED_TEXT:
            if not isinstance(record[key], str) or not record[key].strip():
                raise TypeError("missing " + key)

    def progress(self, *, phase, event, message, current, total, kind):
        percent = None
        if total is not None:
            current, total = int(current), int(total)
            percent = int((current * 100) / total) if total else 0
        with self._lock:
            return self._emit_locked(phase=phase, event=event, status="running", message=message,
                                     total=total, percent=percent, kind=kind, terminal=False, coalesce=True)


KNOWN_FLAGS = ("--events", "--json", "--non-interactive", "--dry-run", "--print-config")
KNOWN_VALUE_OPTIONS = ("--secret-file", "--mode")
PASSTHROUGH_FLAGS = (
    "--yes", "--confirm-wipe", "--regenerate-secrets", "--accept-drift", "--accept-image-drift",
)
PASSTHROUGH_VALUE_OPTIONS = ("--set", "--unset", "--config", "--secret-fd")
KNOWN_SUBCOMMANDS = ("deploy",)


class CliUsageError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _reject_option_like(name, value):
    if value is None or value == "" or str(value).startswith("-"):
        raise CliUsageError("UNKNOWN_ARGUMENT", "missing value for {0}".format(name))


def _store_named_value(parsed, seen_values, name, value):
    _reject_option_like(name, value)
    if name in PASSTHROUGH_VALUE_OPTIONS:
        parsed["passthrough"] = True
        parsed.setdefault("forwarded", []).append((name, value))
        return
    if name == "--secret-file":
        parsed["secret_files"].append(value)
        return
    if name in seen_values:
        raise CliUsageError("UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
    if name not in KNOWN_VALUE_OPTIONS:
        raise CliUsageError("UNKNOWN_ARGUMENT", "unknown option: {0}".format(name))
    seen_values.add(name)
    parsed["values"][name] = value


def parse_argv(argv):
    """Parse the event slice without consuming installer-owned flags."""
    parsed = {
        "flags": set(),
        "values": {},
        "secret_files": [],
        "subcommands": [],
        "passthrough": False,
        "forwarded": [],
    }
    seen_values = set()
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            raise CliUsageError("UNKNOWN_ARGUMENT", "unknown option: --")
        if arg in PASSTHROUGH_FLAGS:
            if arg in parsed["flags"]:
                raise CliUsageError("UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            parsed["flags"].add(arg)
            parsed["passthrough"] = True
        elif arg in KNOWN_FLAGS:
            if arg in parsed["flags"]:
                raise CliUsageError("UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            parsed["flags"].add(arg)
        elif arg.startswith("--") and "=" in arg:
            name, _, value = arg.partition("=")
            _store_named_value(parsed, seen_values, name, value)
        elif arg in KNOWN_VALUE_OPTIONS or arg in PASSTHROUGH_VALUE_OPTIONS:
            if index + 1 >= len(argv):
                raise CliUsageError("UNKNOWN_ARGUMENT", "missing value for {0}".format(arg))
            value = argv[index + 1]
            _reject_option_like(arg, value)
            _store_named_value(parsed, seen_values, arg, value)
            index += 1
        elif arg.startswith("-"):
            raise CliUsageError("UNKNOWN_ARGUMENT", "unknown option: {0}".format(arg))
        elif arg in KNOWN_SUBCOMMANDS:
            if parsed["subcommands"]:
                raise CliUsageError("UNKNOWN_ARGUMENT", "Duplicate subcommand is not accepted.")
            parsed["subcommands"].append(arg)
        else:
            raise CliUsageError("UNKNOWN_SUBCOMMAND", "unknown token: {0}".format(arg))
        index += 1
    return parsed


def _structured_error(code, message, key=None):
    error = {"code": code, "message": message}
    if key:
        error["key"] = key
    sys.stderr.write(json.dumps({"error": error}) + "\n")
    sys.stderr.flush()


def _events_requested(argv):
    saw_events = False
    saw_json = False
    leading = ""
    expect_val = False
    value_opts = {
        "--config", "--set", "--unset", "--secret-file", "--secret-fd", "--mode",
        "--project", "--deploy-dir", "-p",
    }
    for arg in argv:
        if expect_val:
            expect_val = False
            continue
        if arg == "--":
            break
        if arg in value_opts:
            expect_val = True
            continue
        if arg.startswith("--events"):
            saw_events = True
            continue
        if arg == "--json" or arg.startswith("--json="):
            saw_json = True
            continue
        if arg.startswith("-"):
            continue
        if not leading:
            leading = arg
    if saw_events:
        return True
    if saw_json and leading in ("", "deploy"):
        return True
    return False


def _validate_secret_key(spec):
    """Validate a `key=path` reference with the installer's own rule.

    The fault preflight must refuse a malformed reference with the same code
    and key the installer reports, before any docker probe or log directory.
    """
    return config_loader._secret_key(spec)


def _read_secret_assignment(spec, env=None):
    """Read a `key=path` secret used only to redact watch output.

    The key and file go through the installer's own checks (declared
    `secret=True` key, no symlink, current-user-owned `0600` regular file,
    size cap, one UTF-8 line). The body is not coerced to the option's value
    type: a watch only masks it, so a DSN-shaped key never rejects the
    canary it must hide. Returns `(key, body)`.
    """
    key, reference = _validate_secret_key(spec)
    target = schema._assert_no_symlink_path(reference, environ=env)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise schema.ConfigError("SECRET_FILE_OPEN_FAILED", "Secret file could not be opened safely.", key) from exc
    try:
        info = os.fstat(fd)
        config_loader._check_regular_file(info, key)
        limit = config_loader.MAX_SECRET_BYTES
        if info.st_size > limit:
            raise schema.ConfigError("SECRET_TOO_LARGE", "Secret input exceeds 64 KiB.", key)
        chunks = []
        remaining = limit + 1
        while remaining > 0:
            chunk = os.read(fd, min(16384, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > limit:
        raise schema.ConfigError("SECRET_TOO_LARGE", "Secret input exceeds 64 KiB.", key)
    if data.endswith(b"\n"):
        data = data[:-1]
        if data.endswith(b"\r"):
            data = data[:-1]
    try:
        body = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise schema.ConfigError("INVALID_SECRET_ENCODING", "Secret input must be UTF-8 on one line.", key) from exc
    if not body or any(
        ord(ch) < 32 or ord(ch) == 127 or (0x80 <= ord(ch) <= 0x9F) or ch in ("\u2028", "\u2029")
        for ch in body
    ):
        raise schema.ConfigError("INVALID_SECRET_ENCODING", "Secret input must be nonempty UTF-8 on one line.", key)
    refuse_unprotectable_secret(body, key)
    return key, body


def _docker_version():
    try:
        return subprocess.run(["docker", "version"], capture_output=True, text=True, check=False)
    except OSError:
        class _Down:
            returncode = 1
            stdout = ""
            stderr = "Cannot connect to the Docker daemon"
        return _Down()


def _read_installer_secret(spec, env):
    key, _raw = _validate_secret_key(spec)
    value = config_loader.read_secret_file(spec, environ=env)
    refuse_unprotectable_secret(value, key)
    secrets_mgr.register_runtime_secret(value)
    return key, value


def _load_secret_specs(specs, env):
    loaded = []
    for spec in specs:
        _validate_secret_key(spec)
    for spec in specs:
        key, body = _read_installer_secret(spec, env)
        loaded.append((key, body))
    return loaded


def _emit_resolved(bus, keys):
    for key in keys:
        bus.emit(
            phase="secrets", event="secret_resolved", status="ok",
            message="secret resolved", key=key, provenance="secret-file",
            value="<redacted>", terminal=True,
        )


def _saved_project(deploy_dir):
    state = Path(deploy_dir) / "deploy-state.json"
    if state.is_symlink() or not state.is_file():
        return None
    try:
        doc = json.loads(state.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    values = doc.get("values") if isinstance(doc.get("values"), dict) else doc
    project = values.get("deployment.project_name")
    if isinstance(project, str) and project and project not in (".", "..") and "/" not in project and "\\" not in project:
        return project
    return None


def _resolve_log_target(parsed, env):
    """Resolve the private log root through the installer's own deploy-dir rule.

    An empty `MEGA2_DEPLOY_DIR` must fall back to `~/.mega2` exactly as the
    installer does; `Path("")` would otherwise write a `secrets/` tree into the
    current working directory.
    """
    state_path = config_loader.resolve_saved_state_path(environ=env)
    deploy_dir = state_path.parent
    project = _saved_project(deploy_dir) or "mega2"
    if project in (".", "..") or "/" in project or "\\" in project:
        raise CliUsageError("INVALID_ARGUMENT", "invalid project value")
    secrets_dir = deploy_dir / "secrets"
    if secrets_dir.is_symlink():
        raise CliUsageError("UNSAFE_PATH", "secrets directory must not be a symlink")
    project_dir = secrets_dir / project
    if project_dir.is_symlink():
        raise CliUsageError("UNSAFE_PATH", "project log directory must not be a symlink")
    return project_dir


def _narrow_fault_shape(parsed, events):
    if events or parsed["passthrough"]:
        return False
    if "--non-interactive" not in parsed["flags"]:
        return False
    if "--dry-run" in parsed["flags"] or "--print-config" in parsed["flags"]:
        return False
    if len(parsed["secret_files"]) != 1:
        return False
    if "--mode" not in parsed["values"]:
        return False
    if parsed["subcommands"]:
        return False
    return True


def run_cli(argv, env=None):
    env = os.environ if env is None else env
    events_requested = _events_requested(argv)
    try:
        parsed = parse_argv(argv)
    except CliUsageError as exc:
        if not events_requested:
            return 0
        _structured_error(exc.code, exc.message)
        return 2
    if "--print-config" in parsed["flags"]:
        return 0
    dry_run = "--dry-run" in parsed["flags"]
    events = "--events" in parsed["flags"] or "--json" in parsed["flags"]
    if events and parsed["passthrough"]:
        _structured_error("UNKNOWN_ARGUMENT", "installer options are not accepted with --events or --json")
        return 2
    columns = detect_columns(env, sys.stderr)
    no_color = bool(env.get("NO_COLOR"))
    term = env.get("TERM", "xterm")
    if not events and not _narrow_fault_shape(parsed, events):
        return 0
    if not events:
        try:
            for spec in parsed["secret_files"]:
                _validate_secret_key(spec)
            # The mode is validated before the docker probe, as the installer does.
            config_loader.validate_non_interactive_mode(parsed["values"].get("--mode"))
        except schema.ConfigError as exc:
            _structured_error(exc.code, exc.message, getattr(exc, "key", None))
            return 2
        except CliUsageError as exc:
            _structured_error(exc.code, exc.message)
            return 2
        probe = _docker_version()
        if probe.returncode == 0:
            return 0
        try:
            loaded = _load_secret_specs(parsed["secret_files"], env)
            log_dir = _resolve_log_target(parsed, env)
        except schema.ConfigError as exc:
            _structured_error(exc.code, exc.message, getattr(exc, "key", None))
            return 2
        except CliUsageError as exc:
            _structured_error(exc.code, exc.message)
            return 2
        try:
            bus = EventBus(
                log_dir=log_dir, persist=True, events=False, json_mode=False,
                columns=columns, no_color=no_color, term=term, tty=sys.stderr.isatty(), secrets=[body for _key, body in loaded],
            )
        except schema.ConfigError as exc:
            _structured_error(exc.code, exc.message, getattr(exc, "key", None))
            return 2
        try:
            _emit_resolved(bus, [key for key, _body in loaded])
            bus.emit(
                phase="preflight", event="docker", status="error",
                message="Cannot connect to the Docker daemon",
                stage="preflight", code="DOCKER_UNREACHABLE", terminal=True,
            )
            bus.flush_ui()
            return 1
        finally:
            bus.close()
    try:
        # An explicit mode is validated before the probe and before any log
        # directory or log file is created.
        mode = parsed["values"].get("--mode")
        if mode is not None:
            config_loader.validate_non_interactive_mode(mode)
        loaded = _load_secret_specs(parsed["secret_files"], env) if parsed["secret_files"] else []
        log_dir = None if dry_run else _resolve_log_target(parsed, env)
    except schema.ConfigError as exc:
        _structured_error(exc.code, exc.message, getattr(exc, "key", None))
        return 2
    except CliUsageError as exc:
        _structured_error(exc.code, exc.message)
        return 2
    try:
        bus = EventBus(
            log_dir=log_dir,
            persist=not dry_run,
            events=events,
            json_mode="--json" in parsed["flags"],
            columns=columns, no_color=no_color, term=term, tty=sys.stderr.isatty(),
            secrets=[body for _key, body in loaded],
        )
    except schema.ConfigError as exc:
        _structured_error(exc.code, exc.message, getattr(exc, "key", None))
        return 2
    try:
        if loaded:
            _emit_resolved(bus, [key for key, _body in loaded])
        probe = _docker_version()
        if probe.returncode != 0:
            detail = (probe.stderr or probe.stdout or "").strip()
            message = "Cannot connect to the Docker daemon"
            if detail:
                message = message + ": " + detail
            bus.emit(
                phase="preflight", event="docker", status="error",
                message=message,
                stage="preflight", code="DOCKER_UNREACHABLE", terminal=True,
            )
            bus.flush_ui()
            return 1
        bus.emit(phase="preflight", event="docker", status="ok", message="docker reachable", total=None)
        if dry_run:
            bus.emit(
                phase="run", event="dry_run", status="skipped",
                message="event-bus dry-run only; installer dry-run not executed",
                total=None, terminal=True,
            )
            bus.flush_ui()
            return 0
        bus.emit(phase="run", event="deploy", status="error", message="live deploy is not open in this slice",
                 terminal=True)
        bus.flush_ui()
        return 2
    finally:
        bus.close()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "cli":
        argv = argv[1:]
    try:
        return run_cli(argv)
    except CliUsageError as exc:
        _structured_error(exc.code, exc.message)
        return 2
    except schema.ConfigError as exc:
        _structured_error(exc.code, exc.message, getattr(exc, "key", None))
        return 2
    except Exception:
        _structured_error("EVENTS_BUS_FAILED", "the event bus failed")
        return 2


if __name__ == "__main__":
    sys.exit(main())
