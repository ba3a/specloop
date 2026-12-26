#!/usr/bin/env python
"""specloop: a spec-driven development state machine for Claude Code, driven by hooks.

Hook entry points (read hook JSON from stdin):
    engine.py context <SessionStart|UserPromptSubmit>
    engine.py pretool
    engine.py stop

Manual commands (used by slash commands):
    engine.py init <spec-path>   load a specification, status -> ready
    engine.py init-feature <spec-path>
                                 load a specification in feature mode (multi-commit workflow)
    engine.py go                 start (or resume) the workflow
    engine.py pause              stop driving the session, keep the phase
    engine.py advance            force-pass the current phase
    engine.py status             print the current state
    engine.py reset              delete state and run artifacts
    engine.py update [check|skip|never]
                                 check for kit updates now and report, skip or silence them
    engine.py quality [run|init|mode|accept]
                                 list the quality gates, or run, set up, place or accept them
    engine.py update-check       background update check (run detached; prints nothing)

Configuration is layered, later layers winning in a deep merge:
    defaults.json      shipped with the kit, replaced on update
    config.json        owned by the project and shared through git, never touched by updates
    config.local.json  personal, per person and git-ignored, optional; an invalid file is
                       ignored with a warning on stderr
Phase instructions are read from overrides/<phase>.md first, then phases/<phase>.md.
Set SPECLOOP_DISABLED=1 to turn every hook into a no-op.
"""

import collections
import contextlib
import fnmatch
import functools
import glob
import hashlib
import io
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

BASE_DIR = os.path.join(".claude", "specloop")
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
AGENT_TOOLS = {"Agent", "Task"}  # "Task" is the name older Claude Code versions use
DONE = "done"
CHECKLIST_ITEM = re.compile(r"^\s*- \[[ x]\]", re.IGNORECASE | re.MULTILINE)
STEP_STATUSES = ("pending", "active", "done", "empty")
LOCKED_STATUSES = ("done", "empty")
COMMIT_TYPES = ("feat", "fix", "refactor", "test", "docs", "chore", "perf", "build", "ci", "style")
MAX_TITLE_LENGTH = 72
FAILURE_FILE = "last-failure.md"
COMMIT = "commit"
REPLAN_FILE = "replan.md"
REVIEW_FILE = "review.md"
LATE_REVIEW_FILE = "late-review.md"
SEAL_FILE = "sealed.json"
ATTEMPTS_DIR = "attempts"
MAX_SLUG_LENGTH = 50
STATE_LOCK = "state.lock"
STATE_LOCK_STALE_SEC = 30
LOCK_WAIT_SEC = 5
LOCK_POLL_SEC = 0.05
FILE_RETRY_SEC = 1
FILE_RETRY_POLL_SEC = 0.005
LOAD_RETRY_SEC = 0.25
CLAIMABLE_STATUSES = ("ready", "active", "paused", "stalled")
RUNNING_STATUSES = ("active", "paused", "stalled")
OWNER_ONLY_COMMANDS = ("advance", "reset")
IN_FLIGHT_TASKS = ("subagent", "workflow", "teammate")
COMMIT_PENDING = object()
STALE_PATHS = ("{run_dir}/" + REVIEW_FILE, "{run_dir}/" + REPLAN_FILE)
VERDICT_PREFIX = re.compile(r"^(?:\s|#+(?=\s)|[-+*](?=\s))+")  # Markdown heading and list markers
VERDICT_WRAP = " \t`*_"  # whitespace and emphasis around a verdict
INDENTED_CODE = re.compile(r"^(?: {4}| {0,3}\t)")  # four columns of indentation: an indented code block
QUOTE_PREFIX = re.compile(r"(?: {0,3}>)*")  # blockquote markers at the start of a line
CODE_FENCE = re.compile(r"((?:[ \t>]|[-+*](?=[ \t])|[0-9]{1,9}[.)](?=[ \t]))*)(`{3,}|~{3,})(.*)$")  # opener
FENCE_CLOSE = re.compile(r"((?: {0,3}>)*) {0,3}(`{3,}|~{3,})[ \t]*$")  # closer: a bare run, never behind a list marker
LINE_BREAK = re.compile(r"\r\n|\r|\n")


class StateCorrupt(Exception):
    """state.json exists but stayed unreadable for LOAD_RETRY_SEC."""


class LockBusy(Exception):
    """A lock was still taken after the wait."""


class NoResult(Exception):
    """A gate that runs on GitHub got no result, and `reason` says why. It is never a failed test."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class RefusedPrefix(Exception):
    """quality.github.branchPrefix gives a temporary branch that may not be pushed, and `reason` says why. Unlike
    NoResult, no fallback applies."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Unchanged(Exception):
    """Raised inside update_state: leave the state as it is and return `value`."""

    def __init__(self, value=None):
        super().__init__(value)
        self.value = value


def project_dir(hook_input=None):
    if os.environ.get("CLAUDE_PROJECT_DIR"):
        return os.environ["CLAUDE_PROJECT_DIR"]
    if hook_input and hook_input.get("cwd"):
        return hook_input["cwd"]
    return os.getcwd()


def _path(root, *parts):
    return os.path.join(root, BASE_DIR, *parts)


def _rel(*parts):
    return "/".join((BASE_DIR.replace("\\", "/"),) + parts)


def deep_merge(base, override):
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _read_local_config(root):
    """Read config.local.json; a missing, unreadable or invalid file counts as {} (with a warning)."""
    try:
        with open(_path(root, "config.local.json"), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        reason = str(e).splitlines()[0] if str(e) else e.__class__.__name__
        sys.stderr.write("[specloop] ignoring %s: %s\n" % (_rel("config.local.json"), reason))
        return {}
    if not isinstance(data, dict):
        sys.stderr.write("[specloop] ignoring %s: top level is not a JSON object\n" % _rel("config.local.json"))
        return {}
    return data


def _apply_push_consent(config, local):
    """Take quality.github.allowPush from config.local.json alone: a shared file cannot consent for a person."""
    github = quality_block(config).get("github")
    if not isinstance(github, dict):
        return
    own = quality_block(local).get("github")
    if isinstance(own, dict) and "allowPush" in own:
        github["allowPush"] = own["allowPush"]
    elif isinstance(github.get("allowPush", False), bool):  # another type stays, so that validation reports it
        github["allowPush"] = False


def load_config(root):
    config = deep_merge(_read_json(_path(root, "defaults.json")), _read_json(_path(root, "config.json")))
    local = _read_local_config(root)
    config = deep_merge(config, local)
    _apply_push_consent(config, local)
    # Phases explicitly set to null in config.json or config.local.json are removed.
    agents = config.get("agents")
    if isinstance(agents, dict) and isinstance(agents.get("tiers"), dict):
        # A tier (or a tier's phase entry) set to null is removed.
        agents["tiers"] = {k: dict(v, phases={p: e for p, e in v["phases"].items() if e})
                           if isinstance(v, dict) and isinstance(v.get("phases"), dict) else v
                           for k, v in agents["tiers"].items() if v is not None}
    config["phases"] = {k: v for k, v in config.get("phases", {}).items() if v}
    if not isinstance(config.get("feature"), dict):
        config["feature"] = {}
    feature = config["feature"]
    feature["planPhases"] = {k: v for k, v in (feature.get("planPhases") or {}).items() if v}
    steps = {k: v for k, v in (feature.get("stepPhases") or {}).items() if v}
    for name, phase in steps.items():
        # A step phase without a check reuses the top-level phase's check (the project's test command).
        if not phase.get("check") and config["phases"].get(name, {}).get("check"):
            steps[name] = dict(phase, check=config["phases"][name]["check"])
    feature["stepPhases"] = steps
    return config


def is_feature(state):
    return (state or {}).get("mode", "single") == "feature"


def in_step(state):
    return is_feature(state) and state.get("stepId") is not None


def phase_graph(config, state):
    """The phase graph the current run uses: `phases` in single mode; in feature mode
    `feature.planPhases` while planning and `feature.stepPhases` while a step is active."""
    if not is_feature(state):
        return config["phases"]
    if in_step(state) and not in_replan(config, state):
        return config["feature"]["stepPhases"]
    return config["feature"]["planPhases"]


def in_replan(config, state):
    """True while a feature run is in the replan phase (a step is still recorded as current)."""
    return in_step(state) and state.get("phase") == config["feature"].get("replanPhase", "feature-replan")


DEFAULT_SUBAGENT = "general-purpose"  # Claude Code's built-in agent, for a project's own phases


def phase_subagent(config, state):
    """The subagent_type of the current phase: its `subagent`, or general-purpose when it has none."""
    name = (phase_graph(config, state).get(state.get("phase")) or {}).get("subagent")
    return name if isinstance(name, str) and name else DEFAULT_SUBAGENT


def current_step(state):
    """Return (index, step) of the active step in approvedSteps, or (None, None)."""
    for index, step in enumerate((state.get("approvedSteps") or {}).get("steps", [])):
        if step.get("id") == state.get("stepId"):
            return index, step
    return None, None


def step_values(state):
    """Placeholder values for the active step; empty when no step is active."""
    index, step = current_step(state) if in_step(state) else (None, None)
    if index is None or step is None:
        return {}
    return {
        "step_index": str(index + 1),
        "step_count": str(len(state["approvedSteps"]["steps"])),
        "step_id": str(step["id"]),
        "step_title": step["title"],
        "step_description": step["description"],
        "step_acceptance": "\n".join("- " + a for a in step["acceptance"]),
        "steps_file": _rel("run", "steps.json"),
        "type": step.get("type", "feat"),
    }


def attempt_key(state):
    """Name of the current attempt's directory: <step id or "single">-<attempt>."""
    return "%s-%d" % (state["stepId"] if in_step(state) else "single", state.get("attempt", 0))


def attempt_path(root, state):
    return os.path.join(run_dir(root), ATTEMPTS_DIR, attempt_key(state))


def replan_path(root, state):
    return os.path.join(attempt_path(root, state), REPLAN_FILE)


def _retry_locked(action, *args):
    """Run a file operation, retrying PermissionError: on Windows another process may have the file open."""
    deadline = time.monotonic() + FILE_RETRY_SEC
    while True:
        try:
            return action(*args)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(FILE_RETRY_POLL_SEC)


def atomic_write(path, text):
    """Replace `path` in one step, so that a reader sees the old or the new content and never a partial file."""
    temp = "%s.%s.tmp" % (path, uuid.uuid4().hex)
    try:
        with open(temp, "x", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _retry_locked(os.replace, temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.remove(temp)
        raise


def load_state(root):
    """Return the state, None when there is none. A writer's replace can fail a read for a moment, so retry."""
    deadline = time.monotonic() + LOAD_RETRY_SEC
    while True:
        try:
            with open(_path(root, "state.json"), encoding="utf-8") as f:
                state = json.load(f)
            if not isinstance(state, dict):
                raise ValueError("the top level must be an object")
            return state
        except FileNotFoundError:
            return None
        except (ValueError, PermissionError) as e:
            if time.monotonic() >= deadline:
                raise StateCorrupt(str(e)) from e
            time.sleep(LOCK_POLL_SEC / 2)


def save_state(root, state):
    atomic_write(_path(root, "state.json"), json.dumps(state, indent=2))


class FileLock:
    """A lock file holding a random token and the time it was taken."""

    def __init__(self, path, stale_after, wait=None):
        self.path = path
        self.stale_after = stale_after
        self.wait = LOCK_WAIT_SEC if wait is None else wait
        self.token = uuid.uuid4().hex

    def __enter__(self):
        """Take the lock, waiting up to `wait` seconds (default LOCK_WAIT_SEC); a stale lock is replaced. 0 tries once, then gives up."""
        deadline = time.monotonic() + self.wait
        while True:
            if self._try_create():
                return self
            self._remove_if_stale()
            if self._try_create():
                return self
            if time.monotonic() >= deadline:
                raise LockBusy(self.path)
            time.sleep(LOCK_POLL_SEC)

    def __exit__(self, *exc):
        self.release()

    def _try_create(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except (FileExistsError, PermissionError):  # Windows: PermissionError while a delete is pending
            return False
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"token": self.token, "at": time.time()}, f)
        return True

    def _read(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def _is_stale(self, path):
        try:
            taken_at = float(self._read(path)["at"])
        except (OSError, ValueError, KeyError, TypeError):
            # Being created, or not one of ours: go by the file's age.
            try:
                taken_at = os.path.getmtime(path)
            except OSError:
                return False
        return time.time() - taken_at > self.stale_after

    def _remove_if_stale(self):
        """Rename a stale lock to a unique name first: of several processes, only one rename can succeed."""
        if not self._is_stale(self.path):
            return
        aside = "%s.%s.stale" % (self.path, uuid.uuid4().hex)
        try:
            os.rename(self.path, aside)
        except OSError:
            return
        try:
            if not self._is_stale(aside):
                # Another process replaced the stale lock just before this rename: give the new one back.
                # A link never overwrites a lock taken in the meantime.
                os.link(aside, self.path)
        except OSError:
            pass
        try:
            _retry_locked(os.remove, aside)
        except OSError:
            pass

    def release(self):
        """Remove the lock file, unless it has become another process's lock."""
        try:
            if self._read(self.path).get("token") == self.token:
                _retry_locked(os.remove, self.path)
        except (OSError, ValueError, AttributeError):
            pass


def update_state(root, fn):
    """Every state write goes through here: lock, reload, apply `fn`, raise `rev`, save, unlock.

    Return fn's result. `fn` gets an empty dict when there is no state and writes nothing by raising Unchanged.
    Never call it around a phase check or a git call: the lock is meant to be held for milliseconds."""
    with FileLock(_path(root, STATE_LOCK), STATE_LOCK_STALE_SEC):
        state = load_state(root) or {}
        try:
            result = fn(state)
        except Unchanged as e:
            return e.value
        if state:
            state["rev"] = int(state.get("rev", 0)) + 1
            save_state(root, state)
        return result


def is_owner(state, hook_input):
    """True for the chat that drives the workflow. With no owner or no session id, every chat does."""
    owner = (state or {}).get("owner")
    session = (hook_input or {}).get("session_id")
    return not owner or not session or owner.get("session") == session


def run_dir(root):
    return _path(root, "run")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def seconds_since(stamp):
    """Age of a now() timestamp; a missing or malformed one counts as very old."""
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def add_history(state, session, **entry):
    """Append a history entry; entries written by a hook name the session."""
    entry["at"] = now()
    if session:
        entry["session"] = session[:8]
    state.setdefault("history", []).append(entry)


def cmd_name(config, name):
    return "/" + config.get("commandPrefix", "") + name


# --- bounded subprocesses ------------------------------------------------------------------

RunResult = collections.namedtuple("RunResult", "returncode stdout stderr timed_out leftovers")
KILL_WAIT_SEC = 5  # How long to wait for killed processes to be gone.
CREATE_SUSPENDED = 0x4


class _WindowsJob:
    """A Windows Job Object: every process started inside it belongs to it, whatever its parent is.

    Parent pids are not enough to find a process tree: Git Bash starts programs through intermediate
    processes that exit, and `taskkill /T` cannot follow the chain past them. Closing the job kills what is
    in it, also when this process dies, until release() is called. Raises when the API is not available."""

    KILL_ON_JOB_CLOSE = 0x2000
    ACCOUNTING_INFO, EXTENDED_LIMIT_INFO = 1, 9

    def __init__(self):
        import ctypes  # Only Windows needs it, and some Python builds elsewhere lack it.
        from ctypes import wintypes
        api: Any = ctypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        class Accounting(ctypes.Structure):
            _fields_ = [("Times", ctypes.c_int64 * 4), ("TotalPageFaultCount", wintypes.DWORD),
                        ("TotalProcesses", wintypes.DWORD), ("ActiveProcesses", wintypes.DWORD),
                        ("TotalTerminatedProcesses", wintypes.DWORD)]

        self._ctypes, self._limits_type, self._accounting_type = ctypes, ExtendedLimits, Accounting
        kernel32 = api.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        kernel32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                       wintypes.DWORD, wintypes.LPVOID]
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32 = kernel32
        self._resume = api.WinDLL("ntdll").NtResumeProcess
        self._resume.argtypes = [wintypes.HANDLE]
        self._handle = kernel32.CreateJobObjectW(None, None)
        if not self._handle:
            raise OSError("CreateJobObject failed (error %d)" % api.get_last_error())
        if not self._set_limits(self.KILL_ON_JOB_CLOSE):
            error = api.get_last_error()
            self.close()
            raise OSError("SetInformationJobObject failed (error %d)" % error)

    def _set_limits(self, flags):
        limits = self._limits_type()
        limits.BasicLimitInformation.LimitFlags = flags
        return bool(self._kernel32.SetInformationJobObject(
            self._handle, self.EXTENDED_LIMIT_INFO, self._ctypes.byref(limits), self._ctypes.sizeof(limits)))

    def assign(self, proc):
        return bool(self._kernel32.AssignProcessToJobObject(self._handle, int(proc._handle)))

    def resume(self, proc):
        """Start a process created with CREATE_SUSPENDED. Popen closes the thread handle that the
        documented ResumeThread needs, so resume the process as a whole."""
        return self._resume(int(proc._handle)) == 0

    def active(self):
        """How many processes in the job are running; None when that cannot be read."""
        info = self._accounting_type()
        if not self._kernel32.QueryInformationJobObject(
                self._handle, self.ACCOUNTING_INFO, self._ctypes.byref(info), self._ctypes.sizeof(info), None):
            return None
        return info.ActiveProcesses

    def terminate(self):
        """Kill every process in the job. Return True once none is left, False if some outlast KILL_WAIT_SEC."""
        self._kernel32.TerminateJobObject(self._handle, 1)
        deadline = time.monotonic() + KILL_WAIT_SEC
        while self.active() != 0:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
        return True

    def release(self):
        """Let the processes still in the job outlive it, such as a build daemon the command started."""
        self._set_limits(0)

    def close(self):
        self._kernel32.CloseHandle(self._handle)


def _start_process(args, **kwargs):
    """Start args so that its whole process tree can be killed later. Return (proc, job); job is None on
    POSIX, where the process leads its own group, and on Windows when no job can be used."""
    if os.name != "nt":
        return subprocess.Popen(args, start_new_session=True, **kwargs), None
    try:
        job = _WindowsJob()
    except Exception:
        return subprocess.Popen(args, **kwargs), None
    try:
        # Suspended, so that it cannot start a child before it is in the job.
        proc = subprocess.Popen(args, creationflags=CREATE_SUSPENDED, **kwargs)
        assigned = job.assign(proc)
        if not job.resume(proc):
            proc.kill()
            raise OSError("the process could not be resumed after its start")
    except BaseException:
        job.close()
        raise
    if not assigned:
        job.close()
        return proc, None
    return proc, job


def _kill_process_tree(proc, job=None):
    """Kill proc and every process it started. Return True when they are known to be gone. Never raises."""
    gone = False
    try:
        if job is not None:
            gone = job.terminate()
        elif os.name == "nt":
            # /T needs the parent alive to find its children, so kill the tree before the parent. It misses
            # processes whose parent has exited, so its success proves nothing.
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
            gone = True
    except ProcessLookupError:
        gone = True
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=KILL_WAIT_SEC)
    except Exception:
        return False
    return gone


def leftovers_note(proc):
    """What to add to the timeout message of a RunResult: empty unless processes may have survived."""
    return "; some of its processes may still be running" if proc.leftovers else ""


def run_limited(args, timeout, cwd=None, env=None, merge_stderr=False):
    """Run a command for at most timeout seconds. Return RunResult(returncode, stdout, stderr, timed_out,
    leftovers) with the output as bytes; with merge_stderr the output holds both streams and stderr is empty.

    The output goes to temporary files, not pipes, so a descendant that outlives the command and keeps
    the streams open cannot block the call. On timeout the whole process tree is killed (a new session
    and killpg on POSIX, a job object on Windows) and returncode is None; `leftovers` is True when the tree
    is not known to be gone. A POSIX process that moved to a session of its own is not found. Without a
    timeout, processes the command left behind keep running. stdin is the null device.
    Raises OSError when the executable cannot be started."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc, job = _start_process(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=subprocess.STDOUT if merge_stderr else err)
        timed_out = leftovers = False
        try:
            try:
                proc.wait(timeout=timeout)
                if job is not None:
                    job.release()
            except subprocess.TimeoutExpired:
                timed_out = True
                leftovers = not _kill_process_tree(proc, job)
        finally:
            if job is not None:
                job.close()
        streams = []
        for stream in (out, err):
            stream.seek(0)
            streams.append(stream.read())
        return RunResult(None if timed_out else proc.returncode, streams[0], streams[1], timed_out, leftovers)


# --- Update checker building blocks -------------------------------------------------------

UPDATE_FILE = "update.json"
UPDATE_MODES = ("off", "notify", "auto")
VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def parse_version(text):
    """Parse 'MAJOR.MINOR.PATCH' (surrounding whitespace allowed) into a tuple; None otherwise."""
    if not isinstance(text, str):
        return None
    match = VERSION_PATTERN.match(text.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def is_major_update(installed, available):
    """True when `available` has a higher major number, or (while the major number is 0) a higher minor."""
    old, new = parse_version(installed), parse_version(available)
    if old is None or new is None:
        return False
    if new[0] != old[0]:
        return new[0] > old[0]
    return new[0] == 0 and new[1] > old[1]


def _read_json_tolerant(path):
    """Read a JSON object; a missing, unreadable or invalid file, or a non-object, gives {}."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_manifest_source(root):
    """The `source` recorded by the installer in manifest.json, or None (old install or no manifest)."""
    source = _read_json_tolerant(_path(root, "manifest.json")).get("source")
    return source if isinstance(source, dict) else None


def load_update_state(root):
    """The update checker's semaphore file, update.json; {} when missing or unreadable."""
    return _read_json_tolerant(_path(root, UPDATE_FILE))


def save_update_state(root, data):
    os.makedirs(_path(root), exist_ok=True)
    atomic_write(_path(root, UPDATE_FILE), json.dumps(data, indent=2) + "\n")


def merge_update_state(root, **values):
    """Write `values` into update.json, reloaded just now: keys written by others meanwhile stay."""
    data = load_update_state(root)
    data.update(values)
    save_update_state(root, data)
    return data


def update_mode(config):
    """The effective update mode: 'off' in CI or with SPECLOOP_DISABLED=1, else update.mode
    ('off', 'notify' or 'auto'; anything else counts as 'notify')."""
    if os.environ.get("CI") or os.environ.get("SPECLOOP_DISABLED") == "1":
        return "off"
    update = config.get("update")
    mode = update.get("mode") if isinstance(update, dict) else None
    return mode if mode in UPDATE_MODES else "notify"


def _read_version_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except (OSError, ValueError):
        return None


def available_version(root, source, update_state):
    """The highest of the clone's VERSION and the last recorded remote version, if it is newer
    than the installed VERSION and newer than a skipped version; None otherwise."""
    installed = parse_version(_read_version_file(_path(root, "VERSION")))
    if installed is None:
        return None
    floor = installed
    skipped = parse_version((update_state or {}).get("skipped"))
    if skipped is not None and skipped > floor:
        floor = skipped
    candidates = [(update_state or {}).get("remote")]
    if source and source.get("path"):
        candidates.append(_read_version_file(os.path.join(source["path"], "VERSION")))
    best = None
    for text in candidates:
        version = parse_version(text)
        if version is not None and version > floor and (best is None or version > best):
            best = version
    return "%d.%d.%d" % best if best else None


def display_url(url):
    """Shorten a remote URL for display: drop the scheme, credentials, the 'user@host:' form
    and a trailing '.git', e.g. 'git@github.com:a/b.git' -> 'github.com/a/b'."""
    text = (url or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
        host, sep, rest = text.partition("/")
        text = host.rsplit("@", 1)[-1] + sep + rest
    else:
        scp = re.match(r"^[^/@]+@([^/:]+):(.*)$", text)
        if scp:
            text = scp.group(1) + "/" + scp.group(2)
    text = text.rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    return text


# --- Background update check ----------------------------------------------------------------

GIT = "git"  # The git executable used by the update checker; tests point it elsewhere.
UPDATE_LOCK = "update.lock"
DEFAULT_UPDATE_TIMEOUT = 20
DEFAULT_UPDATE_INTERVAL = 24
REINSTALL_HINT = "reinstall"  # announced.version for the old-install hint, which names no version.


def update_timeout(config):
    """update.timeoutSec as a positive number; the default when it is missing or invalid."""
    update = config.get("update") if isinstance(config, dict) else None
    value = update.get("timeoutSec") if isinstance(update, dict) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_UPDATE_TIMEOUT


def update_git(path, timeout, *args):
    """Run `git -C <path> <args>` for the update checker with a timeout.
    Return (ok, output, error): output is stripped stdout, error a short message on failure."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        proc = run_limited([GIT, "-C", path] + list(args), timeout, env=env)
    except OSError as e:
        return False, "", "git could not be run: %s" % e
    if proc.timed_out:
        return False, "", "git %s timed out after %ss%s" % (args[0], timeout, leftovers_note(proc))
    output = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        message = "git %s failed" % args[0]
        return False, output, message + (": " + detail[-1] if detail else "")
    return True, output, None


def _run_update_check(root, config):
    """Fetch the recorded source's upstream and record the result in update.json. Only the keys
    the check owns are written, into the file as it is after the network calls."""
    timeout = update_timeout(config)
    result = dict(checkedAt=now(), installed=_read_version_file(_path(root, "VERSION")), clone=None)
    source = read_manifest_source(root)
    error = None
    if source is None:
        error = "no source recorded in manifest.json; reinstall with install.py to enable update checks"
    elif source.get("checkable") is False:
        error = "update checks unavailable: %s" % (source.get("reason") or "source is not checkable")
    elif not all(source.get(key) and isinstance(source.get(key), str) for key in ("path", "remote", "branch")):
        error = "the recorded source has no path, remote or branch"
    elif not os.path.isdir(source["path"]):
        error = "clone not found: %s" % source["path"]
    if error is None:
        path, ref = source["path"], "%s/%s" % (source["remote"], source["branch"])
        result["clone"] = _read_version_file(os.path.join(path, "VERSION"))
        ok, _, error = update_git(path, timeout, "fetch", "--quiet", source["remote"], source["branch"])
        if ok:
            ok, remote_version, error = update_git(path, timeout, "show", ref + ":VERSION")
        if ok:
            ok, remote_commit, error = update_git(path, timeout, "rev-parse", ref)
        if ok and parse_version(remote_version) is None:
            error = "remote VERSION is not a MAJOR.MINOR.PATCH version: %r" % remote_version[:40]
        elif ok:
            result.update(remote=remote_version, remoteCommit=remote_commit)
    result["error"] = error
    merge_update_state(root, **result)


def run_update_check_locked(root, config):
    """Run the network check under update.lock. Return False, doing nothing, when a fresh lock
    shows that another check is running; True after the check ran."""
    os.makedirs(_path(root), exist_ok=True)
    try:
        with FileLock(_path(root, UPDATE_LOCK), 2 * update_timeout(config), wait=0):
            _run_update_check(root, config)
    except LockBusy:
        return False
    return True


def cmd_update_check(root):
    """engine.py update-check: the network check, meant to run detached. Never raises, prints nothing.
    A lock younger than 2 x timeoutSec belongs to a running check: exit at once."""
    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        try:
            try:
                config = load_config(root)
            except Exception:
                config = {}
            run_update_check_locked(root, config)
        except Exception:
            pass


def spawn_update_check(root):
    """Start `engine.py update-check` for root as a detached process. Return True when started."""
    try:
        kwargs: Any = {}
        if os.name == "nt":
            kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                                       | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "update-check"], cwd=root,
                         env=dict(os.environ, CLAUDE_PROJECT_DIR=root), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True, **kwargs)
        return True
    except Exception as e:
        print("[specloop] could not start the update check: %s" % e, file=sys.stderr)
        return False


def is_busy(state):
    """True while a workflow must not be disturbed: a state exists and its status is not done."""
    return bool(state) and state.get("status") != DONE


def update_interval(config):
    """update.intervalHours as a non-negative number; the default when it is missing or invalid."""
    update = config.get("update") if isinstance(config, dict) else None
    value = update.get("intervalHours") if isinstance(update, dict) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return value
    return DEFAULT_UPDATE_INTERVAL


def interval_elapsed(stamp, hours):
    """False only when the ISO time `stamp` lies less than `hours` in the past. A missing or
    invalid time counts as elapsed, and so does one in the future (a clock that moved back)."""
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return True
    return not 0 <= age < hours * 3600


def _announce_once(root, config, version):
    """Record in update.json that `version` is being announced. Return False, recording nothing,
    when the same version was already announced within intervalHours. Reads update.json afresh,
    so a key written by another process since the caller's read stays."""
    announced = load_update_state(root).get("announced")
    if (isinstance(announced, dict) and announced.get("version") == version
            and not interval_elapsed(announced.get("at"), update_interval(config))):
        return False
    merge_update_state(root, announced={"version": version, "at": now()})
    return True


def update_notice_text(root, config, source, version):
    """The message that tells the user `version` is available from `source`."""
    origin = " ".join(part for part in (display_url(source.get("url")) or source.get("path"),
                                        source.get("branch")) if part)
    update = cmd_name(config, "update")
    return ("[specloop] %s is available (installed %s, from %s). Run %s to update, %s skip to skip this "
            "version, or %s never to turn checks off." % (
                version, _read_version_file(_path(root, "VERSION")), origin, update, update, update))


def auto_update_notice(root, config, source, version):
    """The auto mode of update_notice, called only at a safe point (the workflow is idle) for a
    newer, not skipped `version`. Apply the update and return a one-line message saying what
    changed. A major update is never applied: it gets the notify notice plus the reason. When
    applying is refused or fails, the notify notice plus 'auto-update skipped: <reason>'. A
    notice is shown once per intervalHours; applying is tried at every safe point."""
    installed = _read_version_file(_path(root, "VERSION"))
    if is_major_update(installed, version):
        if not _announce_once(root, config, version):
            return None
        return "%s %s -> %s is a major update; run %s to apply it." % (
            update_notice_text(root, config, source, version), installed, version, cmd_name(config, "update"))
    try:
        ok, message = apply_update(root, config)
    except Exception as e:
        print("[specloop] auto-update error: %s" % e, file=sys.stderr)
        ok, message = False, "unexpected error: %s" % e
    if ok:
        new_version = _read_version_file(_path(root, "VERSION")) or version
        return ("[specloop] Auto-updated %s -> %s. Start a new Claude Code session to load the new commands "
                "and hooks." % (installed or "unknown", new_version))
    if not _announce_once(root, config, version):
        return None
    reason = " ".join(message.split())
    for prefix in ("[specloop]", "Not updated:"):
        if reason.startswith(prefix):
            reason = reason[len(prefix):].lstrip()
    return "%s auto-update skipped: %s" % (update_notice_text(root, config, source, version), reason)


def update_notice(root, config, state, spawn=True):
    """The notice side of the update checker: start the background check when it is due (only
    with `spawn`; SessionStart is the one place that does) and return the notice to show, or
    None. Errors of past checks are never part of a notice."""
    if update_mode(config) == "off" or not os.path.isfile(_path(root, "manifest.json")):
        return None
    source = read_manifest_source(root)
    data = load_update_state(root)
    if source is None:
        if is_busy(state) or not _announce_once(root, config, REINSTALL_HINT):
            return None
        return ("[specloop] Update checks are not enabled for this install. Reinstall once with "
                "install.py <project> from your specloop clone to enable them.")
    if source.get("checkable") is False:
        return None
    notice = None
    version = available_version(root, source, data)
    if version and not is_busy(state):
        if update_mode(config) == "auto":
            notice = auto_update_notice(root, config, source, version)
        elif _announce_once(root, config, version):
            notice = update_notice_text(root, config, source, version)
    # Spawned last: the check keeps what it reads from update.json, so it must see the announcement.
    if spawn and interval_elapsed(data.get("checkedAt"), update_interval(config)):
        spawn_update_check(root)
    return notice


def safe_update_notice(root, state, spawn=True):
    """update_notice for a hook: an exception is logged to stderr and gives no notice."""
    try:
        config = load_config(root)
        return update_notice(root, config, state) if spawn else update_notice(root, config, state, spawn=False)
    except Exception as e:
        print("[specloop] update check error: %s" % e, file=sys.stderr)
        return None


def add_completion_notice(root, output):
    """Append the update notice to the completion message of a Stop hook that finished the workflow.

    The state is read after it was saved as done, so the workflow counts as idle. This never starts
    a check. Any failure leaves `output` unchanged."""
    try:
        if not isinstance(output, dict) or "decision" in output or not output.get("systemMessage"):
            return output
        state = load_state(root)
        if not state or state.get("status") != DONE:
            return output
        notice = safe_update_notice(root, state, spawn=False)
        if not notice:
            return output
        return dict(output, systemMessage=output["systemMessage"] + "\n\n" + notice)
    except Exception as e:
        print("[specloop] update notice error: %s" % e, file=sys.stderr)
        return output


def _kit_file(root, name, custom=None):
    """Path of <custom>, overrides/<name>.md or phases/<name>.md, whichever exists first; None if none does."""
    names = [custom] if custom else []
    names += [os.path.join("overrides", name + ".md"), os.path.join("phases", name + ".md")]
    for candidate in names:
        path = candidate if os.path.isabs(candidate) else _path(root, candidate)
        if os.path.exists(path):
            return path
    return None


def _read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def instruction_file(root, phase, phase_config, step):
    """Path of a phase's instructions; a step phase prefers step-<phase>."""
    custom = phase_config.get("instructions")
    return (_kit_file(root, "step-" + phase, custom) if step else None) or _kit_file(root, phase, custom)


def _render(text, state, **extra):
    """Fill {spec}, {run_dir}, {attempt_dir}, the `extra` values and, while a step is active, the step placeholders,
    in a single pass."""
    values = dict(step_values(state), spec=state.get("spec", ""), run_dir=_rel("run"),
                  attempt_dir=_rel("run", ATTEMPTS_DIR, attempt_key(state)), **extra)
    return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), text)


def verdict_check(config, state):
    """The current phase's check when it is a verdict, else None."""
    check = phase_graph(config, state).get(state.get("phase"), {}).get("check") or {}
    return check if check.get("type") == "verdict" else None


def review_file(config, state):
    """Where a review goes: the current phase's check.path, else the default in the attempt's directory."""
    check = verdict_check(config, state)
    return check_path(check, state) if check else _rel("run", ATTEMPTS_DIR, attempt_key(state), REVIEW_FILE)


def render_phase(text, config, state):
    """_render for an instruction file, which may also use {review_file} and {quality_gates}. A {quality_gates}
    that renders as nothing takes its line and the blank line after it along, so no gap is left."""
    gates = quality_gates_text(config, state)
    if not gates:
        text = re.sub(r"^\{quality_gates\}[ \t]*\r?\n(?:[ \t]*\r?\n)?", "", text, flags=re.MULTILINE)
    return _render(text, state, review_file=review_file(config, state), quality_gates=gates)


def phase_instructions(root, config, state):
    phase = state["phase"]
    if phase == DONE:
        return "The workflow is complete."
    path = instruction_file(root, phase, phase_graph(config, state).get(phase, {}), in_step(state))
    text = _read_text(path) if path else "(no instructions file for phase '%s')" % phase
    return render_phase(text, config, state)


def is_delegated(config, state):
    return state["phase"] != DONE and bool(phase_graph(config, state).get(state["phase"], {}).get("delegate"))


def phase_brief(root, config, state):
    """Self-contained brief for a subagent: the phase instructions plus the files it must read."""
    files = [state.get("spec", "")]
    names = sorted(os.listdir(run_dir(root))) if os.path.isdir(run_dir(root)) else []
    if "plan.md" in names:
        files.append(_rel("run", "plan.md"))
    if is_feature(state) and "steps.json" in names:
        files.append(_rel("run", "steps.json"))
    if is_feature(state) and os.path.exists(replan_path(root, state)):
        files.append(_rel("run", ATTEMPTS_DIR, attempt_key(state), REPLAN_FILE))
    if QUALITY_REPORT in names:
        files.append(_rel("run", QUALITY_REPORT))
    files += [_rel("run", n) for n in names if n.startswith("review") and n.endswith(".md")]
    files += attempt_reviews(root, config, state)
    if FAILURE_FILE in names:
        files.append(_rel("run", FAILURE_FILE))
    return "%s\n\n## Files to read\n\nRead these files from disk first (paths are relative to the project root):\n\n%s" % (
        phase_instructions(root, config, state).rstrip("\n"), "\n".join("- `%s`" % f for f in files))


def attempt_dirs(root):
    """(step part, attempt number, directory name) of every attempt directory, in attempt order."""
    base = os.path.join(run_dir(root), ATTEMPTS_DIR)
    found = [(m.group(1), int(m.group(2)), m.group(0)) for m in (
        re.match(r"(.+)-(\d+)$", n) for n in (sorted(os.listdir(base)) if os.path.isdir(base) else [])) if m]
    return sorted(found, key=lambda entry: entry[1])


def open_attempt(config, state):
    """Key of the attempt that can still receive a review, or None outside a running verdict phase."""
    return attempt_key(state) if verdict_check(config, state) and state.get("status") != "done" else None


def attempt_reviews(root, config, state):
    """Project-relative paths of the current step's (or single-mode run's) reviews that count, oldest first: the
    ones a gate used, plus the open attempt's file. A late review is for the user, not for the implementer."""
    current, open_key = attempt_key(state).rsplit("-", 1)[0], open_attempt(config, state)
    found = []
    for step, _, name in attempt_dirs(root):
        directory = os.path.join(run_dir(root), ATTEMPTS_DIR, name)
        path = os.path.join(directory, REVIEW_FILE)
        if step == current and os.path.exists(path) and (
                name == open_key or is_sealed_copy(path, os.path.join(directory, SEAL_FILE))):
            found.append(_rel("run", ATTEMPTS_DIR, name, REVIEW_FILE))
    return found


def phase_prompt(root, config, state):
    """Phase instructions, wrapped in the orchestration preamble when the phase is delegated."""
    if not is_delegated(config, state):
        return phase_instructions(root, config, state)
    brief = phase_brief(root, config, state)
    path = _kit_file(root, "delegate")
    if not path:
        return brief
    text = render_phase(_read_text(path), config, state).replace("{subagent}", phase_subagent(config, state))
    sentence = agent_settings_sentence(config, state)
    if not sentence:  # no gap is left: a placeholder alone on its line goes with the line, else with its space
        text = re.sub(r"^\{agent_settings\}[ \t]*\r?\n(?:[ \t]*\r?\n)?", "", text, flags=re.MULTILINE)
        text = re.sub(r"[ \t]*\{agent_settings\}", "", text)
    return text.replace("{agent_settings}", sentence).replace("{brief}", brief)


def failure_path(root):
    return os.path.join(run_dir(root), FAILURE_FILE)


def write_failure(root, text):
    os.makedirs(run_dir(root), exist_ok=True)
    with open(failure_path(root), "w", encoding="utf-8") as f:
        f.write(text)


def clear_failure(root):
    if os.path.exists(failure_path(root)):
        os.remove(failure_path(root))


def agent_label(config, state):
    """The phase's subagent settings and the run tier for the header, such as " (haiku, effort high, tier light)";
    "" when neither applies."""
    settings = effective_agent(config, state)
    parts = ([settings["model"]] if "model" in settings else []) + (
        ["effort " + settings["effort"]] if "effort" in settings else [])
    tier = run_tier(config, state)
    return " (%s)" % ", ".join(parts + (["tier " + tier] if tier else [])) if parts or tier else ""


def agent_settings_sentence(config, state):
    """One sentence naming the Agent tool arguments the phase's subagent needs; "" when there are none."""
    settings = effective_agent(config, state)
    args = ["`%s: \"%s\"`" % (k, settings[k]) for k in ("model", "effort") if k in settings]
    return "Pass %s to the Agent tool." % " and ".join(args) if args else ""


def header(state, config):
    label = agent_label(config, state)
    if not is_feature(state):
        return "[specloop] phase=%s%s, iteration %d, spec=%s" % (
            state["phase"], label, state.get("iter", 0), state.get("spec", "?"))
    index, step = current_step(state) if in_step(state) else (None, None)
    where = ('feature step %d/%d "%s"' % (index + 1, len(state["approvedSteps"]["steps"]), step["title"])
             if index is not None and step is not None else "feature planning")
    return "[specloop] %s, phase=%s%s, iteration %d, branch=%s" % (
        where, state["phase"], label, state.get("iter", 0), state.get("branch") or "-")


def relative_to_project(root, path):
    if not path:
        return None
    full = path if os.path.isabs(path) else os.path.join(root, path)
    try:
        rel = os.path.relpath(os.path.normcase(os.path.abspath(full)), os.path.normcase(os.path.abspath(root)))
    except ValueError:
        return None
    rel = rel.replace("\\", "/")
    return None if rel.startswith("../") or rel == ".." else rel


def resolve_shell(config):
    shell = config.get("shell", "bash")
    if os.name == "nt" and shell == "bash":
        # Prefer Git Bash over the WSL launcher in System32.
        git = shutil.which("git")
        if git:
            candidate = os.path.join(os.path.dirname(os.path.dirname(git)), "bin", "bash.exe")
            if os.path.exists(candidate):
                return candidate
    return shutil.which(shell) or shutil.which("sh") or shell


def tail(text, limit):
    return text if len(text) <= limit else "...(truncated)...\n" + text[-limit:]


def head(text, limit):
    return text if len(text) <= limit else text[:limit] + "\n...(truncated)"


# --- steps file ------------------------------------------------------------------

def _step_id(step):
    value = step.get("id") if isinstance(step, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _step_label(index, step):
    step_id = _step_id(step)
    return "steps[%d] (id %d)" % (index, step_id) if step_id is not None else "steps[%d]" % index


def _non_empty_string(value):
    return isinstance(value, str) and value.strip() != ""


def validate_steps(data):
    """Validate a parsed steps.json. Return a list of error strings; empty means valid."""
    if not isinstance(data, dict):
        return ["the top level must be an object with 'feature' and 'steps'"]
    errors = []
    if not _non_empty_string(data.get("feature")):
        errors.append("feature must be a non-empty string")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("steps must be a non-empty list")
        return errors
    seen = set()
    for index, step in enumerate(steps):
        label = _step_label(index, step)
        if not isinstance(step, dict):
            errors.append("%s: must be an object" % label)
            continue
        step_id = _step_id(step)
        if step_id is None:
            errors.append("%s: id must be a positive integer" % label)
        elif step_id in seen:
            errors.append("%s: id %d is not unique" % (label, step_id))
        else:
            seen.add(step_id)
        title: Any = step.get("title")
        if not _non_empty_string(title):
            errors.append("%s: title must be a non-empty string" % label)
        elif len(title) > MAX_TITLE_LENGTH:
            errors.append("%s: title must be at most %d characters (has %d)" % (label, MAX_TITLE_LENGTH, len(title)))
        if not _non_empty_string(step.get("description")):
            errors.append("%s: description must be a non-empty string" % label)
        acceptance = step.get("acceptance")
        if not isinstance(acceptance, list) or not acceptance or not all(_non_empty_string(a) for a in acceptance):
            errors.append("%s: acceptance must be a non-empty list of non-empty strings" % label)
        if step.get("status") not in STEP_STATUSES:
            errors.append("%s: status must be one of %s" % (label, ", ".join(STEP_STATUSES)))
        if "type" in step and step["type"] not in COMMIT_TYPES:
            errors.append("%s: type must be one of %s" % (label, ", ".join(COMMIT_TYPES)))
        if "files" in step and not (isinstance(step["files"], list) and all(isinstance(f, str) for f in step["files"])):
            errors.append("%s: files must be a list of strings" % label)
        if step.get("commit") is not None and not isinstance(step["commit"], str):
            errors.append("%s: commit must be a string or null" % label)
    return errors


def check_steps_immutable(previous, current):
    """Compare steps.json with a previously approved copy. Return errors for changes Claude may not make:
    done/empty steps changed, removed or reordered; status or commit changed; new steps not pending."""
    def by_id(data):
        steps = data.get("steps") if isinstance(data, dict) else None
        return [(i, s) for i, s in enumerate(steps or []) if _step_id(s) is not None]

    old = {_step_id(s): s for _, s in by_id(previous)}
    new_steps = by_id(current)
    new_ids = {_step_id(s) for _, s in new_steps}
    errors = []
    for step_id, step in old.items():
        if step.get("status") in LOCKED_STATUSES and step_id not in new_ids:
            errors.append("step id %d is %s and was removed" % (step_id, step["status"]))
    for index, step in new_steps:
        label = _step_label(index, step)
        before = old.get(_step_id(step))
        if before is None:
            if step.get("status") != "pending":
                errors.append("%s: status of a new step must be pending" % label)
            if step.get("commit") is not None:
                errors.append("%s: commit of a new step must be null (the engine sets it)" % label)
            continue
        if before.get("status") in LOCKED_STATUSES and step != before:
            errors.append("%s: step is %s and must not be changed" % (label, before["status"]))
            continue
        if step.get("status") != before.get("status"):
            errors.append("%s: status is set by the engine and must stay %s" % (label, before.get("status")))
        if step.get("commit") != before.get("commit"):
            errors.append("%s: commit is set by the engine and must not be changed" % label)
    locked_before = [i for i, s in old.items() if s.get("status") in LOCKED_STATUSES and i in new_ids]
    locked_now = [_step_id(s) for _, s in new_steps if _step_id(s) in locked_before]
    if locked_now != locked_before:
        errors.append("done/empty steps were reordered: expected ids %s in that order" % locked_before)
    return errors


# --- checks --------------------------------------------------------------------

def check_path(check, state):
    """The check's project-relative path, with placeholders such as {attempt_dir} filled in."""
    return _render(check["path"], state)


def verdict_line(line):
    """Reduce a review line (or a configured marker) to its bare text: "- `VERDICT: APPROVE`." -> "VERDICT: APPROVE"."""
    text = VERDICT_PREFIX.sub("", line.strip()).strip(VERDICT_WRAP)
    if text.endswith("."):
        text = text[:-1].strip(VERDICT_WRAP)
    return text


def quote_depth(line):
    """Number of blockquote markers that start the line."""
    match = QUOTE_PREFIX.match(line)
    return match.group().count(">") if match else 0


def code_fence(line):
    """Return (run, quote depth) when the line opens a fenced code block, else None (CommonMark: a backtick
    fence may not have a backtick in its info string, that is inline code)."""
    match = CODE_FENCE.match(line)
    if not match or (match.group(2)[0] == "`" and "`" in match.group(3)):
        return None
    return match.group(2), match.group(1).count(">")


def find_verdict(text, check):
    """Return 'pass', 'reject', 'unclosed' or None from the verdict lines of a review.

    A verdict line is a whole line whose bare text (see verdict_line) equals check["approve"] or the
    optional check["reject"]. Lines inside fenced code blocks, indented code and blockquotes are not verdict
    lines, so a marker quoted in a sentence, an example or a quotation never counts. The last verdict line
    wins, so a reviewer who changes their mind is read correctly. A fence still open at the end hides the rest
    of the file: 'unclosed'."""
    approve, reject, bare = verdict_line(check["approve"]), verdict_line(check.get("reject") or ""), verdict_line
    if not approve or approve == reject or (check.get("reject") and not reject):
        # Markers that are nothing but decoration: compare them as written.
        approve, reject, bare = check["approve"].strip(), (check.get("reject") or "").strip(), str.strip
    verdict, fence = None, None  # fence: (run, quote depth) of the open block
    for line in LINE_BREAK.split(text):  # not str.splitlines: Markdown breaks lines only on \n and \r
        if fence and quote_depth(line) < fence[1]:
            fence = None  # the blockquote that held the block ended, and the block with it
        if fence:  # only a bare run of the same character, at least as long and as deeply quoted, closes it
            close = FENCE_CLOSE.match(line)
            if (close and close.group(1).count(">") == fence[1] and close.group(2)[0] == fence[0][0]
                    and len(close.group(2)) >= len(fence[0])):
                fence = None
            continue
        if INDENTED_CODE.match(line):
            continue
        fence = code_fence(line)
        if fence:
            continue
        line = bare(line)
        if line == approve:
            verdict = "pass"
        elif reject and line == reject:
            verdict = "reject"
    return "unclosed" if fence else verdict


def check_phase(root, config, phase_config, state):
    """Run the check of one phase (its config dict from the phase graph).

    Return (result, details, full) where result is 'pass', 'fail' or 'reject', details is truncated
    to maxOutputChars for messages, and full is the untruncated text for run/last-failure.md."""
    check = phase_config.get("check")
    if not check:
        return "pass", "no check configured", ""
    kind = check["type"]
    limit = config.get("maxOutputChars", 4000)
    if kind == "command":
        rel = None
    else:
        rel = check_path(check, state)
        path = os.path.join(root, rel)
    if kind == "file":
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return "pass", "%s exists" % rel, ""
        return _same("fail", "Required file %s is missing or empty." % rel)
    if kind == "command":
        try:
            proc = run_limited([resolve_shell(config), "-c", check["command"]],
                               config.get("checkTimeoutSec", 900), cwd=root, merge_stderr=True)
        except OSError as e:
            return _same("fail", "Check command could not be run: %s" % e)
        if proc.timed_out:
            return _same("fail", "Check command timed out%s: %s" % (leftovers_note(proc), check["command"]))
        output = proc.stdout.decode("utf-8", errors="replace")
        if proc.returncode == 0:
            return "pass", "`%s` succeeded" % check["command"], ""
        summary = "`%s` exited with %d:\n" % (check["command"], proc.returncode)
        return "fail", summary + tail(output, limit), summary + output
    if kind == "verdict":
        if not os.path.exists(path):
            return _same("fail", "Review file %s is missing." % rel)
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
        verdict = find_verdict(text, check)
        if verdict == "pass":
            return "pass", "review approved", ""
        if verdict == "reject":
            return "reject", tail(text, limit), text
        if verdict == "unclosed":
            return _same("fail", "%s has a fenced code block that is never closed, so no verdict line counts. "
                         "Close it (a snippet that contains ``` goes inside a ```` fence)." % rel)
        markers = " or ".join("'%s'" % m for m in (check["approve"], check.get("reject")) if m)
        return _same("fail", "%s must contain a verdict line: exactly %s on a line of its own." % (rel, markers))
    if kind == "steps":
        if not os.path.exists(path):
            return _same("fail", "Steps file %s is missing." % rel)
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError as e:
            return _same("fail", "Steps file %s is not valid JSON: %s" % (rel, e))
        errors = validate_steps(data)
        if not errors and check.get("requireAllPending"):
            errors = ["%s: status must be pending, not %s" % (_step_label(i, s), s["status"])
                      for i, s in enumerate(data["steps"]) if s["status"] != "pending"]
        if errors:
            full = "Steps file %s is invalid:\n%s" % (rel, "\n".join(errors))
            return "fail", head(full, limit), full
        return "pass", "%s is valid" % rel, ""
    return _same("fail", "Unknown check type '%s'." % kind)


def _same(result, details):
    return result, details, details


def size_limit(config, key):
    """Return a largeSpecWarning limit, or None when the block or the key is disabled or not an integer."""
    limits = config.get("largeSpecWarning")
    value = limits.get(key) if isinstance(limits, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def spec_size_warning(root, config, spec):
    """Return a warning when the spec is too big for single mode, else None."""
    max_lines, max_words = size_limit(config, "maxLines"), size_limit(config, "maxWords")
    if max_lines is None and max_words is None:
        return None
    try:
        with open(os.path.join(root, spec), encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    lines, words = len(text.splitlines()), len(text.split())
    if not ((max_lines is not None and lines > max_lines) or (max_words is not None and words > max_words)):
        return None
    limits = " / ".join(s for s in (
        "%d lines" % max_lines if max_lines is not None else None,
        "%d words" % max_words if max_words is not None else None) if s)
    return ("Warning: the spec has %d lines and %d words, above the single-mode limit of %s. "
            "It may be too big for one plan -> implement -> review cycle; "
            "consider %s for multi-commit features." % (lines, words, limits, cmd_name(config, "feature")))


def stale_override_warning(root, config, state):
    """Overrides are never updated, so one can still send a review or a replan to run/, where the gate does not
    look. Return a warning naming each such project file that this run uses, else None."""
    if is_feature(state):
        graphs: tuple = ((config["feature"]["planPhases"], False), (config["feature"]["stepPhases"], True))
    else:
        graphs = ((config["phases"], False),)
    files = [(instruction_file(root, phase, phase_config, step), phase_config)
             for graph, step in graphs for phase, phase_config in graph.items()]
    files.append((_kit_file(root, "delegate"), {}))
    found: dict = {}
    for path, phase_config in files:
        if not path or os.path.dirname(path) == _path(root, "phases"):
            continue
        text, check = _read_text(path), phase_config.get("check") or {}
        allowed = "{run_dir}/" + REVIEW_FILE if "path" in check and check_path(check, state) == _rel(
            "run", REVIEW_FILE) else None  # a fixed check.path at the old place is what the gate reads
        found.setdefault(path, set()).update(s for s in STALE_PATHS if s in text and s != allowed)
    lines = ["[specloop] Warning: %s still uses %s, where the gate no longer looks. Use {review_file} for a review "
             "and {attempt_dir}/replan.md for a replan request." % (
                 relative_to_project(root, path) or path, " and ".join(sorted(strings)))
             for path, strings in sorted(found.items()) if strings]
    return "\n".join(lines) or None


def missing_agent_note(root, config, state):
    """Note naming each subagent of a delegated phase of this run whose file is in neither .claude/agents/ of the
    project nor of the home directory. general-purpose is built in. Return the note, else None. Never raises."""
    try:
        if is_feature(state):
            graphs = [config["feature"]["planPhases"], config["feature"]["stepPhases"]]
        else:
            graphs = [config["phases"]]
        home = os.path.expanduser("~")
        missing: dict = {}
        for graph in graphs:
            for phase, phase_config in graph.items():
                if not isinstance(phase_config, dict) or not phase_config.get("delegate"):
                    continue
                name = phase_config.get("subagent")
                if not isinstance(name, str) or not name or name == DEFAULT_SUBAGENT:
                    continue
                if any(os.path.isfile(os.path.join(base, ".claude", "agents", name + ".md")) for base in (root, home)):
                    continue
                missing.setdefault(name, [])
                if phase not in missing[name]:
                    missing[name].append(phase)
        if not missing:
            return None
        parts = ["%s (phase %s)" % (name, ", ".join("'%s'" % p for p in phases)) for name, phases in missing.items()]
        return ("[specloop] Note: no agent file for %s in .claude/agents/ or ~/.claude/agents/. The Agent tool will "
                "fail for %s until the installer runs again." % ("; ".join(parts), "it" if len(parts) == 1 else "them"))
    except Exception:
        return None


def count_plan_items(root):
    try:
        with open(os.path.join(run_dir(root), "plan.md"), encoding="utf-8", errors="replace") as f:
            return len(CHECKLIST_ITEM.findall(f.read()))
    except OSError:
        return 0


def plan_size_warning(root, config):
    """Return a warning when run/plan.md has too many checklist items for single mode, else None."""
    limit = size_limit(config, "maxPlanItems")
    items = count_plan_items(root)
    if limit is None or items <= limit:
        return None
    return ("Warning: the plan has %d checklist items, above the single-mode limit of %d. The run continues. To "
            "split the work into commits instead, run %s, %s and then %s." % (
                items, limit, cmd_name(config, "pause"), cmd_name(config, "reset"), cmd_name(config, "feature")))


def fixed_review_path(root, config, state):
    """Path of the current phase's verdict file when the project set one outside the attempt directories."""
    check = verdict_check(config, state)
    if check and "{attempt_dir}" not in check["path"]:
        return os.path.join(root, check_path(check, state))
    return None


def archive_review(root, config, state):
    """A review at a fixed path has to move, or it would count again. One in an attempt directory stays there."""
    src = fixed_review_path(root, config, state)
    if src and os.path.exists(src):
        base, ext = os.path.splitext(src)
        os.replace(src, "%s-%d%s" % (base, state.get("iter", 0), ext))


def new_attempt(root, config, state):
    """Open the next attempt. Results for earlier ones no longer count, so a late reviewer changes nothing."""
    state["attempt"] = state.get("attempt", 0) + 1
    os.makedirs(attempt_path(root, state), exist_ok=True)
    src = fixed_review_path(root, config, state)
    if src and os.path.exists(src):
        # The review a gate already used goes back to its own attempt, so that it is not reported as late.
        sealed = sealed_attempt(root, src)
        os.replace(src, os.path.join(sealed, REVIEW_FILE) if sealed
                   else os.path.join(attempt_path(root, state), LATE_REVIEW_FILE))


def enter_phase(root, config, state, phase):
    """Make `phase` current. Entering a phase with a verdict check starts a new attempt."""
    state["phase"] = phase
    if verdict_check(config, state):
        new_attempt(root, config, state)
    else:
        os.makedirs(attempt_path(root, state), exist_ok=True)


def seal_attempt(root, config, state):
    """Remember the review that was just used, so that /status can tell a later rewrite from it."""
    path = fixed_review_path(root, config, state) or os.path.join(attempt_path(root, state), REVIEW_FILE)
    if os.path.exists(path):
        os.makedirs(attempt_path(root, state), exist_ok=True)
        info = os.stat(path)
        atomic_write(os.path.join(attempt_path(root, state), SEAL_FILE),
                     json.dumps({"size": info.st_size, "mtime": info.st_mtime_ns}))


def is_sealed_copy(path, seal_path):
    try:
        with open(seal_path, encoding="utf-8") as f:
            seal = json.load(f)
        info = os.stat(path)
    except (OSError, ValueError):
        return False
    return seal == {"size": info.st_size, "mtime": info.st_mtime_ns}


def sealed_attempt(root, path):
    """Directory of the attempt whose seal matches the file at `path`, or None."""
    for _, _, name in reversed(attempt_dirs(root)):
        directory = os.path.join(run_dir(root), ATTEMPTS_DIR, name)
        if is_sealed_copy(path, os.path.join(directory, SEAL_FILE)):
            return directory
    return None


def late_reviews(root, config, state):
    """One line per review that arrived in a closed attempt. It never affects the workflow, but the user decides."""
    open_key = open_attempt(config, state)
    lines = []
    for step, attempt, name in attempt_dirs(root):
        directory = os.path.join(run_dir(root), ATTEMPTS_DIR, name)
        seal = os.path.join(directory, SEAL_FILE)
        for file_name in (REVIEW_FILE, LATE_REVIEW_FILE):
            path = os.path.join(directory, file_name)
            if (not os.path.exists(path) or (name == open_key and file_name == REVIEW_FILE and not os.path.exists(seal))
                    or is_sealed_copy(path, seal)):
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                verdict = re.search(r"VERDICT:\s*(\S+)", f.read())
            lines.append("late review %s(attempt %d): %s, %s" % (
                "" if step == "single" else "for step %s " % step, attempt,
                verdict.group(1) if verdict else "no verdict", _rel("run", ATTEMPTS_DIR, name, file_name)))
    return lines


# --- quality gates ---------------------------------------------------------------

GATE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
QUALITY_KEYS = ("timeoutSec", "failFast", "legacy", "gates", "mode", "github")
GATE_KEYS = ("command", "phases", "steps", "level", "timeoutSec", "hint", "passExitCodes", "metric", "legacy",
             "changedGlob", "protect", "forbid", "runOn", "github")
QUALITY_GITHUB_KEYS = ("allowPush", "remote", "branchPrefix", "workflow", "startTimeoutSec", "pollSec",
                       "onUnavailable")
GATE_GITHUB_KEYS = ("workflow", "jobs", "logFrom")
GH = ["gh"]  # The GitHub CLI command of GitHub gates; tests point it elsewhere.
# The `quality.github` block of defaults.json. The fingerprint leaves out the keys that still hold these values.
GITHUB_DEFAULTS = {"allowPush": False, "remote": "origin", "branchPrefix": "specloop-ci/", "startTimeoutSec": 300,
                   "pollSec": 15, "onUnavailable": "pause"}
QUALITY_MODES = ("local", "mixed", "github")
GATE_PLACES = ("local", "github")
UNAVAILABLE_ACTIONS = ("pause", "local")
METRIC_KEYS = ("pattern", "json", "file", "min", "max")
FORBID_KEYS = ("pattern", "glob", "message")
GATE_STEPS = ("each", "last")
GATE_LEVELS = ("block", "warn")
LEGACY_MODES = ("baseline", "ratchet")
BRANCH_MODES = ("create", "current")
# Shell conventions for "not executable" and "not found": a gate exiting so is broken, never passed.
SHELL_EXIT_REASONS = {126: "command not executable (exit 126)", 127: "command not found (exit 127)"}
SHELL_EXIT_CODES = tuple(sorted(SHELL_EXIT_REASONS))
CHANGED_FILES_PLACEHOLDERS = ("{changed_files}", "{changed_files_file}")
MAX_CHANGED_FILES_CHARS = 8000
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
DEFAULT_GATE_PHASES = ["implement"]


def quality_block(config):
    block = (config or {}).get("quality") if isinstance(config, dict) else None
    return block if isinstance(block, dict) else {}


def quality_gates(config):
    """The merged gates in declared order. A gate set to null (for example in config.local.json) is removed."""
    gates = quality_block(config).get("gates")
    if not isinstance(gates, dict):
        return collections.OrderedDict()
    return collections.OrderedDict((name, gate) for name, gate in gates.items() if gate is not None)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _string_list(value):
    return isinstance(value, list) and all(_non_empty_string(item) for item in value)


def _regex_error(pattern):
    """None when `pattern` compiles, else the reason."""
    try:
        re.compile(pattern)
    except Exception as e:  # re.error, but also RecursionError or OverflowError on hostile input
        return str(e) or e.__class__.__name__
    return None


def _phase_definitions(config):
    """(where, name, definition) for every phase a gate may name: `phases` and `feature.stepPhases`."""
    found: list = []
    for where, graph in (("phases", config.get("phases")),
                         ("feature.stepPhases", (config.get("feature") or {}).get("stepPhases")
                          if isinstance(config.get("feature"), dict) else None)):
        if isinstance(graph, dict):
            found.extend((where, name, phase) for name, phase in graph.items() if phase)
    return found


def _validate_metric(where, metric):
    if not isinstance(metric, dict):
        return ["%s.metric must be an object" % where]
    errors = ["%s.metric has an unknown key %r" % (where, key) for key in metric if key not in METRIC_KEYS]
    sources = [key for key in ("pattern", "json") if key in metric]
    if len(sources) != 1:
        errors.append("%s.metric needs exactly one of 'pattern' and 'json'" % where)
    if "pattern" in metric:
        pattern = metric["pattern"]
        if not _non_empty_string(pattern):
            errors.append("%s.metric.pattern must be a non-empty string" % where)
        else:
            reason = _regex_error(pattern)
            if reason:
                errors.append("%s.metric.pattern is not a valid regular expression: %s" % (where, reason))
            elif re.compile(pattern).groups < 1:
                errors.append("%s.metric.pattern needs a group that captures the number" % where)
    if "json" in metric and not _non_empty_string(metric["json"]):
        errors.append("%s.metric.json must be a non-empty dotted key path" % where)
    if "file" in metric and not _non_empty_string(metric["file"]):
        errors.append("%s.metric.file must be a non-empty string" % where)
    limits = [key for key in ("min", "max") if key in metric]
    if not limits:
        errors.append("%s.metric needs at least one of 'min' and 'max'" % where)
    for key in limits:
        if not _is_number(metric[key]):
            errors.append("%s.metric.%s must be a number" % (where, key))
    return errors


def _validate_forbid(where, forbid):
    if not isinstance(forbid, list):
        return ["%s.forbid must be a list" % where]
    errors: list = []
    for i, entry in enumerate(forbid):
        at = "%s.forbid[%d]" % (where, i)
        if isinstance(entry, dict):
            errors.extend("%s has an unknown key %r" % (at, key) for key in entry if key not in FORBID_KEYS)
            pattern = entry.get("pattern")
            if "glob" in entry and not _string_list(entry["glob"]):
                errors.append("%s.glob must be a list of non-empty strings" % at)
            if "message" in entry and not isinstance(entry["message"], str):
                errors.append("%s.message must be a string" % at)
            at += ".pattern"
        else:
            pattern = entry
        if not _non_empty_string(pattern):
            errors.append("%s must be a non-empty string (a regular expression)" % at)
            continue
        reason = _regex_error(pattern)
        if reason:
            errors.append("%s is not a valid regular expression: %s" % (at, reason))
    return errors


def _validate_gate_phases(where, phases, definitions):
    if not _string_list(phases):
        return ["%s.phases must be a list of phase names" % where]
    errors = []
    for name in phases:
        matches = [(graph, phase) for graph, phase_name, phase in definitions if phase_name == name]
        if not matches:
            errors.append("%s.phases names %r, which is in neither phases nor feature.stepPhases" % (where, name))
        for graph, phase in matches:
            if isinstance(phase, dict) and phase.get("allowEdits"):
                errors.append("%s.phases names %r, but %s.%s sets allowEdits, so the agent could not fix a "
                              "failure there" % (where, name, graph, name))
    return errors


def _is_workflow_name(value):
    return isinstance(value, str) and value.endswith((".yml", ".yaml")) and "/" not in value and "\\" not in value


def _workflows_dir(root, config):
    """.github/workflows/ at the top of the git work tree, or of the project when there is no work tree."""
    ok, out = git(root, config, "rev-parse", "--show-toplevel")
    return os.path.join(out if ok and out else root, ".github", "workflows")


def _workflow_lookup(root, config):
    """A test for whether a file is in .github/workflows/ at the top of the git work tree, or of the project when
    there is no work tree. Git is asked at the first call only."""
    found: list = []

    def exists(name):
        if not found:
            found.append(_workflows_dir(root, config))
        directory = found[0]
        try:
            # the listing, not only isfile: GitHub tells "CI.yml" from "ci.yml", Windows and macOS do not
            return name in os.listdir(directory) and os.path.isfile(os.path.join(directory, name))
        except OSError:
            return False

    return exists


def _workflow_name_errors(key, value):
    if value is None or _is_workflow_name(value):
        return []
    return ["%s must be the name of a .yml or .yaml file in .github/workflows/, without a path" % key]


def _validate_gate_github(where, block, default_workflow, workflow_exists):
    """Errors of a gate's `github` block."""
    at = where + ".github"
    if not isinstance(block, dict):
        return ["%s must be an object" % at]
    errors = ["%s has an unknown key %r" % (at, key) for key in block if key not in GATE_GITHUB_KEYS]
    if "jobs" in block and not _string_list(block["jobs"]):
        errors.append("%s.jobs must be a list of non-empty strings" % at)
    if "logFrom" in block:
        if not _non_empty_string(block["logFrom"]):
            errors.append("%s.logFrom must be a non-empty string (a regular expression)" % at)
        else:
            reason = _regex_error(block["logFrom"])
            if reason:
                errors.append("%s.logFrom is not a valid regular expression: %s" % (at, reason))
    own = block.get("workflow")
    errors.extend(_workflow_name_errors(at + ".workflow", own))
    name = default_workflow if own is None else own
    if name is None:
        errors.append("%s has no workflow: set it, or quality.github.workflow" % at)
    elif _is_workflow_name(name) and not workflow_exists(name):
        source = "quality.github.workflow" if own is None else at + ".workflow"
        errors.append("%s uses the workflow %r (%s), which is not in .github/workflows/" % (where, name, source))
    return errors


def _validate_gate(where, gate, default_legacy, definitions, default_workflow, workflow_exists):
    """Errors of one gate, and whether it needs git ({changed_files} or forbid)."""
    if not isinstance(gate, dict):
        return ["%s must be an object" % where], False
    errors = ["%s has an unknown key %r" % (where, key) for key in gate if key not in GATE_KEYS]
    command = gate.get("command")
    if not _non_empty_string(command):
        errors.append("%s.command is required and must be a non-empty string" % where)
    errors.extend(_validate_gate_phases(where, gate.get("phases", DEFAULT_GATE_PHASES), definitions))
    for key, allowed in (("steps", GATE_STEPS), ("level", GATE_LEVELS), ("legacy", LEGACY_MODES),
                         ("runOn", GATE_PLACES)):
        if key in gate and gate[key] not in allowed:
            errors.append("%s.%s must be one of %s" % (where, key, ", ".join('"%s"' % a for a in allowed)))
    if "timeoutSec" in gate and not (_is_int(gate["timeoutSec"]) and gate["timeoutSec"] > 0):
        errors.append("%s.timeoutSec must be a positive integer" % where)
    if "hint" in gate and not isinstance(gate["hint"], str):
        errors.append("%s.hint must be a string" % where)
    if "passExitCodes" in gate:
        codes = gate["passExitCodes"]
        if not (isinstance(codes, list) and codes and all(_is_int(c) for c in codes)):
            errors.append("%s.passExitCodes must be a non-empty list of integers" % where)
        elif any(c in SHELL_EXIT_CODES for c in codes):
            errors.append("%s.passExitCodes may not contain 126 or 127 (the shell's 'not executable' and "
                          "'not found')" % where)
    for key in ("changedGlob", "protect"):
        if key in gate and not _string_list(gate[key]):
            errors.append("%s.%s must be a list of non-empty strings" % (where, key))
    if "forbid" in gate:
        errors.extend(_validate_forbid(where, gate["forbid"]))
    metric = gate.get("metric")
    if "metric" in gate:
        errors.extend(_validate_metric(where, metric))
    legacy = gate.get("legacy", default_legacy)
    if legacy == "ratchet":
        if not isinstance(metric, dict):
            if "legacy" in gate:
                errors.append('%s sets legacy "ratchet", which needs a metric with exactly one of \'min\' and '
                              '\'max\'' % where)
        elif ("min" in metric) == ("max" in metric):
            errors.append('%s uses legacy "ratchet", so its metric needs exactly one of \'min\' (higher is '
                          'better) and \'max\' (lower is better)' % where)
    used = [p for p in CHANGED_FILES_PLACEHOLDERS if isinstance(command, str) and p in command]
    github = gate.get("github")
    if github is not None:
        errors.extend(_validate_gate_github(where, github, default_workflow, workflow_exists))
        if "metric" in gate:
            errors.append("%s.metric cannot be used with a github block: it needs the local output" % where)
        errors.extend("%s.command cannot use %s with a github block: it needs local files" % (where, p)
                      for p in used)
    elif gate.get("runOn") == "github":
        errors.append('%s sets runOn "github", which needs a github block' % where)
    needs_git = bool(used) or bool(gate.get("forbid"))
    return errors, needs_git


def is_git_work_tree(root, config):
    ok, out = git(root, config, "rev-parse", "--is-inside-work-tree")
    return ok and out == "true"


def current_mode(config, state):
    """The quality mode in force: the run's own choice while it is running, then the merged configuration. A value
    that is no mode counts as "local"."""
    state = state or {}
    chosen = state.get("qualityMode")
    if state.get("status") in RUNNING_STATUSES and chosen in QUALITY_MODES:
        return chosen
    mode = quality_block(config).get("mode")
    return mode if mode in QUALITY_MODES else "local"


def has_github_gates(config):
    """True when a gate has a github block, so that texts say where each gate runs or ran."""
    return any(isinstance(gate, dict) and isinstance(gate.get("github"), dict)
               for gate in quality_gates(config).values())


def effective_mode(root, config, state=None):
    """(current_mode, source): the source is the file that decides."""
    state = state or {}
    if state.get("status") in RUNNING_STATUSES and state.get("qualityMode") in QUALITY_MODES:
        return state["qualityMode"], "state.json"
    source = "defaults.json"
    if "mode" in quality_block(_read_local_config(root)):
        source = "config.local.json"
    elif "mode" in quality_block(_read_json_tolerant(_path(root, "config.json"))):
        source = "config.json"
    return current_mode(config, state), source


def gate_place(gate, mode):
    """Where a gate runs in a mode: "github" or "local"."""
    if not (isinstance(gate, dict) and isinstance(gate.get("github"), dict)):
        return "local"
    if mode == "github" or (mode == "mixed" and gate.get("runOn") == "github"):
        return "github"
    return "local"


def _consent_errors(root, config, names, mode, source):
    """The error when a person has not agreed to push snapshots, which the named gates need."""
    github = quality_block(config).get("github")
    if isinstance(github, dict) and github.get("allowPush") is True:
        return []
    text = ("%s: running on GitHub (mode \"%s\", from %s) needs quality.github.allowPush true in %s. The pushed "
            "snapshots contain unfinished work and unmerged commits, and are public in a public repository."
            % (", ".join("quality.gates.%s" % n for n in names), mode, source, _rel("config.local.json")))
    shared = quality_block(_read_json_tolerant(_path(root, "config.json"))).get("github")
    if isinstance(shared, dict) and shared.get("allowPush") is True:
        text += " allowPush in %s gives no consent." % _rel("config.json")
    return [text]


def _work_tree_errors(names):
    return ["%s: running on GitHub needs a git work tree, but the project is not one"
            % ", ".join("quality.gates.%s" % n for n in names)]


def _push_errors(root, config, names, mode, source):
    """What the named gates lack to run on GitHub, one error per problem."""
    errors = _consent_errors(root, config, names, mode, source)
    if not shutil.which(GH[0]):
        errors.append("running a gate on GitHub needs the GitHub CLI: %s is not on PATH" % GH[0])
    if not is_git_work_tree(root, config):
        return errors + _work_tree_errors(names)
    github = quality_block(config).get("github")
    remote = github.get("remote") if isinstance(github, dict) else None
    usable = isinstance(remote, str) and remote and not remote.startswith("-")  # validation reports the others
    if usable and not git(root, config, "remote", "get-url", remote)[0]:
        errors.append("quality.github.remote %r is not a configured git remote" % remote)
    return errors


def validate_quality(root, config, state=None):
    """Validate the merged `quality` block. Return a list of error strings (empty means valid); never raises."""
    try:
        return _validate_quality(root, config, state)
    except Exception as e:  # validation must never break a hook or a command
        return ["quality could not be validated: %s" % (str(e) or e.__class__.__name__)]


def validate_config(config):
    """Validate the config keys outside `quality` that /sl-go checks: each phase's `subagent`. Return a list of
    error strings (empty means valid); never raises."""
    try:
        return _validate_config(config)
    except Exception as e:  # validation must never break a hook or a command
        return ["the configuration could not be validated: %s" % (str(e) or e.__class__.__name__)]


def _phase_graphs(config):
    """(where, graph) for each phase graph in the config that is an object."""
    feature = config.get("feature") if isinstance(config.get("feature"), dict) else {}
    graphs = (("phases", config.get("phases")), ("feature.planPhases", feature.get("planPhases")),
              ("feature.stepPhases", feature.get("stepPhases")))
    return [(where, graph) for where, graph in graphs if isinstance(graph, dict)]


def _validate_config(config):
    if not isinstance(config, dict):
        return []
    errors = []
    for where, graph in _phase_graphs(config):
        for name, phase in graph.items():
            if not isinstance(phase, dict) or "subagent" not in phase:
                continue
            value = phase["subagent"]
            if not (isinstance(value, str) and GATE_NAME.fullmatch(value)):
                errors.append("%s.%s.subagent is %s; it must be an agent name matching "
                              "[A-Za-z0-9][A-Za-z0-9_-]*" % (where, name, json.dumps(value)))
    errors.extend(validate_agents(config))
    feature = config.get("feature")
    if isinstance(feature, dict) and feature.get("branchMode", "create") not in BRANCH_MODES:
        errors.append("feature.branchMode is %s; it must be \"create\" or \"current\"" % json.dumps(
            feature["branchMode"]))
    return errors


AGENT_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AGENT_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\[\]-]*")
AGENTS_KEYS = ("tier", "enforce", "escalateOnStall", "escalateAfterRejects", "tiers")
RETIRED_AGENTS_KEYS = ("maxDenials",)  # 0.4.0 had it; a config.json that still sets it stays valid


def _agent_settings_errors(where, entry):
    """Errors of one {model, effort} object: a phase's `agent` key or a tier's phase entry."""
    if not isinstance(entry, dict):
        return ["%s must be an object with 'model' and 'effort'" % where]
    errors = ["%s has an unknown key %r" % (where, key) for key in entry if key not in ("model", "effort")]
    model = entry.get("model")
    if "model" in entry and not (isinstance(model, str) and AGENT_MODEL.fullmatch(model)):
        errors.append("%s.model is %s; it must match [A-Za-z0-9][A-Za-z0-9._\\[\\]-]* or be \"inherit\"" % (
            where, json.dumps(model)))
    effort = entry.get("effort")
    if "effort" in entry and effort != "inherit" and effort not in AGENT_EFFORTS:
        errors.append("%s.effort is %s; it must be one of %s or \"inherit\"" % (
            where, json.dumps(effort), ", ".join(AGENT_EFFORTS)))
    return errors


def _agents_tier_errors(name, tier, tiers):
    where = "agents.tiers.%s" % name
    if not isinstance(tier, dict):
        return ["%s must be an object" % where]
    errors = ["%s has an unknown key %r" % (where, key) for key in tier if key not in ("escalateTo", "phases")]
    target = tier.get("escalateTo")
    if "escalateTo" in tier:
        if not isinstance(target, str) or target not in tiers:
            errors.append("%s.escalateTo is %s, which is not a tier" % (where, json.dumps(target)))
        else:
            seen = {name}
            current: Any = target
            while isinstance(current, str) and current in tiers:
                if current in seen:
                    errors.append("%s.escalateTo loops back to tier %s" % (where, json.dumps(current)))
                    break
                seen.add(current)
                nxt = tiers[current]
                current = nxt.get("escalateTo") if isinstance(nxt, dict) else None
    phases = tier.get("phases", {})
    if not isinstance(phases, dict):
        errors.append("%s.phases must be an object" % where)
    else:
        for phase, entry in phases.items():
            errors.extend(_agent_settings_errors("%s.phases.%s" % (where, phase), entry))
    return errors


def _agents_block_errors(agents):
    if not isinstance(agents, dict):
        return ["agents must be an object"]
    errors = ["agents has an unknown key %r" % key for key in agents
              if key not in AGENTS_KEYS + RETIRED_AGENTS_KEYS]
    for key in ("enforce", "escalateOnStall"):
        if key in agents and not isinstance(agents[key], bool):
            errors.append("agents.%s must be true or false" % key)
    rejects = agents.get("escalateAfterRejects", 0)
    if not (_is_int(rejects) and rejects >= 0):
        errors.append("agents.escalateAfterRejects must be a non-negative integer")
    tiers = agents.get("tiers", {})
    if not isinstance(tiers, dict):
        errors.append("agents.tiers must be an object that maps tier names to tiers")
        tiers = {}
    for name, tier in tiers.items():
        errors.extend(_agents_tier_errors(name, tier, tiers))
    chosen = agents.get("tier")
    if chosen is not None and (not isinstance(chosen, str) or chosen not in tiers):
        errors.append("agents.tier is %s, which is not a tier" % json.dumps(chosen))
    return errors


def validate_agents(config):
    """Validate the `agents` block and the phases' `agent` keys. Return a list of error strings (empty means
    valid); never raises."""
    try:
        errors = _agents_block_errors(config["agents"]) if isinstance(config, dict) and "agents" in config else []
        for where, graph in _phase_graphs(config) if isinstance(config, dict) else []:
            for name, phase in graph.items():
                if not isinstance(phase, dict) or "agent" not in phase:
                    continue
                spot = "%s.%s.agent" % (where, name)
                errors.extend(_agent_settings_errors(spot, phase["agent"]))
                if not phase.get("delegate"):
                    errors.append("%s is set, but phase '%s' is not delegated; the main session's model cannot be "
                                  "set" % (spot, name))
        return errors
    except Exception as e:  # validation must never break a hook or a command
        return ["agents could not be validated: %s" % (str(e) or e.__class__.__name__)]


def run_tier(config, state):
    """Name of the tier the run uses: state.tier, else agents.tier. None when there is none, or when the agents
    block is invalid or names no such tier."""
    try:
        agents = config.get("agents")
        if not isinstance(agents, dict) or validate_agents(config):
            return None
        name = state.get("tier") or agents.get("tier")
        return name if isinstance(name, str) and name in agents.get("tiers", {}) else None
    except Exception:
        return None


def effective_agent(config, state, phase=None):
    """The `model` and `effort` the phase requires of its subagent: its `agent` key, each field replaced by the
    run tier's entry for the phase when that entry sets it. Fields that are unset or "inherit" are left out; {}
    for a phase that is not delegated, for DONE and for an invalid agents block."""
    try:
        phase = phase or state.get("phase")
        if not phase or phase == DONE or validate_agents(config):
            return {}
        entry = phase_graph(config, state).get(phase)
        if not isinstance(entry, dict) or not entry.get("delegate"):
            return {}
        settings = dict(entry.get("agent") or {})
        tier = run_tier(config, state)
        if tier:
            entry = (config["agents"]["tiers"][tier].get("phases") or {}).get(phase) or {}
            settings.update({k: v for k, v in entry.items() if k in ("model", "effort") and v and v != "inherit"})
        return {k: v for k, v in settings.items() if k in ("model", "effort") and v and v != "inherit"}
    except Exception:
        return {}


def unused_tier_entries(config):
    """(tier, phase) for each tier phase entry whose phase is in no graph, or in no graph as a delegated phase."""
    try:
        used = {name for _, graph in _phase_graphs(config) for name, phase in graph.items()
                if isinstance(phase, dict) and phase.get("delegate")}
        tiers = config["agents"]["tiers"]
        return sorted((tier, phase) for tier, body in tiers.items() if isinstance(body, dict)
                      and isinstance(body.get("phases"), dict) for phase in body["phases"] if phase not in used)
    except Exception:
        return []


def config_errors_message(config, errors):
    return ("Not started: the configuration is invalid:\n%s\n\nFix it in %s (or %s), then run %s again." % (
        "\n".join("- " + e for e in errors), _rel("config.json"), _rel("config.local.json"), cmd_name(config, "go")))


def unreadable_quality(config):
    """Why no gate can be read from the quality block, or None when the gates can be listed."""
    if not isinstance(config, dict) or "quality" not in config:
        return None
    if not isinstance(config["quality"], dict):
        return "quality must be an object"
    if not isinstance(config["quality"].get("gates", {}), dict):
        return "quality.gates must be an object that maps gate names to gates"
    return None


def _quality_key_errors(block):
    """Errors of the quality block's own keys other than `gates`."""
    errors = ["quality has an unknown key %r" % key for key in block if key not in QUALITY_KEYS]
    if "timeoutSec" in block and not (_is_int(block["timeoutSec"]) and block["timeoutSec"] > 0):
        errors.append("quality.timeoutSec must be a positive integer")
    if "failFast" in block and not isinstance(block["failFast"], bool):
        errors.append("quality.failFast must be true or false")
    if block.get("legacy", "baseline") not in LEGACY_MODES:
        errors.append("quality.legacy must be one of %s" % ", ".join('"%s"' % a for a in LEGACY_MODES))
    if "mode" in block and block["mode"] not in QUALITY_MODES:
        errors.append("quality.mode must be one of %s" % ", ".join('"%s"' % a for a in QUALITY_MODES))
    if "github" in block:
        errors.extend(_github_key_errors(block["github"]))
    return errors


def _is_branch_prefix(value):
    """True when `value` followed by a branch slug is a valid git branch name (git check-ref-format)."""
    if not _non_empty_string(value) or value.startswith(("-", "/")):
        return False
    if re.search(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//", value):
        return False
    return not any(part.startswith(".") or part.endswith(".lock") for part in (value + "x").split("/"))


def _github_key_errors(github):
    """Errors of the `quality.github` block."""
    if not isinstance(github, dict):
        return ["quality.github must be an object"]
    errors = ["quality.github has an unknown key %r" % key for key in github if key not in QUALITY_GITHUB_KEYS]
    if "allowPush" in github and not isinstance(github["allowPush"], bool):
        errors.append("quality.github.allowPush must be true or false")
    if "remote" in github and not (_non_empty_string(github["remote"]) and not github["remote"].startswith("-")):
        errors.append("quality.github.remote must be the name of a git remote; it may not start with \"-\"")
    if "branchPrefix" in github and not _is_branch_prefix(github["branchPrefix"]):
        errors.append("quality.github.branchPrefix must be a non-empty string that can start a git branch name")
    errors.extend(_workflow_name_errors("quality.github.workflow", github.get("workflow")))
    for key in ("startTimeoutSec", "pollSec"):
        if key in github and not (_is_int(github[key]) and github[key] > 0):
            errors.append("quality.github.%s must be a positive integer" % key)
    if "onUnavailable" in github and github["onUnavailable"] not in UNAVAILABLE_ACTIONS:
        errors.append("quality.github.onUnavailable must be one of %s"
                      % ", ".join('"%s"' % a for a in UNAVAILABLE_ACTIONS))
    return errors


def _named_gate_errors(name, gate, block, definitions, workflow_exists):
    """Errors of one gate including its name, and whether it needs git."""
    errors = []
    if not (isinstance(name, str) and GATE_NAME.fullmatch(name)):
        errors.append("gate name %r must match [A-Za-z0-9][A-Za-z0-9_-]* (it becomes a file name)" % name)
    github = block.get("github")
    default_workflow = github.get("workflow") if isinstance(github, dict) else None
    gate_errors, needs_git = _validate_gate("quality.gates.%s" % name, gate, block.get("legacy", "baseline"),
                                            definitions, default_workflow, workflow_exists)
    return errors + gate_errors, needs_git


def _git_errors(names):
    return ["quality.gates.%s uses {changed_files}, {changed_files_file} or forbid, which need a git work tree, "
            "but the project is not one" % name for name in names]


def _validate_quality(root, config, state):
    if not isinstance(config, dict) or "quality" not in config:
        return []
    block = config["quality"]
    if not isinstance(block, dict):
        return [unreadable_quality(config)]
    errors = _quality_key_errors(block)
    if unreadable_quality(config):
        return errors + [unreadable_quality(config)]
    definitions = _phase_definitions(config)
    workflow_exists = _workflow_lookup(root, config)
    git_users = []
    for name, gate in quality_gates(config).items():
        gate_errors, needs_git = _named_gate_errors(name, gate, block, definitions, workflow_exists)
        errors.extend(gate_errors)
        if needs_git:
            git_users.append(name)
    if git_users and not is_git_work_tree(root, config):
        errors.extend(_git_errors(git_users))
    mode, source = effective_mode(root, config, state)
    pushed = [name for name, gate in quality_gates(config).items() if gate_place(gate, mode) == "github"]
    if pushed:
        errors.extend(_push_errors(root, config, pushed, mode, source))
    return errors


def gate_definition_errors(root, config, selected, state=None, mode=None):
    """{name: errors} for the selected gates whose definition is invalid now. The config may have changed since
    /sl-go validated it, so the Stop hook checks again; errors of the block's own keys count for every gate.
    `mode` replaces the effective mode. Never raises."""
    try:
        block = quality_block(config)
        common = _quality_key_errors(block)
        definitions = _phase_definitions(config)
        workflow_exists = _workflow_lookup(root, config)
        problems, git_users = collections.OrderedDict(), []
        for name, gate in selected:
            errors, needs_git = _named_gate_errors(name, gate, block, definitions, workflow_exists)
            if needs_git:
                git_users.append(name)
            if common or errors:
                problems[name] = common + errors
        if git_users and not is_git_work_tree(root, config):
            for name, error in zip(git_users, _git_errors(git_users)):
                problems.setdefault(name, []).append(error)
        effective, source = effective_mode(root, config, state)
        mode = mode or effective
        pushed = [name for name, gate in selected if gate_place(gate, mode) == "github"]
        if pushed:
            errors = _consent_errors(root, config, pushed, mode, source)
            if not is_git_work_tree(root, config):
                errors += _work_tree_errors(pushed)
            for name in pushed if errors else ():
                problems.setdefault(name, []).extend(errors)
        return problems
    except Exception as e:  # validation must never break a hook
        reason = "could not be validated: %s" % (str(e) or e.__class__.__name__)
        return collections.OrderedDict((name, [reason]) for name, _ in selected)


def quality_errors_message(config, errors):
    return ("Not started: the quality configuration is invalid:\n%s\n\nFix it in %s (or %s), then run %s again." % (
        "\n".join("- " + e for e in errors), _rel("config.json"), _rel("config.local.json"), cmd_name(config, "go")))


QUALITY_DIR = "quality"
QUALITY_MANUAL_DIR = "quality-manual"  # the logs of `quality run`, which never touches QUALITY_DIR
TRUNCATED = "...(truncated)...\n"


STOP_MARGIN_SEC = 60
DEFAULT_QUALITY_TIMEOUT_SEC = 1800


def _seconds(value, default):
    return value if _is_number(value) and value > 0 else default


def quality_timeout(config):
    """quality.timeoutSec as configured: the limit for all gates of one Stop together."""
    return _seconds(quality_block(config).get("timeoutSec"), DEFAULT_QUALITY_TIMEOUT_SEC)


def stop_limit(config):
    """Seconds a Stop may take, as install.py sizes the hook: the check, all gates and a margin. A mark left by a
    Stop that was killed is stale after this long."""
    check = _seconds((config or {}).get("checkTimeoutSec", 900), 900)
    return check + quality_timeout(config) + STOP_MARGIN_SEC


def quality_budget(root, config):
    """Seconds all gates of one Stop may use together: quality.timeoutSec, but never more than the Stop hook
    installed in settings.json leaves after the check. install.py records that hook's timeout in manifest.json as
    stopTimeoutSec; an old manifest has none, and then the configured value is used."""
    configured = quality_timeout(config)
    hosted = _read_json_tolerant(_path(root, "manifest.json")).get("stopTimeoutSec")
    if not _is_number(hosted):
        return configured
    check = _seconds((config or {}).get("checkTimeoutSec", 900), 900)
    return min(configured, hosted - check - STOP_MARGIN_SEC)


def _clock():
    return time.monotonic()


def _sleep(seconds):
    time.sleep(max(0, seconds))  # a limit can pass between its check and here


def _seconds_text(value):
    return ("%.1f" % value).rstrip("0").rstrip(".") if isinstance(value, float) else str(value)


def planning_phase(config, state):
    """True in a planning or replanning phase, where gates never run."""
    if in_replan(config, state):
        return True
    return not in_step(state) if is_feature(state) else state["phase"] == "plan"


def on_last_step(state):
    """True in a feature step when no step after the current one in approvedSteps is still pending. Read on each
    Stop, so a replan that adds a step moves the answer to the new last step."""
    index, _ = current_step(state)
    if index is None:
        return True
    return not any(isinstance(step, dict) and step.get("status") == "pending"
                   for step in state["approvedSteps"]["steps"][index + 1:])


def gate_runs_on_step(gate, state):
    """False for a `steps: "last"` gate on a feature step that is not the last. `steps` is ignored in single mode."""
    if not (isinstance(gate, dict) and is_feature(state) and in_step(state)):
        return True
    return gate.get("steps", "each") != "last" or on_last_step(state)


def selected_gates(config, state):
    """(name, gate) for every gate that holds the current phase, in declared order. A gate that is not an object
    or whose `phases` is not a list of names holds every phase, so it comes out broken instead of being skipped."""
    if planning_phase(config, state):
        return []
    phase = state["phase"]
    selected = []
    for name, gate in quality_gates(config).items():
        phases: Any = gate.get("phases", DEFAULT_GATE_PHASES) if isinstance(gate, dict) else None
        if (not _string_list(phases) or phase in phases) and gate_runs_on_step(gate, state):
            selected.append((name, gate))
    return selected


def gate_log_path(root, name, directory=QUALITY_DIR):
    return os.path.join(run_dir(root), directory, name + ".log")


def write_gate_log(root, name, raw, directory=QUALITY_DIR):
    """Replace run/<directory>/<name>.log (run/quality/ unless a manual run says otherwise). A name that is not a
    valid gate name gets no file. Never raises."""
    if not (isinstance(name, str) and GATE_NAME.fullmatch(name)):
        return
    try:
        os.makedirs(os.path.dirname(gate_log_path(root, name, directory)), exist_ok=True)
        with open(gate_log_path(root, name, directory), "wb") as f:
            f.write(raw)
    except OSError as e:
        print("[specloop] could not write the log of gate '%s': %s" % (name, e), file=sys.stderr)


def append_gate_log(root, name, text):
    """Add `text` to run/quality/<name>.log. Never raises."""
    try:
        os.makedirs(os.path.dirname(gate_log_path(root, name)), exist_ok=True)
        with open(gate_log_path(root, name), "ab") as f:
            f.write(text.encode("utf-8", "replace"))
    except OSError as e:
        print("[specloop] could not write the log of gate '%s': %s" % (name, e), file=sys.stderr)


def gate_record(state, name, result, exit_code, duration, **extra):
    return dict({"name": name, "result": result, "exitCode": exit_code, "durationSec": round(duration, 2),
                 "phase": state["phase"], "stepId": state.get("stepId"), "finishedAt": now()}, **extra)


def _metric_number(value):
    """The finite number `value` stands for, or None. A bool, a string and null are not numbers."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def _number_text(value):
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else "%.10g" % value
    return str(value)


def _metric_from_pattern(metric, text):
    """(value, None) from the first group of the last match, or (None, why not)."""
    matches = list(re.finditer(metric["pattern"], text))
    match = matches[-1] if matches else None
    if match is None:
        return None, "pattern %r matches nothing in the %s" % (metric["pattern"], metric_source_text(metric))
    group = match.group(1)
    try:
        value = _metric_number(float(group)) if group is not None else None
    except ValueError:
        value = None
    if value is None:
        return None, "pattern %r captured %r, which is not a number" % (metric["pattern"], group)
    return value, None


def _metric_from_json(metric, text):
    """(value, None) from the dotted key path of a JSON document, or (None, why not)."""
    try:
        node = json.loads(text.lstrip("﻿"))
    except ValueError as e:
        return None, "the %s is not valid JSON (%s)" % (metric_source_text(metric), e)
    path = metric["json"]
    for key in path.split("."):
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdigit() and int(key) < len(node):
            node = node[int(key)]
        else:
            return None, "the JSON key %r is missing in the %s" % (path, metric_source_text(metric))
    value = _metric_number(node)
    if value is None:
        return None, "the JSON value at %r is not a number: %s" % (path, json.dumps(node)[:80])
    return value, None


def metric_source_text(metric):
    return "file %s" % metric["file"] if metric.get("file") else "gate output"


def read_metric(root, metric, output):
    """Read the number a gate's `metric` asks for. Return (value, None), or (None, reason) when the gate cannot
    give an answer: a missing or unreadable file, no match, invalid JSON, a missing key or a value that is not a
    number. Never raises."""
    try:
        text = output
        if metric.get("file"):
            rel = metric["file"]
            if os.path.isabs(rel) or os.path.normpath(rel).split(os.sep)[0] == "..":
                return None, "metric file %s is not inside the project" % rel
            try:
                with open(os.path.join(root, rel), "rb") as f:
                    text = f.read().decode("utf-8", errors="replace")
            except OSError as e:
                return None, "metric file %s cannot be read: %s" % (rel, e.strerror or e)
        return _metric_from_pattern(metric, text) if "pattern" in metric else _metric_from_json(metric, text)
    except Exception as e:  # a hostile pattern or document must not raise from the hook
        return None, "the metric cannot be read: %s" % (str(e) or e.__class__.__name__)


def metric_limit_message(metric, value):
    """Why `value` is outside the inclusive limits of `metric`, or None when it is inside."""
    if "min" in metric and value < metric["min"]:
        return "metric %s is below the minimum %s" % (_number_text(value), _number_text(metric["min"]))
    if "max" in metric and value > metric["max"]:
        return "metric %s is above the maximum %s" % (_number_text(value), _number_text(metric["max"]))
    return None


def baseline_values(state):
    """state.qualityBaseline as a dict: {gate: number measured before the first edit}."""
    values = state.get("qualityBaseline")
    return values if isinstance(values, dict) else {}


def gate_legacy(config, gate):
    """How the gate treats existing problems: its own `legacy`, else quality.legacy, else "baseline"."""
    own = gate.get("legacy") if isinstance(gate, dict) else None
    chosen = own if own is not None else quality_block(config).get("legacy", "baseline")
    return chosen if chosen in LEGACY_MODES else "baseline"


def is_ratchet_gate(config, gate):
    """True for a gate whose legacy mode is "ratchet" and whose metric has exactly one numeric limit."""
    metric = gate.get("metric") if isinstance(gate, dict) else None
    return (gate_legacy(config, gate) == "ratchet" and isinstance(metric, dict)
            and ("min" in metric) != ("max" in metric) and _is_number(metric.get("min", metric.get("max"))))


def no_worse_than(metric, value, baseline):
    """True when `value` is at least the baseline for a `min` metric (higher is better), at most for `max`."""
    return value >= baseline if "min" in metric else value <= baseline


def run_quality_gate(root, config, state, name, gate, budget_left=None, command=None, baseline=None, measure=False,
                     log_dir=QUALITY_DIR):
    """Run one valid gate with no lock. Return (record, output): the record goes to state.qualityResults, the
    complete output to run/quality/<name>.log. Never raises. A gate that cannot give an answer (exit code 126 or
    127, a timeout, a command that cannot be started, a used-up time budget) is `broken`, and its record says why
    in `reason`. `budget_left` is what remains of the time budget of this Stop; the gate's timeout is the smaller
    of that and its own. `command` replaces gate["command"] once its placeholders are expanded. `baseline` is the
    value a ratchet gate was measured at before the first edit. With `measure` the gate is only measured: the
    metric is read whatever the exit code is, no limit is applied and the result is `pass` unless the gate is
    broken. The log goes to run/<log_dir>/."""
    timeout = gate.get("timeoutSec", config.get("checkTimeoutSec", 900))
    started = time.monotonic()
    exit_code, timed_out, reason = None, False, None
    limited_by_budget, ran = False, False
    if not _is_number(timeout) or timeout <= 0:
        reason = "timeoutSec is not a positive number: %r" % (timeout,)
        raw = ("[specloop] %s\n" % reason).encode("utf-8")
    elif budget_left is not None and budget_left <= 0:
        reason = "the time budget for all gates (quality.timeoutSec) is exhausted"
        raw = ("[specloop] %s; the gate did not run\n" % reason).encode("utf-8")
    else:
        if budget_left is not None and budget_left < timeout:
            timeout, limited_by_budget = budget_left, True
        ran = True
        try:
            shell_command = command or gate["command"]
            proc = run_limited([resolve_shell(config), "-c", shell_command], timeout, cwd=root, merge_stderr=True)
            raw, exit_code, timed_out = proc.stdout, proc.returncode, proc.timed_out
            if timed_out:
                reason = "timed out after %s seconds" % _seconds_text(timeout)
                if limited_by_budget:
                    reason += " (all that was left of the time budget for all gates)"
                reason += leftovers_note(proc)
            else:
                reason = SHELL_EXIT_REASONS.get(exit_code)
            if reason:
                raw += ("\n[specloop] %s\n" % reason).encode("utf-8")
        except (OSError, ValueError) as e:
            reason = "the command could not be run: %s" % e
            raw = ("[specloop] %s\n" % reason).encode("utf-8")
    failed_level = "warn" if gate.get("level", "block") == "warn" else "fail"
    value = None
    if reason:
        result = "broken"
    elif measure or exit_code in gate.get("passExitCodes", [0]):
        result = "pass"
        metric = gate.get("metric")
        if isinstance(metric, dict):
            value, why = read_metric(root, metric, raw.decode("utf-8", errors="replace"))
            if why:
                result, reason = "broken", why
                raw += ("\n[specloop] %s\n" % why).encode("utf-8")
            elif not measure:
                limit = metric_limit_message(metric, value)
                held = _metric_number(baseline) if is_ratchet_gate(config, gate) else None
                if limit and held is not None:
                    if no_worse_than(metric, value, held):
                        raw += ("\n[specloop] %s, but no worse than the baseline %s (ratchet)\n" % (
                            limit, _number_text(held))).encode("utf-8")
                        limit = None
                    else:
                        limit = "%s and %s the baseline %s (ratchet)" % (
                            limit, "below" if "min" in metric else "above", _number_text(held))
                if limit:
                    result = failed_level
                    raw += ("\n[specloop] %s\n" % limit).encode("utf-8")
    else:
        result = failed_level
    duration = time.monotonic() - started
    write_gate_log(root, name, raw, log_dir)
    record = gate_record(state, name, result, exit_code, duration)
    if ran:
        record["ranOn"] = "local"
    if value is not None:
        record["metric"] = value
    if baseline is not None and not measure and is_ratchet_gate(config, gate):
        record["baseline"] = baseline
    if reason:
        record["reason"] = reason
    if timed_out:
        record["timedOut"] = True
    return record, raw.decode("utf-8", errors="replace")


class ChangedFilesError(Exception):
    """The set of changed files cannot be determined."""


def changed_files_base(state, gate):
    """The comparison point of {changed_files}: HEAD for a feature-mode gate that runs on each step (the files
    changed since the last step commit), else the run's baseRef. A run with no baseRef (one that started before
    single mode recorded it) falls back to HEAD."""
    if is_feature(state) and in_step(state) and gate.get("steps", "each") != "last":
        return "HEAD"
    return state.get("baseRef") or "HEAD"


def untracked_files(root, config):
    """Untracked files, as paths relative to the repository's top directory. Raises ChangedFilesError."""
    ok, error, entries = _git_status(root, config)
    if not ok:
        raise ChangedFilesError("git status failed: %s" % error)
    return [path for code, path in entries if code == "??"]


def changed_file_sets(root, config, state, gate):
    """(comparison point, tracked, untracked): the project-relative paths, with forward slashes and sorted, of
    the files this run changed. `tracked` holds tracked changes against the comparison point
    (`changed_files_base`), staged and unstaged, without deleted files; `untracked` holds untracked files that
    were not already untracked when the run started (`preexistingUntracked`). .claude/specloop/ is left out.
    The comparison point is EMPTY_TREE in a repository with no commits. Raises ChangedFilesError when git cannot
    answer. Holds no lock."""
    ok, prefix = git(root, config, "rev-parse", "--show-prefix")
    if not ok:
        raise ChangedFilesError("git rev-parse --show-prefix failed: %s" % prefix)
    point = changed_files_base(state, gate)
    if point == "HEAD" and not git(root, config, "rev-parse", "--verify", "--quiet", "HEAD")[0]:
        point = EMPTY_TREE  # no commits yet: everything staged counts as changed
    ok, out = git(root, config, "diff", "--name-only", "--diff-filter=d", "-z", point, "--", raw=True)
    if not ok:
        raise ChangedFilesError("git diff %s failed: %s" % (point[:12], out.strip()))
    tracked = set(p for p in out.split("\0") if p)
    untracked = set(untracked_files(root, config))
    own_dir = prefix + _rel() + "/"
    preexisting = set(state.get("preexistingUntracked", []))

    def project_paths(found):
        return sorted(p[len(prefix):] for p in found - preexisting if p.startswith(prefix) and not p.startswith(own_dir))
    return point, project_paths(tracked), project_paths(untracked - tracked)


def changed_files(root, config, state, gate):
    """Project-relative paths, with forward slashes and sorted, of the files this run changed, for the
    placeholders {changed_files} and {changed_files_file}: the tracked and untracked files of
    `changed_file_sets`, narrowed by the gate's `changedGlob` patterns. Raises ChangedFilesError when git cannot
    answer. Holds no lock."""
    _, tracked, untracked = changed_file_sets(root, config, state, gate)
    paths = sorted(tracked + untracked)
    patterns = gate.get("changedGlob")
    if patterns:
        paths = [p for p in paths if any(fnmatch.fnmatchcase(p, pattern) for pattern in patterns)]
    return paths


def changed_files_file_path(name, directory=QUALITY_DIR):
    return _rel("run", directory, name + ".files")


def write_changed_files_file(root, name, paths, directory=QUALITY_DIR):
    path = os.path.join(root, *changed_files_file_path(name, directory).split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("".join(p + "\n" for p in paths))


def _unrunnable(state, name, started, result, reason, text):
    """(None, record, log text) for a gate that does not run because of its changed-file set."""
    record = gate_record(state, name, result, None, time.monotonic() - started, reason=reason)
    return None, record, "[specloop] %s\n" % text


def expand_changed_files(root, config, state, name, gate, directory=QUALITY_DIR):
    """Fill {changed_files} and {changed_files_file} in the gate's command. Return (command, record, output):
    for a gate that can run, the expanded command and no record; otherwise the command is None and the record
    is `skipped` (no changed files) or `broken` (git failed, or the list is too long for a command line), with
    the text for its log. A command with neither placeholder is returned as it is. {changed_files_file} lives in
    run/<directory>/. Never raises."""
    command = gate["command"]
    uses_list, uses_file = (p in command for p in ("{changed_files}", "{changed_files_file}"))
    if not (uses_list or uses_file):
        return command, None, None
    started = time.monotonic()
    try:
        paths = changed_files(root, config, state, gate)
        if paths and uses_file:
            write_changed_files_file(root, name, paths, directory)
    except (ChangedFilesError, OSError) as e:
        reason = "the changed files cannot be determined: %s" % (str(e) or e.__class__.__name__)
        return _unrunnable(state, name, started, "broken", reason, reason)
    if not paths:
        reason = "no changed files%s" % (" match changedGlob" if gate.get("changedGlob") else "")
        return _unrunnable(state, name, started, "skipped", reason, "skipped: %s; the command did not run" % reason)
    listing = " ".join(shlex.quote(p) for p in paths)
    if uses_list and len(listing) > MAX_CHANGED_FILES_CHARS:
        reason = ("{changed_files} would be %d characters long, above the limit of %d; use {changed_files_file} "
                  "(a file with one path per line) in the command instead" % (len(listing), MAX_CHANGED_FILES_CHARS))
        return _unrunnable(state, name, started, "broken", reason, reason)
    command = command.replace("{changed_files_file}", shlex.quote(changed_files_file_path(name, directory)))
    return command.replace("{changed_files}", listing), None, None


def invalid_gate_record(root, state, name, errors):
    """The broken record of a gate whose definition is invalid; its command does not run."""
    reason = "invalid definition: %s" % "; ".join(errors)
    write_gate_log(root, name, ("[specloop] the gate did not run: %s\n" % reason).encode("utf-8"))
    return gate_record(state, name, "broken", None, 0, reason=reason)


def broken_outcome(records, paused_for, outputs=None):
    """The outcome of a Stop whose gates could not give an answer. `records` are every gate that ran or was
    judged; the details name each broken gate and its reason. `outputs` maps gate names to their output."""
    broken = [r for r in records if r["result"] == "broken"]
    if broken:
        lines = ["Quality gate '%s' is broken: %s" % (r["name"], r["reason"]) for r in broken]
    else:
        lines = ["The quality configuration is broken: %s" % paused_for["reason"]]
    details = "\n".join(lines)
    return {"result": "broken", "details": details, "full": details, "quality": records, "pausedFor": paused_for,
            "qualityOutputs": outputs or {}}


def _gate_exit(record):
    if record.get("protection"):
        return "protection"
    if record.get("timedOut"):
        return "timed out"
    if record.get("ranOn") == "github":
        return "no result from GitHub" if record.get("result") == "broken" else "failed on GitHub"
    if record["exitCode"] is None:
        return "could not be run"
    return "exit code %d" % record["exitCode"]


def _shares(lengths, budget):
    """Split budget over texts of the given lengths: short texts take what they need, long ones share the rest."""
    shares = [0] * len(lengths)
    remaining = max(budget, 0)
    order = sorted(range(len(lengths)), key=lambda i: lengths[i])
    for done, i in enumerate(order):
        shares[i] = min(lengths[i], remaining // (len(order) - done))
        remaining -= shares[i]
    return shares


def _clip_tail(text, size):
    if len(text) <= size:
        return text
    return TRUNCATED + text[len(text) - (size - len(TRUNCATED)):] if size > len(TRUNCATED) else ""


class LogFromStart(str):
    """A job log that begins at the match of `logFrom`: the start is what matters, so clipping keeps it."""


def _clip_body(body, size):
    """The start of a LogFromStart, the end of any other text."""
    if len(body) <= size or not isinstance(body, LogFromStart):
        return _clip_tail(body, size)
    mark = "\n" + TRUNCATED.rstrip("\n")
    return body[:size - len(mark)] + mark if size > len(mark) else ""


class GateOutput(str):
    """A gate output whose `parts`, (title, body) pairs, are clipped each on its own."""

    parts: list

    def __new__(cls, parts):
        output = super().__new__(cls, "".join(title + body for title, body in parts) + "\n")
        output.parts = parts
        return output


def clip_output(output, size):
    """The end of a gate's output, in at most `size` characters and without the last line break. The failed jobs
    of a GitHub gate share the size, so that a long one cannot hide another; a LogFromStart keeps its start."""
    text = output.rstrip("\n")
    parts = getattr(output, "parts", None)
    if parts is None or len(text) <= size:
        return _clip_tail(text, size)
    shares = _shares([len(body) for _, body in parts], size - sum(len(title) for title, _ in parts))
    return "".join(title + _clip_body(body, share) for (title, body), share in zip(parts, shares))[:size]


def gate_failure(config, runs):
    """(details, full) for a gate run with failed block gates. `runs` is a list of (record, output). The first
    line names every failed gate; details stay within maxOutputChars, full holds every output complete."""
    gates = quality_gates(config)
    failed = [(r, o) for r, o in runs if r["result"] == "fail"]
    warned = [(r, o) for r, o in runs if r["result"] == "warn"]
    first = "Quality gates failed: %s\n" % ", ".join(r["name"] for r, _ in failed)
    first += "The complete output of each gate is in %s.\n" % _rel("run", QUALITY_DIR, "<gate>.log")
    sections = []
    for record, output in failed + warned:
        if record["result"] == "warn":
            title = "\n### %s (%s; a warning, it does not block)\n" % (record["name"], _gate_exit(record))
        else:
            title = "\n### %s (%s)\n" % (record["name"], _gate_exit(record))
        hint = (gates.get(record["name"]) or {}).get("hint")
        if isinstance(hint, str) and hint:
            title += "Hint: %s\n" % hint
        sections.append((title, output))
    full = first + "".join(title + output.rstrip("\n") + "\n" for title, output in sections)
    limit = config.get("maxOutputChars", 4000)
    fixed = len(first) + sum(len(title) + 1 for title, _ in sections)
    shares = _shares([len(output.rstrip("\n")) for _, output in sections], limit - fixed)
    details = first + "".join(title + clip_output(output, share) + "\n"
                              for (title, output), share in zip(sections, shares))
    return details[:limit], full


def gate_pass_details(details, runs):
    """The check's details plus a note on the gates that passed and those that only warned."""
    passed = [r["name"] for r, _ in runs if r["result"] == "pass"]
    warned = ["%s (%s, see %s)" % (r["name"], _gate_exit(r), _rel("run", QUALITY_DIR, r["name"] + ".log"))
              for r, _ in runs if r["result"] == "warn"]
    notes = []
    if passed:
        notes.append("quality gates passed: %s" % ", ".join(passed))
    if warned:
        notes.append("quality gate warnings: %s" % ", ".join(warned))
    return "; ".join([details] + notes)


def _outputs_of(runs):
    return {record["name"]: output for record, output in runs}


UNREADABLE = "unreadable"  # stands for the hash of a protected file that cannot be read
FINGERPRINT_CHUNK = 1 << 16
MAX_LISTED_PATHS = 20
MAX_HIT_CHARS = 200
BINARY_SNIFF_BYTES = 8000
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _sha256_file(path):
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(FINGERPRINT_CHUNK), b""):
                digest.update(chunk)
    except OSError:
        return UNREADABLE
    return digest.hexdigest()


def protect_key(entry):
    """A `protect` entry as a project-relative path with forward slashes and no trailing slash."""
    key = posixpath.normpath(entry.strip().replace("\\", "/"))
    return key[2:] if key.startswith("./") else key


def protected_entries(config):
    """The distinct `protect` entries of every gate, as `protect_key`s in declared order."""
    keys: list = []
    for gate in quality_gates(config).values():
        entries: Any = gate.get("protect") if isinstance(gate, dict) else None
        if _string_list(entries):
            keys.extend(k for k in dict.fromkeys(protect_key(e) for e in entries) if k not in keys)
    return keys


def is_protected_path(config, rel):
    """True when the project-relative path `rel` is a `protect` entry of any gate or lies under one."""
    if not rel:
        return False
    rel = os.path.normcase(rel).replace("\\", "/")
    for key in protected_entries(config):
        key = os.path.normcase(key).replace("\\", "/")
        if key in ("", ".", "..") or key.startswith("../"):
            continue
        if rel == key or rel.startswith(key + "/"):
            return True
    return False


# The patterns also match a quoted argument: the shell removes the quotes before the engine reads it.
# `--typed` marks the `!` line of /quality; it must not hide the form after it.
_QUALITY_CALL = r"""quality["']?\s+["']?(?:--typed["']?\s+["']?)?"""
GUARDED_COMMANDS = re.compile(r"""run\.sh["']?\s+["']?(?:advance\b|%saccept\b)""" % _QUALITY_CALL)
MODE_COMMAND = re.compile(r"""run\.sh["']?\s+["']?%smode\b""" % _QUALITY_CALL)


def protected_fingerprint(root, key):
    """{project-relative path: SHA-256, or None when the path is missing} for one protect entry. A directory is
    walked recursively and contributes each file in it; a missing entry contributes itself with None."""
    full = os.path.join(root, *key.split("/"))
    if not os.path.isdir(full):
        return {key: _sha256_file(full) if os.path.isfile(full) else None}
    found = {}
    for dirpath, dirnames, filenames in os.walk(full):
        dirnames.sort()
        for file_name in sorted(filenames):
            path = os.path.join(dirpath, file_name)
            found[key + "/" + os.path.relpath(path, full).replace(os.sep, "/")] = _sha256_file(path)
    return found


def _without_nulls(value):
    if isinstance(value, dict):
        return dict((k, _without_nulls(v)) for k, v in value.items() if v is not None)
    if isinstance(value, list):
        return [_without_nulls(v) for v in value]
    return value


def quality_block_fingerprint(config):
    """SHA-256 of the merged quality block with null values removed, so a gate set to null in config.local.json
    and a gate that was never declared are the same. `mode` is left out, as are the `github` keys that hold their
    default, so a run keeps the fingerprint an older kit stored."""
    block = _without_nulls(quality_block(config))
    block.pop("mode", None)
    github = block.get("github")
    if isinstance(github, dict):
        github = {k: v for k, v in github.items()
                  if not (k in GITHUB_DEFAULTS and type(v) is type(GITHUB_DEFAULTS[k]) and v == GITHUB_DEFAULTS[k])}
        block["github"] = github
        if not github:
            del block["github"]
    text = json.dumps(block, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def quality_fingerprints(root, config):
    """What state.qualityFingerprints holds: the fingerprint of the quality block and, per protected path of any
    gate, the hash of each file. The work grows with the size of the protected trees. Holds no lock. Returns None
    when it cannot be computed, and never raises."""
    try:
        return {"quality": quality_block_fingerprint(config),
                "protected": dict((key, protected_fingerprint(root, key)) for key in protected_entries(config))}
    except Exception as e:
        print("[specloop] could not fingerprint the quality gates: %s" % (str(e) or e.__class__.__name__),
              file=sys.stderr)
        return None


def stored_fingerprints(state):
    stored = state.get("qualityFingerprints")
    return stored if isinstance(stored, dict) else {}


def quality_block_changed(config, state):
    """True when the merged quality block differs from the one fingerprinted at the run's first /go."""
    before = stored_fingerprints(state).get("quality")
    return isinstance(before, str) and before != quality_block_fingerprint(config)


def _path_changes(before, current):
    """Lines `path (changed|created|deleted)` for the files whose hash differs between two {path: hash or None}
    maps."""
    lines = []
    for path in sorted(set(before) | set(current)):
        old, new = before.get(path), current.get(path)
        if old != new:
            lines.append("%s (%s)" % (path, "created" if old is None else "deleted" if new is None else "changed"))
    return lines


def protected_changes(root, state, gate):
    """Lines naming the files in the gate's `protect` paths that differ from the stored fingerprints: changed,
    created (a missing file or a new file in a protected directory) or deleted. Paths whose entry was not
    fingerprinted are not compared, because a changed quality block fails the gate on its own."""
    entries: Any = gate.get("protect") if isinstance(gate, dict) else None
    stored: Any = stored_fingerprints(state).get("protected")
    if not (_string_list(entries) and isinstance(stored, dict)):
        return []
    lines: list = []
    for key in dict.fromkeys(protect_key(e) for e in entries):
        before = stored.get(key)
        if isinstance(before, dict):
            lines.extend(_path_changes(before, protected_fingerprint(root, key)))
    return lines


def fingerprint_changes(before, after):
    """(protected path lines, quality block changed) between two fingerprint dicts, as state.qualityFingerprints
    holds them. An entry that only one side fingerprinted is not compared, as in `protected_changes`."""
    before_protected, after_protected = before.get("protected"), after.get("protected")
    paths = []
    if isinstance(before_protected, dict) and isinstance(after_protected, dict):
        for key, old in before_protected.items():
            new = after_protected.get(key)
            if isinstance(old, dict) and isinstance(new, dict):
                paths.extend(_path_changes(old, new))
    old_block = before.get("quality")
    return paths, isinstance(old_block, str) and old_block != after.get("quality")


def forbid_entries(gate):
    """The gate's `forbid` entries as (compiled pattern, glob list or None, message or None). An entry that is
    not valid is left out: validation reports it."""
    entries = []
    forbid = gate.get("forbid") if isinstance(gate, dict) else None
    for entry in forbid if isinstance(forbid, list) else []:
        pattern: Any = None
        if isinstance(entry, dict):
            pattern, globs, message = entry.get("pattern"), entry.get("glob"), entry.get("message")
        else:
            pattern, globs, message = entry, None, None
        try:
            compiled = re.compile(pattern)
        except (re.error, TypeError):
            continue
        entries.append((compiled, globs if _string_list(globs) else None, message if isinstance(message, str) else None))
    return entries


def _one_line(text):
    return " ".join(text.split())


def quality_gates_text(config, state):
    """The {quality_gates} placeholder: a Markdown list of the gates that run in the current phase and step, then
    the protected paths and the forbidden patterns with their messages. Empty when no gate applies. Never raises."""
    try:
        return _quality_gates_text(config, state)
    except Exception as e:
        print("[specloop] could not list the quality gates: %s" % (str(e) or e.__class__.__name__), file=sys.stderr)
        return ""


def _quality_gates_text(config, state):
    selected = [(name, gate) for name, gate in selected_gates(config, state) if isinstance(gate, dict)]
    if not selected:
        return ""
    lines = ["### Quality gates", "",
             "These gates run when you finish your turn. A `block` gate that fails sends you back; a `warn` gate "
             "only warns, and the reviewer sees the warning.", ""]
    for name, gate in selected:
        command = gate.get("command")
        level = str(gate.get("level") if gate.get("level") in GATE_LEVELS else "block")
        if gate_place(gate, current_mode(config, state)) == "github":
            level += ", runs on GitHub"
        line = "- `%s` (%s)" % (name, level)
        if isinstance(command, str) and command.strip():
            line += ": `%s`" % _one_line(command)
        hint = gate.get("hint")
        if isinstance(hint, str) and hint.strip():
            line += ". Hint: %s" % _one_line(hint)
        lines.append(line)
    protected = [k for k in protected_entries(config) if k not in ("", ".", "..") and not k.startswith("../")]
    if protected:
        lines += ["", "Protected paths, which you may not change (edits are denied; only a person can allow a "
                      "change, with `%s accept`): %s" % (cmd_name(config, "quality"),
                                                          ", ".join("`%s`" % k for k in protected))]
    forbidden = []
    for name, gate in selected:
        for compiled, globs, message in forbid_entries(gate):
            line = "- `%s`" % compiled.pattern
            if globs:
                line += " in %s" % ", ".join("`%s`" % g for g in globs)
            line += " (gate `%s`)" % name
            if message and message.strip():
                line += ": %s" % _one_line(message)
            forbidden.append(line)
    if forbidden:
        lines += ["", "Forbidden patterns, which fail the gate when you add a matching line:", ""] + forbidden
    return "\n".join(lines)


def _parse_added_lines(diff):
    """[(line number, text)] of the lines a `git diff --unified=0` of one file adds, numbered by the hunk headers."""
    added, number = [], None
    for line in diff.split("\n"):
        if line.startswith("@@"):
            match = HUNK_HEADER.match(line)
            number = int(match.group(1)) if match else None
        elif number is not None and line.startswith("+"):
            added.append((number, line[1:].rstrip("\r")))
            number += 1
    return added


def added_lines(root, config, state, gate):
    """[(project-relative path, line number, text)] of the lines this run added, from the changed-file set of
    `changed_file_sets` (the gate's `changedGlob` does not narrow it): `git diff --unified=0` against the
    comparison point for tracked files, and the whole text of untracked files that were not already untracked
    when the run started. Binary files are skipped. Raises ChangedFilesError when git cannot answer. Holds no
    lock."""
    point, tracked, untracked = changed_file_sets(root, config, state, gate)
    found: list = []
    for path in tracked:
        ok, out = git(root, config, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--no-renames",
                      point, "--", path, raw=True)
        if not ok:
            raise ChangedFilesError("git diff %s failed for %s: %s" % (point[:12], path, out.strip()))
        found.extend((path, number, text) for number, text in _parse_added_lines(out))
    for path in untracked:
        try:
            with open(os.path.join(root, *path.split("/")), "rb") as f:
                raw = f.read()
        except OSError:
            continue  # gone, a directory or unreadable: there is no text to scan
        if b"\0" in raw[:BINARY_SNIFF_BYTES]:
            continue
        text = raw.decode("utf-8", errors="replace")
        found.extend((path, number, line.rstrip("\r")) for number, line in enumerate(text.split("\n"), 1))
    return found


def forbid_hit_hash(path, text):
    """The hash by which an accepted hit is recorded in state.qualityAccepted: SHA-256 of the project-relative
    path, a NUL character and the text of the line (without its line ending)."""
    return hashlib.sha256((path + "\0" + text).encode("utf-8", errors="replace")).hexdigest()


def accepted_hits(state):
    accepted = state.get("qualityAccepted")
    return set(h for h in accepted if isinstance(h, str)) if isinstance(accepted, (list, dict)) else set()


def forbid_hits(root, config, state, gate, include_accepted=False, lines=None):
    """The added lines that match the gate's `forbid` entries, as dicts with path, line, text, message, pattern
    and hash, in file and line order (a line that matches two entries is listed for each). A hit whose hash is
    in state.qualityAccepted is left out unless `include_accepted` is true. `lines` are the added lines to scan
    when the caller has them already. Raises ChangedFilesError when git cannot answer. Holds no lock."""
    entries = forbid_entries(gate)
    if not entries:
        return []
    if lines is None:
        lines = added_lines(root, config, state, gate)
    accepted = set() if include_accepted else accepted_hits(state)
    hits = []
    for path, number, text in lines:
        digest = None
        for compiled, globs, message in entries:
            if globs and not any(fnmatch.fnmatchcase(path, g) for g in globs):
                continue
            if not compiled.search(text):
                continue
            digest = digest or forbid_hit_hash(path, text)
            if digest in accepted:
                continue
            hits.append({"path": path, "line": number, "text": text, "message": message,
                         "pattern": compiled.pattern, "hash": digest})
    return hits


def forbid_text(hits):
    """The report of forbid hits: one `path:line: text` per hit, with the entry's message under it."""
    lines = []
    for hit in hits[:MAX_LISTED_PATHS]:
        text = hit["text"].strip()
        if len(text) > MAX_HIT_CHARS:
            text = text[:MAX_HIT_CHARS] + "..."
        lines.append("%s:%d: %s%s" % (hit["path"], hit["line"], text, "\n  " + hit["message"] if hit["message"] else ""))
    if len(hits) > len(lines):
        lines.append("... and %d more" % (len(hits) - len(lines)))
    return "Forbidden patterns were added since the comparison point:\n" + "\n".join("- " + ln for ln in lines)


def protection_record(state, name, result, reason, started):
    return gate_record(state, name, result, None, time.monotonic() - started, reason=reason, protection=True)


def _listing(lines):
    shown = lines[:MAX_LISTED_PATHS]
    if len(lines) > len(shown):
        shown.append("... and %d more" % (len(lines) - len(shown)))
    return "\n".join("- " + line for line in shown)


def protection_text(config, what, lines):
    return "%s\n%s" % (what, _listing(lines))


def protection_footer(config, what):
    return ("The gate's command did not run. %s Only a person can allow the change, by running %s accept."
            % (what, cmd_name(config, "quality")))


def block_changed_runs(root, config, state, selected):
    """(record, output) for every selected gate, all `fail` whatever their level, when the quality block changed
    since the run started. No command runs."""
    text = ("The quality configuration (config.json or config.local.json) changed since the run started, so a "
            "gate may have been weakened. The gate's command did not run. Only a person can allow the change, by "
            "running %s accept." % cmd_name(config, "quality"))
    runs = []
    for name, _ in selected:
        started = time.monotonic()
        write_gate_log(root, name, ("[specloop] %s\n" % text).encode("utf-8"))
        runs.append((protection_record(state, name, "fail", "the quality configuration changed", started), text))
    return runs


def protection_run(root, config, state, name, gate):
    """(record, output) for a gate whose protected files changed or to which forbidden lines were added, or None
    when neither happened. Its command does not run; the failure is at the gate's level. Git failing makes the
    gate broken, because the agent cannot fix it."""
    started = time.monotonic()
    changes = protected_changes(root, state, gate)
    try:
        hits = forbid_hits(root, config, state, gate)
    except (ChangedFilesError, OSError) as e:
        reason = "the added lines cannot be determined: %s" % (str(e) or e.__class__.__name__)
        write_gate_log(root, name, ("[specloop] %s\n" % reason).encode("utf-8"))
        return protection_record(state, name, "broken", reason, started), reason
    if not (changes or hits):
        return None
    parts, reasons, restore = [], [], []
    if changes:
        parts.append(protection_text(config, "Protected files changed since the run started:", changes))
        reasons.append("protected files changed: %s" % ", ".join(changes[:5]))
        restore.append("Restore the files.")
    if hits:
        parts.append(forbid_text(hits))
        reasons.append("forbidden lines added: %s" % ", ".join("%s:%d" % (h["path"], h["line"]) for h in hits[:5]))
        restore.append("Remove the lines.")
    text = "\n".join(parts + [protection_footer(config, " ".join(restore))])
    write_gate_log(root, name, ("[specloop] %s\n" % text).encode("utf-8"))
    result = "warn" if gate.get("level", "block") == "warn" else "fail"
    record = protection_record(state, name, result, "; ".join(reasons), started)
    if hits:
        record["forbidden"] = len(hits)
    return record, text


def baseline_phase(config, state):
    """True in the last planning phase, where ratchet values are measured: `plan` in single mode, the feature's
    planning phase in feature mode. Never feature-replan, and never a graph that has neither."""
    if in_replan(config, state):
        return False
    return is_plan_phase(config, state) if is_feature(state) else state["phase"] == "plan"


def measure_baselines(root, config, state, outcome):
    """On the Stop that passes the last planning phase, measure every ratchet gate that has no baseline yet.
    Planning leaves the source untouched, so the values are those from before the run's first edit. Holds no
    lock; the values go into state.qualityBaseline in apply_gate. Returns the outcome with `qualityBaseline`
    ({gate: value}) added, or a broken outcome when a value cannot be read. The measurements share the time
    budget of the Stop. A gate whose command lists changed files, and finds none, is not measured."""
    if unreadable_quality(config):
        return outcome
    have = baseline_values(state)
    pending = [(name, gate) for name, gate in quality_gates(config).items()
               if is_ratchet_gate(config, gate) and _metric_number(have.get(name)) is None]
    invalid = gate_definition_errors(root, config, pending, state) if pending else {}
    pending = [(name, gate) for name, gate in pending if name not in invalid]  # run as broken in implement
    if not pending:
        return outcome
    measured: dict = {}
    runs: list = []
    budget = quality_budget(root, config)
    started = _clock()
    for name, gate in pending:
        command, record, output = expand_changed_files(root, config, state, name, gate)
        if record:
            write_gate_log(root, name, output.encode("utf-8"))
            if record["result"] == "skipped":
                continue
        else:
            record, output = run_quality_gate(root, config, state, name, gate, budget - (_clock() - started),
                                              command, measure=True)
        if record["result"] == "broken":
            record["reason"] = "the baseline could not be measured before the first edit: %s" % record["reason"]
            runs.append((record, output))
            broken = broken_outcome([r for r, _ in runs], {"gate": name, "reason": record["reason"]},
                                    _outputs_of(runs))
            return dict(broken, qualityBaseline=measured)
        runs.append((record, output))
        measured[name] = record["metric"]
    return dict(outcome, qualityBaseline=measured) if measured else outcome


_UNSET = object()
TREE_KEY_EXCLUDES = ("**/.claude/specloop/run/**", "**/.claude/specloop/state.*", "**/.claude/specloop/update.*")
SNAPSHOT_NAME = "specloop"
SNAPSHOT_EMAIL = "specloop@localhost"
SNAPSHOT_MESSAGE = "specloop snapshot"


@contextlib.contextmanager
def index_copy(index):
    """An environment whose GIT_INDEX_FILE is a temporary copy of the index file `index`, so that git can stage
    without touching the real one. The copy keeps the modification time: git compares it with the times of the
    files, and with a newer one it can miss a change that kept the size and time of a file."""
    fd, temp = tempfile.mkstemp(prefix="specloop-index-")
    os.close(fd)
    try:
        os.remove(temp)
        if os.path.isfile(index):
            shutil.copy2(index, temp)
        yield dict(os.environ, GIT_INDEX_FILE=temp)
    finally:
        try:
            os.remove(temp)
        except OSError:
            pass


def tree_key(root, config):
    """A hash of the working tree: HEAD plus the content of every tracked change and every untracked file that
    git does not ignore, except specloop's own run state. None when it cannot be computed (no git repository, a
    git failure): a gate then always runs. Never raises, and never touches the real index."""
    timeout = config.get("feature", {}).get("gitTimeoutSec", 60)

    def run(args, env=None):
        proc = run_limited(["git"] + args, timeout, cwd=root, env=env)
        if proc.timed_out:
            raise subprocess.TimeoutExpired("git", timeout)
        return proc.stdout.decode("utf-8", errors="replace").strip() if proc.returncode == 0 else None

    try:
        head = run(["rev-parse", "--verify", "-q", "HEAD"]) or "no-commit"
        index = run(["rev-parse", "--path-format=absolute", "--git-path", "index"])
        if not index:
            return None
        excludes = [":(exclude,glob)%s" % pattern for pattern in TREE_KEY_EXCLUDES]
        with index_copy(index) as env:
            if run(["add", "-A", "--", ":/"] + excludes, env) is None:
                return None
            tree = run(["write-tree"], env)
        if not tree:
            return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return hashlib.sha256(("%s\n%s" % (head, tree)).encode("utf-8")).hexdigest()


def gate_key(name, gate, command, tree, github=None):
    """The key a passing result is reused under: gate name, gate definition, the command that runs and the
    content hash of the working tree. `github` is (workflow, remote) for a gate that runs on GitHub, so that a
    pass is never reused in the other place. None when the tree has no hash."""
    if tree is None:
        return None
    parts = [name, gate, command or gate.get("command")]
    if github:
        parts.append(["github", *github])
    definition = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256((definition + "\n" + tree).encode("utf-8")).hexdigest()


def reused_gate_run(root, state, name, key):
    """(record, output) of a stored pass for this key, or None. A failed, warned, broken or missing result, or a
    different key, never matches."""
    results = state.get("qualityResults")
    prior = results.get(name) if isinstance(results, dict) else None
    if key is None or not isinstance(prior, dict) or prior.get("result") != "pass" or prior.get("key") != key:
        return None
    record = gate_record(state, name, "pass", prior.get("exitCode"), 0, key=key, reused=True)
    for extra in ("metric", "baseline", "ranOn", "url"):
        if extra in prior:
            record[extra] = prior[extra]
    try:
        with open(gate_log_path(root, name), encoding="utf-8", errors="replace") as f:
            output = f.read()
    except OSError:
        output = ""
    return record, output


def _fail_fast(config):
    return quality_block(config).get("failFast") is True


def _ends_gates(config, record):
    """True when no further gate runs, or is waited for, after this record."""
    return record["result"] == "broken" or (record["result"] == "fail" and _fail_fast(config))


def _local_gate_run(root, config, state, name, gate, tree, budget_left):
    """(record, output) of a gate that runs here, or of an earlier pass of it. `tree` and `budget_left` are
    functions, so that they are asked only when needed."""
    command, record, output = expand_changed_files(root, config, state, name, gate)
    if record:
        write_gate_log(root, name, output.encode("utf-8"))
        return record, output
    key = gate_key(name, gate, command, tree())
    reused = reused_gate_run(root, state, name, key)
    if reused:
        return reused
    record, output = run_quality_gate(root, config, state, name, gate, budget_left(), command,
                                      _metric_number(baseline_values(state).get(name)))
    if key is not None:
        record["key"] = key
    return record, output


def _github_gate_run(root, config, state, session, name, gate, decision, url, duration):
    """(record, output) of a gate that the session decided. The output, which the caller writes as the gate's log,
    names the run and what the snapshot left out, and holds the output of each failed job."""
    lines, reason = [], decision.reason
    if url:
        lines.append("Run: %s" % url)
    if session.left_out:
        lines.append("Left out of the snapshot, untracked since before the run: %s" % ", ".join(session.left_out))
    for job in decision.not_started:
        notes = ["%s did not start: %s" % (job.get("name"), " ".join(m.split())) for m in session.annotations(job)]
        if decision.outcome == "none":
            reason = "; ".join([reason] + notes)
        else:
            lines += notes
    jobs = [("\n\n### Job %s\n" % job.get("name"), session.job_log(job, gate["github"].get("logFrom")))
            for job in decision.failed]
    if decision.outcome == "none":
        result = "broken"
        lines.append("[specloop] %s" % reason)
    elif decision.outcome == "fail":
        result = "warn" if gate.get("level", "block") == "warn" else "fail"
    else:
        result = "pass"
    record = gate_record(state, name, result, None, duration, ranOn="github")
    if url:
        record["url"] = url
    if result == "broken":
        record["reason"] = reason
    return record, GateOutput([("", "\n".join(lines))] + jobs)


FALLBACK_OUTPUT = "[specloop] the command, run here:\n"


def _fallback_gate_run(root, name, run, unanswered, notes, directory=QUALITY_DIR):
    """(record, output) of a GitHub gate that got no result and ran its command here instead. `run` is that of the
    command, `unanswered` the broken (record, output) from GitHub and `notes` those of the session."""
    record, output = run
    if record.get("reused"):
        output = output.split(FALLBACK_OUTPUT, 1)[-1]  # not the reason of an earlier Stop
    reason = unanswered[0]["reason"]
    record["githubReason"] = reason
    if unanswered[0].get("url"):
        record["lastUrl"] = unanswered[0]["url"]
    if record["result"] == "broken":
        record["reason"] = "GitHub gave no result (%s), and the command gave none here: %s" % (reason, record["reason"])
    output = "[specloop] GitHub gave no result: %s\n%s%s%s%s" % (reason, unanswered[1], notes, FALLBACK_OUTPUT, output)
    write_gate_log(root, name, output.encode("utf-8", "replace"), directory)
    return record, output


def _split_gate_runs(root, config, state, selected, remote, tree, budget):
    """The (record, output) pairs, in declared order, of a Stop on which the gates named in `remote` run on
    GitHub and the others here, at the same time. With onUnavailable "local", a GitHub gate without a result runs
    here after the waiting. A gate that the end of the Stop left without a result has no pair. Also returns the record
    of the gate that broke first, or None."""
    results: Any = {}
    broken: list = []
    unanswered: Any = {}  # the output of each GitHub gate without a result; its log waits for settle()
    deferred: Any = {}  # the run of each GitHub gate without a result that runs here instead
    session_notes = ""
    started = _clock()

    def add(name, run):
        results[name] = run
        if run[0]["result"] == "broken":
            broken.append(run[0])
        return _ends_gates(config, run[0])

    def settle():
        """With failFast a failure ends the Stop, so a GitHub gate without a result by then is not broken: it gets
        no record, and keeps its earlier result and log."""
        failed = _fail_fast(config) and any(run[0]["result"] == "fail" for run in results.values())
        for name, output in unanswered.items():
            if failed:
                broken.remove(results.pop(name)[0])
            else:
                write_gate_log(root, name, output.encode("utf-8", "replace"))

    def finished():
        return [results[n] for n, _ in selected if n in results], broken[0] if broken else None

    # Every protection check comes before the push.
    ended = False
    for name, gate in selected:
        protected = protection_run(root, config, state, name, gate)
        if protected:
            ended = add(name, protected)
            if ended:
                break
    if ended:
        return finished()

    settings = dict(GITHUB_DEFAULTS, **quality_block(config).get("github", {}))
    needed, keys = [], {}
    for name, gate in selected:
        if name in remote and name not in results:
            place = (gate["github"].get("workflow") or settings.get("workflow"), settings["remote"])
            keys[name] = gate_key(name, gate, None, tree(), place)
            reused = reused_gate_run(root, state, name, keys[name])
            if reused:
                results[name] = reused
            else:
                needed.append((name, gate))
    session = GithubSession(root, config, state) if needed else None

    def report(name, decision, url):
        run = _github_gate_run(root, config, state, session, name, dict(needed)[name], decision, url,
                               _clock() - started)
        if keys[name] is not None:
            run[0]["key"] = keys[name]
        if run[0]["result"] == "broken" and settings["onUnavailable"] == "local":
            deferred[name] = run
            return False
        if run[0]["result"] == "broken":
            unanswered[name] = run[1]
        else:
            write_gate_log(root, name, run[1].encode("utf-8", "replace"))
        return add(name, run)

    def budget_left():
        return budget - (_clock() - started) - (session.reserve if session else 0)

    try:
        if session:
            try:
                session.start(needed, started + budget)
            except RefusedPrefix as e:
                for name, _ in needed:
                    write_gate_log(root, name, ("[specloop] %s\n" % e.reason).encode("utf-8"))
                    add(name, (gate_record(state, name, "broken", None, 0, reason=e.reason), e.reason))
                return finished()
        for name, gate in selected:
            if name not in remote and name not in results:
                if add(name, _local_gate_run(root, config, state, name, gate, tree, budget_left)):
                    return finished()
        if session:
            session.wait(report)
    finally:
        if session:
            notes = session.close()
            settle()  # before the notes, which are added to the logs
            session_notes = "".join("[specloop] %s\n" % note for note in notes)
            for name, _ in needed if notes else ():
                if name not in deferred:  # its fallback writes them at the top of its own log
                    append_gate_log(root, name, session_notes)
    # The session is closed, so the time that it kept for that is free.
    for name, gate in selected:
        if name in deferred:
            if any(_ends_gates(config, run[0]) for run in results.values()):
                break
            run = _local_gate_run(root, config, state, name, gate, tree, lambda: budget - (_clock() - started))
            add(name, _fallback_gate_run(root, name, run, deferred[name], session_notes))
    return finished()


def run_quality_gates(root, config, state, outcome):
    """Run the gates of the current phase after its check passed, with no lock. Return the outcome to record.

    Definitions are checked first: an invalid gate is broken and no command runs. The first gate that breaks
    while running ends the run of gates, because the run pauses and every gate runs again after /sl-go."""
    if planning_phase(config, state):
        return measure_baselines(root, config, state, outcome) if baseline_phase(config, state) else outcome
    unreadable = unreadable_quality(config)
    if unreadable:
        return broken_outcome([], {"reason": "invalid quality configuration: %s" % unreadable})
    selected = selected_gates(config, state)
    if not selected:
        return outcome
    invalid = gate_definition_errors(root, config, selected, state)
    if invalid:
        records = [invalid_gate_record(root, state, name, errors) for name, errors in invalid.items()]
        return broken_outcome(records, {"gate": records[0]["name"], "reason": records[0]["reason"]})
    if quality_block_changed(config, state):
        runs = block_changed_runs(root, config, state, selected)
        details, full = gate_failure(config, runs)
        return {"result": "fail", "details": details, "full": full, "quality": [r for r, _ in runs],
                "qualityOutputs": _outputs_of(runs)}
    budget = quality_budget(root, config)
    hashed: Any = _UNSET

    def tree():
        nonlocal hashed
        if hashed is _UNSET:
            hashed = tree_key(root, config)
        return hashed

    mode = effective_mode(root, config, state)[0]
    remote = [name for name, gate in selected if gate_place(gate, mode) == "github"]
    broken = None
    if remote:
        runs, broken = _split_gate_runs(root, config, state, selected, remote, tree, budget)
    else:
        runs = []
        started = _clock()
        for name, gate in selected:
            run = protection_run(root, config, state, name, gate) or _local_gate_run(
                root, config, state, name, gate, tree, lambda: budget - (_clock() - started))
            runs.append(run)
            if run[0]["result"] == "broken":
                broken = run[0]
            if _ends_gates(config, run[0]):
                break
    records = [record for record, _ in runs]
    if broken:
        return broken_outcome(records, {"gate": broken["name"], "reason": broken["reason"]}, _outputs_of(runs))
    if any(record["result"] == "fail" for record in records):
        details, full = gate_failure(config, runs)
        return {"result": "fail", "details": details, "full": full, "quality": records,
                "qualityOutputs": _outputs_of(runs)}
    return dict(outcome, details=gate_pass_details(outcome["details"], runs), quality=records,
                qualityOutputs=_outputs_of(runs))


QUALITY_REPORT = "quality.md"


def quality_report_path(root):
    return os.path.join(run_dir(root), QUALITY_REPORT)


def quality_waived_lines(state):
    """Lines of the report's section on gates a person waived with advance, from state.qualityWaived. Empty when
    there are none."""
    waived = state.get("qualityWaived")
    lines = ["- %s (waived %s)" % (_waived_text(entry), entry.get("at", "earlier") if isinstance(entry, dict) else "earlier")
             for entry in (waived if isinstance(waived, list) else [])]
    if not lines:
        return []
    return ["## Waived gates", "", "A person skipped these with advance, so they never passed. "
            "Treat each as a finding unless the spec allows it.", ""] + lines


def quality_accepted_lines(state):
    """Lines of the report's section on the changes a person accepted with `quality accept`, from
    state.qualityAcceptedLog. Empty when there are none."""
    log = state.get("qualityAcceptedLog")
    lines: list = []
    for entry in log if isinstance(log, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("changes"), list):
            continue
        lines.extend("- %s (accepted %s)" % (change, entry.get("at", "earlier")) for change in entry["changes"])
    if not lines:
        return []
    return ["## Accepted changes", "", "A person accepted these during the run; judge them in the review.", ""] + lines


def quality_baseline_lines(config, state):
    """Lines on the ratchet gates: the value each was measured at before the first edit, or that it has none and
    uses its limit only (no planning phase, or a run that started without one)."""
    ratchets = [name for name, gate in quality_gates(config).items() if is_ratchet_gate(config, gate)]
    if not ratchets:
        return []
    have = baseline_values(state)
    lines = ["## Ratchet baselines", ""]
    for name in ratchets:
        value = _metric_number(have.get(name))
        if value is None:
            lines.append("- %s: no baseline was measured, so the gate uses its limit only." % name)
        else:
            lines.append("- %s: baseline %s, measured before the first edit." % (name, _number_text(value)))
    return lines


def _fenced(text):
    fence = "```"
    while fence in text:
        fence += "`"
    return "%s\n%s\n%s" % (fence, text, fence)


def _ran_on_cell(record):
    """The "Ran on" cell of run/quality.md: the place, the address of a GitHub run and the note of a fallback."""
    place = record.get("ranOn")
    if not place and not record.get("githubReason"):
        return "-"
    text = {"github": "GitHub", "local": "local"}.get(place, "-")
    if record.get("url"):
        text += ", %s" % record["url"]
    if record.get("githubReason"):
        text += "; GitHub gave no result: %s" % _one_line(str(record["githubReason"]))
    return text.replace("|", "\\|")


def quality_report(config, state, records, outputs):
    """The text of run/quality.md: a row per gate that ran, the end of each warning's output, then the sections
    other steps fill. Built only from the records and outputs of one gate run."""
    where = "phase `%s`" % state["phase"]
    if state.get("stepId") is not None:
        where += ", step %s" % state["stepId"]
    places = has_github_gates(config)
    lines = ["# Quality gates", "", "Last gate run: %s." % where, "",
             "| Gate | Result | Duration | Metric |" + (" Ran on |" if places else ""),
             "|------|--------|----------|--------|" + ("--------|" if places else "")]
    for record in records:
        metric = record.get("metric")
        lines.append("| %s | %s | %ss | %s |" % (
            record["name"], record["result"], _seconds_text(record.get("durationSec", 0)),
            "-" if metric is None else _number_text(metric)) + (" %s |" % _ran_on_cell(record) if places else ""))
    warned = [r for r in records if r["result"] == "warn"]
    if warned:
        texts = [outputs.get(r["name"]) or "" for r in warned]
        limit = config.get("maxOutputChars", 4000)
        shares = _shares([len(t.rstrip("\n")) for t in texts], limit)
        for record, text, share in zip(warned, texts, shares):
            lines += ["", "## Warning: %s" % record["name"], "",
                      "A part of its output; the complete output is in `%s`." % _rel("run", QUALITY_DIR, record["name"] + ".log"),
                      "", _fenced(clip_output(text, share))]
    for extra in (quality_baseline_lines(config, state), quality_waived_lines(state), quality_accepted_lines(state)):
        if extra:
            lines += [""] + list(extra)
    return "\n".join(lines) + "\n"


def write_quality_report(root, config, state, outcome):
    """Rewrite run/quality.md from the gate run in `outcome`. Called where the run's result is recorded, so the
    file never comes from a run that state dropped. Without gate records nothing is written. Never raises."""
    records = outcome.get("quality")
    if not records:
        return
    try:
        text = quality_report(config, state, records, outcome.get("qualityOutputs") or {})
        os.makedirs(run_dir(root), exist_ok=True)
        with open(quality_report_path(root), "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        print("[specloop] could not write %s: %s" % (QUALITY_REPORT, e), file=sys.stderr)


def record_quality(state, records):
    """Store the last result of each gate that ran in state.qualityResults."""
    results = state.get("qualityResults")
    results = results if isinstance(results, dict) else {}
    for record in records:
        stored = {key: value for key, value in record.items() if key != "name"}
        prior = results.get(record["name"])
        if "url" not in stored and "lastUrl" not in stored and isinstance(prior, dict):
            url = prior.get("url") or prior.get("lastUrl")
            if url:
                stored["lastUrl"] = url  # the last GitHub run stays known after a local run
        results[record["name"]] = stored
    state["qualityResults"] = results


def record_baseline(state, measured):
    """Store measured ratchet values in state.qualityBaseline. A gate that already has a value keeps it: the
    reloaded state decides, so a value is measured once per run."""
    if not measured:
        return
    stored = dict(baseline_values(state))
    for name, value in measured.items():
        if _metric_number(stored.get(name)) is None:
            stored[name] = value
    state["qualityBaseline"] = stored


# --- feature mode ----------------------------------------------------------------

def git(root, config, *args, raw=False, env=None, timeout=None):
    """Run git for `timeout` seconds, by default feature.gitTimeoutSec, in `env` or else the engine's environment.
    Return (ok, output); never raises."""
    if timeout is None:
        timeout = config.get("feature", {}).get("gitTimeoutSec", 60)
    try:
        proc = run_limited(["git"] + list(args), timeout, cwd=root, env=env, merge_stderr=True)
    except OSError as e:
        return False, "git could not be run: %s" % e
    if proc.timed_out:
        return False, "git %s timed out%s" % (" ".join(args), leftovers_note(proc))
    output = proc.stdout.decode("utf-8", errors="replace")
    return proc.returncode == 0, output if raw else output.strip()


def _slugify(text):
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")[:MAX_SLUG_LENGTH].strip("-")


def branch_slug(spec_text, spec_path):
    """Slug for the feature branch: the spec's first '# ' heading, else its file name, else 'feature'."""
    heading = next((line[2:] for line in spec_text.splitlines() if line.startswith("# ")), "")
    name = os.path.splitext(os.path.basename(spec_path.replace("\\", "/")))[0]
    return _slugify(heading) or _slugify(name) or "feature"


def _git_status(root, config):
    """Return (ok, error, entries) with entries as (code, path) from `git status --porcelain -z`."""
    ok, out = git(root, config, "status", "--porcelain", "-z", "--untracked-files=all", raw=True)
    if not ok:
        return False, out.strip(), []
    parts, entries, i = out.split("\0"), [], 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        if entry[0] in "RC":
            i += 1  # renames and copies are followed by the original path
        entries.append((entry[:2], entry[3:]))
    return True, None, entries


def start_feature_branch(root, config, state):
    """Create and check out the feature branch. Return an error message (state untouched) or None."""
    ok, out = git(root, config, "rev-parse", "--is-inside-work-tree")
    if not ok or out != "true":
        return "%s is not a git repository (%s)." % (root, out or "git rev-parse failed")
    ok, base = git(root, config, "rev-parse", "--verify", "HEAD")
    if not ok:
        return "the repository has no commits yet (%s)." % base
    ok, out = git(root, config, "symbolic-ref", "-q", "--short", "HEAD")
    if not ok:
        return "HEAD is detached. Check out a branch first."
    ok, prefix = git(root, config, "rev-parse", "--show-prefix")
    if not ok:
        return "git rev-parse --show-prefix failed: %s" % prefix
    own_dir = prefix + _rel() + "/"
    ok, error, entries = _git_status(root, config)
    if not ok:
        return "git status failed: %s" % error
    dirty = [p for code, p in entries if code != "??" and not p.startswith(own_dir)]
    if dirty:
        shown = ", ".join(dirty[:10]) + (" (and %d more)" % (len(dirty) - 10) if len(dirty) > 10 else "")
        return "there are uncommitted changes to tracked files: %s. Commit or stash them first." % shown
    untracked = sorted(p for code, p in entries if code == "??" and not p.startswith(own_dir))
    try:
        with open(os.path.join(root, state.get("spec", "")), encoding="utf-8", errors="replace") as f:
            spec_text = f.read()
    except OSError:
        spec_text = ""
    feature = config["feature"]
    if feature.get("branchMode", "create") == "current":
        state.update(branch=out, baseRef=base, preexistingUntracked=untracked)
        return None
    name = stem = feature.get("branchPrefix", "specloop/") + branch_slug(spec_text, state.get("spec", ""))
    suffix = 2
    while git(root, config, "rev-parse", "--verify", "--quiet", "refs/heads/" + name)[0]:
        name, suffix = "%s-%d" % (stem, suffix), suffix + 1
    ok, out = git(root, config, "checkout", "-q", "-b", name)
    if not ok:
        return "could not create branch %s: %s" % (name, out)
    state.update(branch=name, baseRef=base, preexistingUntracked=untracked)
    return None


def single_mode_baseline(root, config):
    """baseRef (HEAD) and preexistingUntracked for a single-mode run's first /go, which {changed_files} compares
    with. It does not need a clean tree: a tracked file that is already modified counts as changed later. Outside
    a git work tree, in a repository with no commits or when git fails nothing is recorded ({} comes back), and
    the run starts as it always did. Holds no lock."""
    try:
        if not is_git_work_tree(root, config):
            return {}
        ok, base = git(root, config, "rev-parse", "--verify", "HEAD")
        ok_prefix, prefix = git(root, config, "rev-parse", "--show-prefix")
        if not (ok and ok_prefix):
            return {}
        own_dir = prefix + _rel() + "/"
        untracked = sorted(p for p in untracked_files(root, config) if not p.startswith(own_dir))
    except ChangedFilesError:
        return {}
    return {"baseRef": base, "preexistingUntracked": untracked}


def check_feature_branch(root, config, state):
    """Return an error message when the current branch is not the run's branch, else None."""
    ok, current = git(root, config, "symbolic-ref", "-q", "--short", "HEAD")
    if ok and current == state["branch"]:
        return None
    return "this feature run works on branch %s, but the current branch is %s. Run `git checkout %s` first." % (
        state["branch"], current if ok else "a detached HEAD or unknown (%s)" % (current or "git failed"),
        state["branch"])


def read_plan(root, config, state):
    """Validate run/steps.json again. Return (data, None), or (None, message) when the plan is invalid."""
    plan_config = config["feature"]["planPhases"].get(config["feature"].get("planPhase", "feature-plan"), {})
    result, _, full = check_phase(root, config, plan_config, state)
    if result != "pass":
        return None, "The plan cannot be approved yet:\n%s\n\nFix it, then run %s again." % (
            full, cmd_name(config, "go"))
    with open(os.path.join(root, check_path(plan_config["check"], state)), encoding="utf-8") as f:
        return json.load(f), None


def approve_plan(root, config, state, data):
    """Store a validated plan as approvedSteps and start step 1."""
    state["approvedSteps"] = data
    state.pop("awaitingApproval", None)
    state["status"] = "active"
    start_next_step(root, config, state)


def steps_file_violation(root, state):
    """Compare run/steps.json with approvedSteps during a step. Return the failure details, or None."""
    rel = _rel("run", "steps.json")
    restore = ("Restore it from approvedSteps in %s; only specloop changes step status, commits and finished "
               "steps." % _rel("state.json"))
    try:
        with open(os.path.join(run_dir(root), "steps.json"), encoding="utf-8") as f:
            current = json.load(f)
    except FileNotFoundError:
        return "%s is missing. %s" % (rel, restore)
    except ValueError as e:
        return "%s is not valid JSON (%s). %s" % (rel, e, restore)
    errors = check_steps_immutable(state.get("approvedSteps") or {}, current)
    if not errors:
        return None
    return "%s may only be changed by specloop: %s\n%s\n\n%s" % (rel, errors[0], "\n".join(errors[1:]), restore)


def replan_candidate(root, state):
    """Load run/steps.json as a proposed replan. Return (data, errors); errors is empty when it may be adopted."""
    rel = _rel("run", "steps.json")
    try:
        with open(os.path.join(run_dir(root), "steps.json"), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None, ["%s is missing" % rel]
    except ValueError as e:
        return None, ["%s is not valid JSON: %s" % (rel, e)]
    return data, validate_steps(data) or check_steps_immutable(state.get("approvedSteps") or {}, data)


def archive_replan(root, state):
    """Move the attempt's replan.md to run/replans/replan-N.md with the next free N. A run that stalled on a
    request before attempts existed still has it at run/replan.md."""
    sources = [replan_path(root, state), os.path.join(run_dir(root), REPLAN_FILE)]
    src = next((p for p in sources if os.path.exists(p)), None)
    if src is None:
        return
    dest = os.path.join(run_dir(root), "replans")
    os.makedirs(dest, exist_ok=True)
    numbers = [int(m.group(1)) for m in (re.match(r"replan-(\d+)\.md$", n) for n in os.listdir(dest)) if m]
    os.replace(src, os.path.join(dest, "replan-%d.md" % (max(numbers or [0]) + 1)))


def adopt_replan(root, config, state, data):
    """Store a validated replan as approvedSteps and continue. Return 'restart' (the current step starts over),
    'next' (the current step was removed and the next one started) or 'done' (no steps remain)."""
    state["approvedSteps"] = data
    state.pop("replanRequested", None)
    archive_replan(root, state)
    clear_failure(root)
    if current_step(state)[1] is not None:
        state.update(iter=0, lastFailure=None)
        enter_phase(root, config, state, config["feature"].get("stepInitialPhase", "implement"))
        save_steps(root, state)
        return "restart"
    if start_next_step(root, config, state) is None:
        save_steps(root, state)
        state.update(status="done", phase=DONE)
        return "done"
    return "next"


def replan_adopted(root, config, state, kind):
    """Stop-hook result after a replan was adopted."""
    if kind == "done":
        return {"systemMessage": "[specloop] Replan adopted; no steps remain. " + completion_message(config, state)}
    what = "Restarting" if kind == "restart" else "The current step was removed; starting"
    return {"decision": "block", "reason": "Replan adopted. %s %s.\n\n%s" % (
        what, step_label(state)[0].lower(), phase_prompt(root, config, state))}


def request_replan(root, config, state, session=None):
    """Claude wrote replan.md during a step: enter the replan phase (auto) or stall for the user."""
    feature = config["feature"]
    add_history(state, session, phase=state["phase"], result="replan")
    count, cap = state.get("replanCount", 0), feature.get("maxReplans", 3)
    auto = feature.get("replan", "stall") == "auto"
    request = _rel("run", ATTEMPTS_DIR, attempt_key(state), REPLAN_FILE)
    if auto and count < cap:
        clear_failure(root)
        state.update(replanCount=count + 1, phase=feature.get("replanPhase", "feature-replan"), iter=0,
                     lastFailure=None)
        return {"decision": "block", "reason": "Replan requested in %s. Entering phase '%s' (auto-replan %d of %d)."
                "\n\n%s" % (request, state["phase"], count + 1, cap, phase_prompt(root, config, state))}
    state.update(status="stalled", replanRequested=True)
    cap_note = " The cap of %d auto-replans per run is reached, so this one needs you." % cap if auto else ""
    return {"systemMessage": (
        "[specloop] Claude requested a replan of the remaining steps.%s Read %s, optionally edit the pending or "
        "active steps in %s, then run %s. The current step then restarts with the adopted plan; uncommitted work "
        "stays in the working tree." % (cap_note, request, _rel("run", "steps.json"), cmd_name(config, "go")))}


def save_steps(root, state):
    """Write approvedSteps (including engine-owned status/commit changes) back to run/steps.json."""
    atomic_write(os.path.join(run_dir(root), "steps.json"), json.dumps(state["approvedSteps"], indent=2) + "\n")


def archive_step_files(root, step_id):
    """Move the finished step's review*.md, last-failure.md, quality.md and quality/ into run/steps/<id>/."""
    names = [n for n in os.listdir(run_dir(root))
             if (n.startswith("review") and n.endswith(".md")) or n in (FAILURE_FILE, QUALITY_REPORT, QUALITY_DIR)]
    if not names:
        return
    dest = os.path.join(run_dir(root), "steps", str(step_id))
    os.makedirs(dest, exist_ok=True)
    for name in names:
        target = os.path.join(dest, name)
        if os.path.isdir(target):
            shutil.rmtree(target, ignore_errors=True)
        os.replace(os.path.join(run_dir(root), name), target)


def start_next_step(root, config, state):
    """Archive the previous step's files and make the next pending step active. Return it, or None."""
    if state.get("stepId") is not None:
        archive_step_files(root, state["stepId"])
    state.pop("commitBase", None)
    step = next((s for s in state["approvedSteps"]["steps"] if s.get("status") == "pending"), None)
    if step is None:
        state["stepId"] = None
        return None
    step["status"] = "active"
    state.update(stepId=step["id"], iter=0, lastFailure=None)
    enter_phase(root, config, state, config["feature"].get("stepInitialPhase", "implement"))
    save_steps(root, state)
    return step


def step_label(state):
    index, step = current_step(state)
    return "Step %d/%d" % (index + 1, len(state["approvedSteps"]["steps"])), step


def _matches(path, prefixes):
    return any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") for p in prefixes)


def stage_step(top, prefix, config, state, env=None):
    """Stage in the index of `env` what a step commit holds: everything in the work tree `top`, without
    feature.commitExclude (relative to the project, which is `prefix` inside the work tree) and
    preexistingUntracked. Return (error or None, the preexisting paths that were left out)."""
    ok, out = git(top, config, "add", "-A", env=env)
    if not ok:
        return "git add -A failed:\n" + out, []
    ok, out = git(top, config, "diff", "--cached", "--name-only", "-z", raw=True, env=env)
    if not ok:
        return "git diff --cached failed:\n" + out, []
    excluded = [prefix + p for p in config["feature"].get("commitExclude", [])]
    preexisting = set(state.get("preexistingUntracked", []))
    unstage = [p for p in out.split("\0") if p and (p in preexisting or _matches(p, excluded))]
    for start in range(0, len(unstage), 100):
        ok, out = git(top, config, "reset", "-q", "--", *unstage[start:start + 100], env=env)
        if not ok:
            return "git reset failed:\n" + out, []
    return None, [p for p in unstage if p in preexisting]


def snapshot_commit(root, config, state):
    """Commit what the step commit would hold on top of HEAD, without changing HEAD, the index, a branch or the
    working tree. The same content on the same HEAD gives the same id: the identity and message are fixed and
    the dates are those of HEAD. Return (commit id, preexisting untracked paths left out). Raises NoResult."""

    def run(cwd, *args, env=None):
        ok, out = git(cwd, config, *args, env=env)
        if not ok:
            raise NoResult("the snapshot failed: git %s: %s" % (" ".join(args), out))
        return out

    top = run(root, "rev-parse", "--show-toplevel")
    prefix = run(root, "rev-parse", "--show-prefix")
    if not git(root, config, "rev-parse", "--verify", "-q", "HEAD")[0]:
        raise NoResult("the snapshot failed: there is no commit yet")
    dates = run(root, "log", "-1", "--no-show-signature", "--date=raw", "--format=%ad%n%cd", "HEAD")
    author_date, committer_date = dates.splitlines()[-2:]
    index = run(root, "rev-parse", "--path-format=absolute", "--git-path", "index")
    try:
        with index_copy(index) as env:
            error, left_out = stage_step(top, prefix, config, state, env)
            if error:
                raise NoResult("the snapshot failed: " + error)
            tree = run(top, "write-tree", env=env)
    except OSError as e:
        raise NoResult("the snapshot failed: %s" % e) from e
    env = dict(os.environ, GIT_AUTHOR_NAME=SNAPSHOT_NAME, GIT_AUTHOR_EMAIL=SNAPSHOT_EMAIL,
               GIT_AUTHOR_DATE="@" + author_date, GIT_COMMITTER_NAME=SNAPSHOT_NAME,
               GIT_COMMITTER_EMAIL=SNAPSHOT_EMAIL, GIT_COMMITTER_DATE="@" + committer_date)
    commit = run(top, "-c", "i18n.commitEncoding=utf-8", "commit-tree", "--no-gpg-sign", tree, "-p", "HEAD",
                 "-m", SNAPSHOT_MESSAGE, env=env)
    return commit, left_out


# The temporary branch on the remote: `ref` in full, and `sha`, the commit it pointed to (None when it did not
# exist). `url` is what git is given to read the repository that a push goes to.
SnapshotTarget = collections.namedtuple("SnapshotTarget", "remote url ref sha")
# host/owner/repo of an https, ssh or scp-like URL. The host needs a dot, so that a drive letter is not one.
_HOST = r"(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
_REPOSITORY = r"(?P<owner>[A-Za-z0-9._-]+)/(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?"
REPOSITORY_URLS = tuple(re.compile(start + _REPOSITORY) for start in (
    r"(?:https|ssh)://(?:[^/]*@)?" + _HOST + r"(?::\d+)?/",
    r"(?:[A-Za-z0-9._-]+@)?" + _HOST + ":"))


def _network_git(root, config, timeout, *args):
    """git() for the calls around a push: `timeout` seconds, and never a prompt for credentials."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    return git(root, config, *args, env=env, timeout=timeout)


def _without_credentials(text):
    return re.sub(r"(?<=://)[^/\s]*@", "", text)


def _checked_git(root, config, timeout, *args):
    """_network_git that returns the output, and raises NoResult when git fails."""
    ok, out = _network_git(root, config, timeout, *args)
    if not ok:
        raise NoResult(_without_credentials("git %s failed: %s" % (" ".join(args), out)))
    return out


def branch_ref_slug(branch):
    """The slug of `branch`, with a hash of the name when the slug alone does not stand for all of it."""
    slug = _slugify(branch)
    if slug == branch.replace("/", "-"):
        return slug
    digest = hashlib.sha256(branch.encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (slug, digest) if slug else digest


def snapshot_target(root, config, state, timeout):
    """Where the snapshot of the current branch goes, checked before anything is pushed. Raises RefusedPrefix,
    or NoResult when the remote cannot be read or does not name its default branch."""
    github = dict(GITHUB_DEFAULTS, **quality_block(config).get("github", {}))
    remote, prefix = github["remote"], github["branchPrefix"]
    if not prefix:
        raise RefusedPrefix("quality.github.branchPrefix is empty")
    ok, head = _network_git(root, config, timeout, "symbolic-ref", "-q", "HEAD")
    current = head[len("refs/heads/"):] if ok and head.startswith("refs/heads/") else None
    name = branch_ref_slug(current) if current else _checked_git(root, config, timeout, "rev-parse", "--short", "HEAD")
    ref = "refs/heads/" + prefix + name

    def refuse(why):
        raise RefusedPrefix("quality.github.branchPrefix %r gives the branch %s, %s" % (prefix, prefix + name, why))

    if not _network_git(root, config, timeout, "check-ref-format", ref)[0]:
        refuse("which is not a valid git branch name")
    for branch, label in ((current, "current"), (state.get("branch"), "run's")):
        if branch and ref == "refs/heads/" + branch:
            refuse("which is the %s branch" % label)

    # A push can go elsewhere than a fetch (pushurl), and it is the pushed repository that matters.
    urls = _checked_git(root, config, timeout, "remote", "get-url", "--push", "--all", remote).splitlines()
    if len(urls) != 1:
        raise NoResult("the remote %s has several push URLs" % remote)
    url = remote if _checked_git(root, config, timeout, "remote", "get-url", remote) == urls[0] else urls[0]
    default, sha = None, None
    for line in _checked_git(root, config, timeout, "ls-remote", "--symref", url, "HEAD", ref).splitlines():
        value, _, listed = line.partition("\t")
        if listed == "HEAD" and value.startswith("ref: "):
            default = value[len("ref: "):]
        elif listed == ref:
            sha = value
    if default is None:
        raise NoResult("the default branch of the remote %s cannot be determined, so nothing is pushed" % remote)
    if ref == default:
        refuse("which is the default branch of the remote %s" % remote)
    return SnapshotTarget(remote, url, ref, sha)


def delete_snapshot(root, config, target, commit, timeout):
    """Delete the temporary branch only while it points to `commit`. Return None, or a note when it stays."""
    ok, out = _network_git(root, config, timeout, "push", "--no-follow-tags", "--no-recurse-submodules",
                           "--force-with-lease=%s:%s" % (target.ref, commit), target.remote, ":" + target.ref)
    if ok:
        return None
    return _without_credentials("%s on %s was not deleted: %s" % (target.ref, target.remote, out))


def push_snapshot(root, config, target, commit, timeout):
    """Point the temporary branch of `target`, from snapshot_target, to `commit`, so that a run starts. The
    project's pre-push hook runs. `timeout` is for all of it. Raises NoResult."""
    end = _clock() + timeout
    if target.sha == commit:  # a push of the same commit would start nothing
        note = delete_snapshot(root, config, target, commit, timeout)
        if note:
            raise NoResult(note)
    _checked_git(root, config, end - _clock(), "push", "--force", "--no-follow-tags", "--no-recurse-submodules",
                 target.remote, "%s:%s" % (commit, target.ref))


def github_repository(root, config, remote, timeout):
    """host/owner/repo of the repository that a push to `remote` goes to, for gh. The URL after git's rewrites
    comes first, then the configured one. Raises NoResult."""
    url = _checked_git(root, config, timeout, "remote", "get-url", "--push", remote)
    urls = [url]
    for key in ("pushurl", "url"):
        ok, raw = _network_git(root, config, timeout, "config", "--get", "remote.%s.%s" % (remote, key))
        if ok:
            urls.append(raw)
            break
    for candidate in urls:
        for pattern in REPOSITORY_URLS:
            match = pattern.fullmatch(candidate)
            if match and not {match.group("owner"), match.group("repo")} & {".", ".."}:
                return "%s/%s/%s" % match.group("host", "owner", "repo")
    raise NoResult("the URL of the remote %s does not name a repository as host/owner/repo (https, ssh or "
                   "user@host:owner/repo): %s" % (remote, _without_credentials(url)))


# --- GitHub Actions API -----------------------------------------------------------
# Every gh call is in this group, so that another CI service can be added next to it. `repository` is the
# host/owner/repo of github_repository, and `timeout` limits each call in seconds. Nothing here raises for an answer.

GH_LOG_LINES = 200
GH_LOG_FLAG = "--allow-escape-sequences"  # without it, gh 2.102.0 prints nothing for a log with colour codes
_TERMINAL_CODES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])?")
_RUNNER_ERROR = re.compile(r"^##\[error\].*", re.MULTILINE)  # the runner ends a failed step with such a line
_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ?", re.MULTILINE)


def _gh_api(root, repository, path, timeout, *options):
    """Run `gh api` on repos/<owner>/<repo>/<path>. Return (output bytes, None) or (None, error text)."""
    host, owner, repo = repository.split("/")
    args = ["api", "--hostname", host, *options, "repos/%s/%s/%s" % (owner, repo, path)]
    env = dict(os.environ, GH_PROMPT_DISABLED="1", NO_COLOR="1", CLICOLOR="0", GH_NO_UPDATE_NOTIFIER="1",
               GH_NO_EXTENSION_UPDATE_NOTIFIER="1")
    for forced in ("GH_FORCE_TTY", "CLICOLOR_FORCE"):
        env.pop(forced, None)

    def failed(why):
        return None, "%s api %s failed: %s" % (GH[0], args[-1], why)

    try:
        result = run_limited(GH + args, timeout, cwd=root, env=env)
    except OSError as e:
        return failed(e)
    if result.timed_out:
        return failed("timed out after %s s%s" % (_seconds_text(timeout), leftovers_note(result)))
    if result.returncode != 0:
        output = (result.stderr.strip() or result.stdout.strip()).decode("utf-8", "replace")
        # gh states the problem first; a usage text can follow it
        return failed(head(output, 500) or "exit code %s" % result.returncode)
    return result.stdout, None


def _gh_json(root, repository, path, timeout, valid):
    """_gh_api for a JSON answer that `valid` accepts. Return (value, None) or (None, error text)."""
    output, error = _gh_api(root, repository, path, timeout)
    if output is None:
        return None, error
    try:
        value = json.loads(output.decode("utf-8"))
        if valid(value):
            return value, None
    except (ValueError, RecursionError):
        pass
    return None, "%s api %s gave an unexpected answer: %s" % (GH[0], path, head(output.decode("utf-8", "replace"), 200))


def _is_record(value):
    return isinstance(value, dict) and _is_int(value.get("id"))


def _is_record_page(value, key):
    return isinstance(value, dict) and isinstance(value.get(key), list) and all(map(_is_record, value[key]))


def gh_runs(root, repository, workflow, sha, timeout):
    """The runs of a workflow file for a commit, newest first. Return (runs, None) or (None, error text)."""
    path = "actions/workflows/%s/runs?head_sha=%s&per_page=100" % (urllib.parse.quote(workflow), sha)
    value, error = _gh_json(root, repository, path, timeout, lambda v: _is_record_page(v, "workflow_runs"))
    if value is None:
        return None, error
    return sorted(value["workflow_runs"], key=lambda r: r["id"], reverse=True), None


def gh_run(root, repository, run_id, timeout):
    """One run. Return (run, None) or (None, error text)."""
    return _gh_json(root, repository, "actions/runs/%d" % run_id, timeout, _is_record)


def gh_jobs(root, repository, run_id, timeout):
    """All jobs of a run. Return (jobs, None) or (None, error text)."""
    jobs, page = [], 1
    while True:
        value, error = _gh_json(root, repository, "actions/runs/%d/jobs?per_page=100&page=%d" % (run_id, page),
                                timeout, lambda v: _is_record_page(v, "jobs") and _is_int(v.get("total_count")))
        if value is None:
            return None, error
        jobs.extend(value["jobs"])
        if len(jobs) >= value["total_count"]:
            return jobs, None
        if not value["jobs"]:
            return None, "GitHub listed %d of %d jobs of run %d" % (len(jobs), value["total_count"], run_id)
        page += 1


def gh_cancel(root, repository, run_id, timeout):
    """Cancel a run. Return None, or an error text."""
    return _gh_api(root, repository, "actions/runs/%d/cancel" % run_id, timeout, "-X", "POST")[1]


def gh_job_log(root, repository, job_id, log_from, timeout):
    """The log of a job without timestamps and colour codes: from the first match of `log_from` (a LogFromStart),
    else the last GH_LOG_LINES lines. It ends at the last error of the runner, because the steps and the cleanup
    after that say nothing about the failure. A line that says so when the log cannot be read."""
    path = "actions/jobs/%d/logs" % job_id
    output, error = _gh_api(root, repository, path, timeout, GH_LOG_FLAG)
    if output is None and "unknown flag" in error:
        output, error = _gh_api(root, repository, path, timeout)
    if not output:
        return "(the log of job %d cannot be read: %s)" % (job_id, " ".join((error or "it is empty").split()))
    text = _TERMINAL_CODES.sub("", output.decode("utf-8", "replace").replace("\ufeff", ""))
    text = _LOG_TIMESTAMP.sub("", "\n".join(LINE_BREAK.split(text))).rstrip("\n")
    match = re.search(log_from, text, re.MULTILINE) if log_from else None
    start = match.start() if match else 0
    ends = [error.end() for error in _RUNNER_ERROR.finditer(text, start)]
    text = text[start:ends[-1] if ends else len(text)]
    return LogFromStart(text) if match else "\n".join(text.split("\n")[-GH_LOG_LINES:])


def gh_annotations(root, repository, job, timeout):
    """The annotation messages of a job's check run. Best effort: an empty list when they cannot be read."""
    check_run = str(job.get("check_run_url")).rsplit("/", 1)[-1]
    if not check_run.isdigit():
        return []
    value, _ = _gh_json(root, repository, "check-runs/%s/annotations" % check_run, timeout,
                        lambda v: isinstance(v, list))
    return [a["message"] for a in value or [] if isinstance(a, dict) and _non_empty_string(a.get("message"))]


# --- Results of a workflow run ----------------------------------------------------
# Pure functions on a run and its jobs, as gh_run and gh_jobs return them. `patterns` is a gate's github.jobs, or None.

# outcome: "undecided", "pass", "fail" or "none" (no result, `reason` says why). `failed` holds the failed jobs, and
# `not_started` the jobs that never ran, so that the caller can add their annotations.
Decision = collections.namedtuple("Decision", "outcome failed not_started reason")


def matching_jobs(jobs, patterns):
    """The jobs that count for a gate."""
    if patterns is None:
        return list(jobs)
    return [job for job in jobs if any(fnmatch.fnmatchcase(str(job.get("name")), p) for p in patterns)]


def _never_started(job):
    """A failed job without steps and without a runner did not run, for example because the quota is used up."""
    return (job.get("conclusion") == "failure" and not job.get("steps")
            and not job.get("runner_id") and not job.get("runner_name"))


def decide_gate(run, jobs, patterns):
    """The Decision of a gate from a run and its jobs."""
    matched = matching_jobs(jobs, patterns)
    # GitHub can list a job late, so before the run is complete each pattern must have a job
    listed = run.get("status") == "completed" or (
        bool(patterns) and all(matching_jobs(jobs, [p]) for p in patterns))
    if not listed or any(job.get("status") != "completed" for job in matched):
        return Decision("undecided", [], [], None)
    ran = [job for job in matched if job.get("conclusion") != "skipped"]
    not_started = [job for job in ran if _never_started(job)]
    failed = [job for job in ran if job.get("conclusion") == "failure" and job not in not_started]
    if failed:
        return Decision("fail", failed, not_started, None)
    if not ran:
        wanted = "any job" if patterns is None else ", ".join(patterns)
        problem = "all jobs that match %s were skipped" if matched else "no job matches %s"
        reason = "%s; jobs of the run: %s; conclusion of the run: %s" % (
            problem % wanted, ", ".join(str(job.get("name")) for job in jobs) or "none",
            run.get("conclusion") or "none yet")
        return Decision("none", [], [], reason)
    other = ["%s (%s)" % (job.get("name"), "did not start" if job in not_started else job.get("conclusion"))
             for job in ran if job.get("conclusion") != "success"]
    if other:
        return Decision("none", [], not_started, "jobs without a result: " + ", ".join(other))
    return Decision("pass", [], [], None)


def choose_run(candidates, patterns):
    """The run that a gate can use instead of a new one, or None. `candidates` are (run, jobs) pairs of one commit,
    newest first. The jobs of the gate must be in progress or passed, whatever the conclusion of the run."""
    for run, jobs in candidates:
        bad = any(job.get("status") == "completed" and job.get("conclusion") not in ("success", "skipped")
                  for job in matching_jobs(jobs, patterns))
        if not bad and decide_gate(run, jobs, patterns).outcome in ("undecided", "pass"):
            return run
    return None


# --- The GitHub gates of one Stop -------------------------------------------------

GITHUB_RESERVE_SEC = 60  # Kept free of a Stop's budget for close().
GITHUB_CALL_SEC = 60  # The limit of one gh or git call while there is more time than that.
GITHUB_LISTING_SEC = 30  # How long after a push close() still waits for the run, to cancel it.


class _SessionRun:
    """A run that gates wait for. `run` is None until GitHub lists the pushed run, which has an id that is not in
    `known`. `seen` is the last (run, jobs) pair that was read together."""

    def __init__(self, workflow, known=(), run=None, jobs=None):
        self.workflow, self.known, self.run = workflow, set(known), run
        self.seen: Any = None if run is None else (run, jobs)
        self.error = None
        self.lookups = 0  # how often wait() looked for the pushed run
        self.cancelled = False

    def open(self):
        return self.run is not None and not self.cancelled and self.run.get("status") != "completed"


class _SessionGate:

    def __init__(self, name, gate, default_workflow):
        self.name = name
        self.workflow = gate["github"].get("workflow") or default_workflow
        self.patterns = gate["github"].get("jobs")
        self.timeout = gate.get("timeoutSec")
        self.run = None  # its _SessionRun
        self.since = None  # where its timeoutSec counts from
        self.decision = None  # set without a run when start() already knows that there is no result


def _no_result(reason):
    return Decision("none", [], [], reason)


class GithubSession:
    """All gates of one Stop that run on GitHub: one snapshot, at most one push, one run per workflow that they
    share. Call start(), then wait(), and close() in a finally. `announce(target)` is called before a push. No lock
    is held."""

    def __init__(self, root, config, state, announce=None):
        self.root, self.config, self.state = root, config, state
        self.announce = announce
        self.settings = dict(GITHUB_DEFAULTS, **quality_block(config).get("github", {}))
        self.gates, self.runs = [], []
        self.repository = self.target = self.commit = None
        self.left_out = []  # preexisting untracked files that the snapshot does not have
        self.reserve = 0
        self.deadline = self.end = None  # for start() and wait(), and for all of the session
        self.pushed_at: Any = None
        self.ours = False  # the temporary branch holds our commit, so close() deletes it

    def _left(self):
        return self.deadline - _clock()

    def _timeout(self):
        return min(GITHUB_CALL_SEC, self._left())

    def start(self, gates, deadline):
        """Find a run for each of `gates`, (name, definition) pairs, or push the snapshot so that one starts.
        `deadline` is the _clock() time at which this Stop's budget ends. It does not wait for a pushed run. A gate
        that can get no result is reported by wait(). Raises RefusedPrefix."""
        now = _clock()
        self.end = deadline
        self.reserve = min(GITHUB_RESERVE_SEC, max(deadline - now, 0) / 4)
        self.deadline = deadline - self.reserve
        self.gates = [_SessionGate(name, gate, self.settings.get("workflow")) for name, gate in gates]
        try:
            if not shutil.which(GH[0]):
                raise NoResult("the GitHub CLI is missing: %s is not on PATH" % GH[0])
            self.commit, self.left_out = snapshot_commit(self.root, self.config, self.state)
            self.target = snapshot_target(self.root, self.config, self.state, self._timeout())
            self.ours = self.target.sha == self.commit
            self.repository = github_repository(self.root, self.config, self.target.remote, self._timeout())
        except NoResult as e:
            for gate in self.gates:
                gate.decision = _no_result(e.reason)
            return
        missing = self._look_up(now)
        if missing:
            self._push(missing)

    def _look_up(self, started):
        """Give each gate an existing run of the commit that it can use, retrying at the poll interval for
        startTimeoutSec. Return {workflow: (its gates without a run, the ids of the runs it has now)}."""
        pending: Any = collections.OrderedDict()
        for gate in self.gates:
            pending.setdefault(gate.workflow, []).append(gate)
        errors: Any = {}
        missing: Any = collections.OrderedDict()
        held: Any = {}
        limit = min(started + self.settings["startTimeoutSec"], self.deadline)
        while True:
            for workflow, gates in list(pending.items()):
                if self._left() <= 0:
                    break
                found, known, errors[workflow] = self._candidates(workflow, gates)
                if errors[workflow]:
                    continue
                del pending[workflow]
                for gate in gates:
                    if gate.name not in found:
                        missing.setdefault(workflow, ([], known))[0].append(gate)
                        continue
                    run, jobs = found[gate.name]
                    if run["id"] not in held:
                        held[run["id"]] = _SessionRun(workflow, run=run, jobs=jobs)
                        self.runs.append(held[run["id"]])
                    gate.run, gate.since = held[run["id"]], started
            if not pending or _clock() >= limit:
                break
            _sleep(min(self.settings["pollSec"], limit - _clock()))
        for workflow, gates in pending.items():
            reason = "the runs of %s cannot be listed: %s" % (
                workflow, errors.get(workflow) or "the time budget for all gates (quality.timeoutSec) is used up")
            for gate in gates:
                gate.decision = _no_result(reason)
        return missing

    def _candidates(self, workflow, gates):
        """One lookup: ({gate name: (run, jobs) it can use}, the ids of all runs, None) or an error as third."""
        runs, error = gh_runs(self.root, self.repository, workflow, self.commit, self._timeout())
        if runs is None:
            # GitHub does not know a workflow that is not on the default branch until it has run once
            if "(HTTP 404)" not in error:
                return {}, [], error
            runs = []
        found: Any = {}
        for run in runs:
            if len(found) == len(gates) or self._left() <= 0:
                break
            jobs, error = gh_jobs(self.root, self.repository, run["id"], self._timeout())
            if jobs is None:
                return {}, [], error
            for gate in gates:
                if gate.name not in found and choose_run([(run, jobs)], gate.patterns):
                    found[gate.name] = (run, jobs)
        return found, [run["id"] for run in runs], None

    def _push(self, missing):
        """Push once, for the gates of `missing` as _look_up returns it."""
        try:
            if self._left() <= 0:
                raise NoResult("the time budget for all gates (quality.timeoutSec) is used up before the push")
            if self.announce:
                self.announce(self.target)
            push_snapshot(self.root, self.config, self.target, self.commit, self._left())
        except NoResult as e:
            for gates, _ in missing.values():
                for gate in gates:
                    gate.decision = _no_result(e.reason)
            return
        self.ours = True
        self.pushed_at = _clock()
        for workflow, (gates, known) in missing.items():
            tracked = _SessionRun(workflow, known)
            self.runs.append(tracked)
            for gate in gates:
                gate.run, gate.since = tracked, self.pushed_at

    def wait(self, report):
        """Poll until every gate is decided. `report(name, decision, url)` is called for each gate as soon as it is,
        with the Decision and the address of its run or None. A true return value ends the waiting, after the
        gates that are decided by then are reported too."""
        undecided = list(self.gates)
        ended = False
        while undecided:
            for tracked in self.runs:
                if any(gate.run is tracked and gate.decision is None for gate in undecided):
                    self._poll(tracked)
            for gate in list(undecided):
                decision = gate.decision or self._decide(gate)
                if decision is None:
                    continue
                gate.decision = decision
                undecided.remove(gate)
                url = gate.run.run.get("html_url") if gate.run and gate.run.run else None
                ended = bool(report(gate.name, decision, url)) or ended
                if not ended:
                    self._cancel_unneeded(undecided)
            if ended:
                return
            if undecided:
                limits = [limit for gate in undecided for limit, _ in self._limits(gate)]
                _sleep(min([self.settings["pollSec"]] + [limit - _clock() for limit in limits]))

    def job_log(self, job, log_from):
        """gh_job_log of a failed job, within the time of the waiting."""
        if self._left() <= 0:
            return "(the log was not read: no time is left)"
        return gh_job_log(self.root, self.repository, job["id"], log_from, self._timeout())

    def annotations(self, job):
        return gh_annotations(self.root, self.repository, job, self._timeout()) if self._left() > 0 else []

    def _new_run(self, tracked, timeout):
        """The pushed run of `tracked` when GitHub lists it now, else None."""
        runs, tracked.error = gh_runs(self.root, self.repository, tracked.workflow, self.commit, timeout)
        return next((run for run in runs or [] if run["id"] not in tracked.known), None)

    def _poll(self, tracked):
        """One status and one job list. A failed call leaves its error for the next poll to clear."""
        if self._left() <= 0:
            return
        if tracked.run is None:
            tracked.lookups += 1
            tracked.run = run = self._new_run(tracked, self._timeout())
        else:
            run, tracked.error = gh_run(self.root, self.repository, tracked.run["id"], self._timeout())
        if run is None or self._left() <= 0:
            return
        tracked.run = run
        jobs, tracked.error = gh_jobs(self.root, self.repository, run["id"], self._timeout())
        if jobs is not None:
            tracked.seen = (run, jobs)

    def _limits(self, gate):
        """(_clock() time, reason) of each limit that ends the waiting for a gate."""
        limits = [(self.deadline, "the time budget for all gates (quality.timeoutSec) is used up")]
        if gate.timeout is not None:
            limits.append((gate.since + gate.timeout, "the gate's timeoutSec (%s s) passed since the push"
                           % _seconds_text(gate.timeout)))
        # local gates can use up startTimeoutSec before the first poll, so one retry is always left
        if gate.run.run is None and gate.run.lookups > 1:
            seconds = self.settings["startTimeoutSec"]
            limits.append((self.pushed_at + seconds, "GitHub listed no run of %s within %s s; the workflow may have "
                           "no `push` trigger for `%s**`" % (gate.workflow, seconds, self.settings["branchPrefix"])))
        return limits

    def _decide(self, gate):
        """The Decision of a gate that has a run, or None while it waits."""
        if gate.run.seen:
            run, jobs = gate.run.seen
            decision = decide_gate(run, jobs, gate.patterns)
            if decision.outcome != "undecided":
                return decision
        limit, reason = min(self._limits(gate))
        if _clock() < limit:
            return None
        if gate.run.error:
            reason += "; last error: " + gate.run.error
        return _no_result(reason)

    def _cancel(self, tracked, timeout):
        """Cancel a run. Return None, or a note when that failed."""
        error = gh_cancel(self.root, self.repository, tracked.run["id"], timeout)
        tracked.cancelled = error is None
        return error and "the run %d was not cancelled: %s" % (tracked.run["id"], error)

    def _cancel_unneeded(self, undecided):
        """Cancel the runs that no undecided gate needs. close() retries, and reports, what fails here."""
        for tracked in self.runs:
            if tracked.open() and self._left() > 0 and all(gate.run is not tracked for gate in undecided):
                self._cancel(tracked, self._timeout())

    def close(self):
        """Cancel every open run and delete the temporary branch, in at most GITHUB_RESERVE_SEC. Never raises.
        Return the notes for the log."""
        if self.end is None:
            return []
        now = _clock()
        stop = now + min(GITHUB_RESERVE_SEC, max(self.end - now, self.reserve))
        notes = []

        def attempt(action, timeout):
            try:
                if timeout <= 0:
                    raise NoResult("no time is left")
                return action(timeout)
            except Exception as e:  # the cleanup must reach every run and the branch
                return "the cleanup on GitHub failed: %s" % e

        # A run that was pushed but not listed yet goes on unless it is found now.
        unlisted = [tracked for tracked in self.runs if tracked.run is None]
        if unlisted:
            until = min(self.pushed_at + GITHUB_LISTING_SEC, now + (stop - now) / 2)

            def find(timeout):
                retried = False
                while True:
                    for tracked in unlisted:
                        if tracked.run is None and stop > _clock():
                            # a share, so that a call that hangs leaves time for the cancels and the deletion
                            calls = 1 + sum(t.run is None or t.open() for t in self.runs) + bool(self.ours)
                            tracked.run = self._new_run(tracked, (stop - _clock()) / calls)
                    missing = [tracked.workflow for tracked in unlisted if tracked.run is None]
                    if not missing:
                        return None
                    left = until - _clock()
                    if left <= 0:
                        # local gates can use up the listing time, so a failed lookup is still retried once
                        if retried or not any(t.run is None and t.error for t in unlisted):
                            return "GitHub listed no run of %s, so none was cancelled" % ", ".join(missing)
                        retried, left = True, (stop - _clock()) / 2
                    _sleep(min(self.settings["pollSec"], left))

            notes.append(attempt(find, stop - _clock()))
        opened = [tracked for tracked in self.runs if tracked.open()]
        for index, tracked in enumerate(opened):
            # an equal share for each call that is left, so that one that hangs leaves time for the rest
            share = (stop - _clock()) / (len(opened) - index + bool(self.ours))
            notes.append(attempt(functools.partial(self._cancel, tracked), share))
        if self.ours:
            notes.append(attempt(lambda timeout: delete_snapshot(
                self.root, self.config, self.target, self.commit, timeout), stop - _clock()))
            self.ours = False
        return [note for note in notes if note]


def commit_step(root, config, state):
    """Stage and commit the current step. Return ('committed', sha), ('empty', None) or ('failed', output)."""
    ok, top = git(root, config, "rev-parse", "--show-toplevel")
    if not ok:
        return "failed", "git rev-parse --show-toplevel failed:\n" + top
    ok, prefix = git(root, config, "rev-parse", "--show-prefix")
    if not ok:
        return "failed", "git rev-parse --show-prefix failed:\n" + prefix
    error, _ = stage_step(top, prefix, config, state)
    if error:
        return "failed", error
    if git(top, config, "diff", "--cached", "--quiet")[0]:
        return "empty", None
    message = _render(config["feature"].get("commitMessage", "{type}: {step_title}"), state)
    ok, out = git(top, config, "commit", "-q", "-m", message)
    if not ok:
        return "failed", "git commit failed:\n" + out
    ok, sha = git(top, config, "rev-parse", "HEAD")
    return ("committed", sha) if ok else ("failed", "git rev-parse HEAD failed:\n" + sha)


def head_sha(root, config):
    ok, sha = git(root, config, "rev-parse", "HEAD")
    return sha if ok else None


def run_commit(root, config, state):
    """commit_step for a state that recorded commitBase. A commit whose result was never recorded leaves nothing
    to commit, so 'empty' with HEAD past commitBase means that commit is this step's."""
    commit = commit_step(root, config, state)
    base = state.get("commitBase")
    if commit[0] == "empty" and base:
        sha = head_sha(root, config)
        if sha and sha != base:
            return "committed", sha
    return commit


def completion_message(config, state):
    lines = ["%s %s" % (s["commit"][:7] if s.get("commit") else "(empty)", s["title"])
             for s in state["approvedSteps"]["steps"]]
    return ("All %d steps are finished on branch %s:\n%s\n\nReview the branch (git log --oneline %s..%s) "
            "and open a pull request when it is ready; specloop does not push this branch." % (
                len(lines), state.get("branch"), "\n".join("  " + ln for ln in lines),
                (state.get("baseRef") or "")[:7], state.get("branch")))


def finish_step(root, config, state, commit, session=None):
    """Apply the outcome of commit_step and start the next step. A pause that arrived meanwhile is kept.

    Return (kind, text): 'failed' (text is the git output, the step is back in stepInitialPhase),
    'next' (text summarizes the commit; the next step is active), 'paused' or 'done' (text is the message)."""
    label, step = step_label(state)
    result, value = commit
    state.pop("commitBase", None)
    if result == "failed":
        enter_phase(root, config, state, config["feature"].get("stepInitialPhase", "implement"))
        state["lastFailure"] = tail(value, 500)
        write_failure(root, value)
        return "failed", value
    if result == "empty":
        step["status"] = "empty"
        add_history(state, session, phase=COMMIT, result="empty",
                    warning="step %s had no changes; nothing was committed" % step["id"])
        summary = "%s \"%s\" had no changes; nothing was committed." % (label, step["title"])
    else:
        step.update(status="done", commit=value)
        add_history(state, session, phase=COMMIT, result="committed", commit=value)
        summary = "%s committed (%s): %s." % (label, value[:7], step["title"])
    clear_failure(root)
    save_steps(root, state)
    if start_next_step(root, config, state) is None:
        state.update(status="done", phase=DONE)
        return "done", summary + "\n\n" + completion_message(config, state)
    if state.get("status") == "paused" or config["feature"].get("pauseBetweenSteps"):
        state["status"] = "paused"
        return "paused", "%s Paused before %s. Run %s to continue." % (
            summary, step_label(state)[0].lower(), cmd_name(config, "go"))
    return "next", summary


def await_approval(root, config, state):
    """Pause after planning so the user can review the plan. Return the message for the user."""
    state.update(status="paused", awaitingApproval=True)
    return ("The plan is ready. Review or edit %s and %s, then run %s to approve it." % (
        _rel("run", "plan.md"), _rel("run", "steps.json"), cmd_name(config, "go")))


# --- hook handlers ---------------------------------------------------------------

def work_in_flight(hook_input):
    """True while a subagent, workflow or teammate is running. Shell tasks and monitors do not count: a dev
    server must not hold a phase open forever."""
    tasks = hook_input.get("background_tasks")
    return isinstance(tasks, list) and any(isinstance(t, dict) and t.get("type") in IN_FLIGHT_TASKS for t in tasks)


def gate_mark(state):
    """What must stay the same between a check and recording its result."""
    return (state.get("status"), (state.get("owner") or {}).get("session"), state.get("phase"), state.get("stepId"),
            state.get("attempt", 0), state.get("createdAt"))


def take_gate(root, config, hook_input):
    """Record that this Stop runs the check. Return (reloaded state, None), or (None, Stop output) when it must
    not run."""
    def apply(state):
        if state.get("status") != "active" or not is_owner(state, hook_input):
            raise Unchanged((None, None))
        running = state.get("gate") or {}
        if seconds_since(running.get("at")) < stop_limit(config):
            raise Unchanged((None, {"systemMessage": (
                "[specloop] a check is marked as running since %s, so this stop ran none. If no check is running, "
                "%s clears the mark." % (running.get("at"), cmd_name(config, "go")))}))
        state["gate"] = {"session": hook_input.get("session_id"), "at": now()}
        return state, None
    return update_state(root, apply)


def release_gate(root):
    def apply(state):
        if "gate" not in state:
            raise Unchanged()
        del state["gate"]
    try:
        update_state(root, apply)
    except (LockBusy, StateCorrupt):
        pass


def evaluate_gate(root, config, state):
    """Steps file checks, phase check, quality gates and replan validation. Holds no lock and records nothing."""
    replanning = in_replan(config, state)
    if in_step(state) and not replanning and os.path.exists(replan_path(root, state)):
        return {"result": "replan"}
    limit = config.get("maxOutputChars", 4000)
    violation = steps_file_violation(root, state) if in_step(state) and not replanning else None
    if violation:
        return {"result": "fail", "details": head(violation, limit), "full": violation}
    result, details, full = check_phase(root, config, phase_graph(config, state)[state["phase"]], state)
    outcome = {"result": result, "details": details, "full": full}
    if result == "pass":
        outcome = run_quality_gates(root, config, state, outcome)
        if outcome["result"] != "pass":
            return outcome
    if result == "pass" and replanning:
        data, errors = replan_candidate(root, state)
        if errors:
            full = "%s may only change pending or active steps: %s\n%s" % (
                _rel("run", "steps.json"), errors[0], "\n".join(errors[1:]))
            return {"result": "fail", "details": head(full, limit), "full": full}
        outcome["replan"] = data
    elif (result == "pass" and is_plan_phase(config, state)
          and not config["feature"].get("requirePlanApproval", True)):
        outcome["plan"], outcome["planError"] = read_plan(root, config, state)
    return outcome


def is_plan_phase(config, state):
    return is_feature(state) and not in_step(state) and state["phase"] == config["feature"].get("planPhase")


def handle_stop(root, hook_input):
    state = load_state(root)
    if not state or state.get("status") != "active":
        return None
    if not is_owner(state, hook_input) or work_in_flight(hook_input):
        return None
    config = load_config(root)
    state, output = take_gate(root, config, hook_input)
    if state is None:
        return output
    try:
        output = run_gate(root, config, state, hook_input)
    except Exception:
        release_gate(root)
        raise
    return add_completion_notice(root, output)


def run_gate(root, config, state, hook_input):
    """Check with no lock, record the result under the lock if it is still current, then commit with no lock."""
    mark, phase = gate_mark(state), state["phase"]
    outcome = evaluate_gate(root, config, state)
    head = head_sha(root, config) if in_step(state) and outcome["result"] == "pass" else None

    def apply(current):
        if gate_mark(current) != mark:
            current.pop("gate", None)
            print("[specloop] dropped the result of phase '%s': the workflow changed during the check" % phase,
                  file=sys.stderr)
            return None
        result = apply_gate(root, config, current, outcome, hook_input)
        if result is not COMMIT_PENDING:
            current.pop("gate", None)
        elif head:
            current.setdefault("commitBase", head)  # a retry keeps the base from before the first commit
        return result

    out = update_state(root, apply)
    if out is not COMMIT_PENDING:
        return out
    state = load_state(root) or state
    commit = run_commit(root, config, state)
    return update_state(root, lambda current: apply_commit(root, config, current, commit, state, hook_input))


def apply_gate(root, config, state, outcome, hook_input):
    """Record the result of a gate on the reloaded state. Return the Stop hook output, or COMMIT_PENDING."""
    session = hook_input.get("session_id")
    if outcome["result"] == "replan":
        return request_replan(root, config, state, session)
    result, details, full = outcome["result"], outcome["details"], outcome["full"]
    record_baseline(state, outcome.get("qualityBaseline"))
    if outcome.get("quality"):
        record_quality(state, outcome["quality"])
        write_quality_report(root, config, state, outcome)
    phase = state["phase"]
    if result == "broken":
        return pause_for_broken_gate(config, state, session, outcome)
    graph = phase_graph(config, state)
    state["iter"] = state.get("iter", 0) + 1
    add_history(state, session, phase=phase, result=result, iter=state["iter"], **effective_agent(config, state, phase))
    if result in ("pass", "reject") and verdict_check(config, state):
        seal_attempt(root, config, state)

    if result == "pass":
        clear_failure(root)
        state["lastFailure"] = None
        if in_replan(config, state):
            return replan_adopted(root, config, state, adopt_replan(root, config, state, outcome["replan"]))
        if is_plan_phase(config, state):
            if config["feature"].get("requirePlanApproval", True):
                return {"systemMessage": "[specloop] " + await_approval(root, config, state)}
            if outcome.get("planError"):
                return {"systemMessage": "[specloop] " + outcome["planError"]}
            approve_plan(root, config, state, outcome["plan"])
            return {"decision": "block", "reason": "Plan approved. %s starts now.\n\n%s" % (
                step_label(state)[0], phase_prompt(root, config, state))}
        next_phase = graph[phase].get("next", DONE)
        if in_step(state) and next_phase in (COMMIT, DONE):
            return COMMIT_PENDING
        if next_phase == DONE:
            state.update(phase=DONE, status="done")
            return {"systemMessage": "[specloop] all phases passed - done."}
        enter_phase(root, config, state, next_phase)
        output = {"decision": "block", "reason": "Phase '%s' passed (%s). Now entering phase '%s'.\n\n%s" % (
            phase, details, next_phase, phase_prompt(root, config, state))}
        warning = plan_size_warning(root, config) if phase == "plan" and not is_feature(state) else None
        if warning:
            output["systemMessage"] = "[specloop] " + warning
        return output

    write_failure(root, full)
    failure_file = _rel("run", FAILURE_FILE)
    if result == "reject":
        archive_review(root, config, state)
        on_reject = graph[phase]["check"].get("onReject", "implement")
        escalated = escalate_after_rejects(root, config, state, session, phase, on_reject)
        if escalated:
            return escalated
        enter_phase(root, config, state, on_reject)
        state["lastFailure"] = "review rejected"
        if is_delegated(config, state):
            reason = "Review requested changes. Back to phase '%s'. Full review: %s\n\n%s" % (
                state["phase"], failure_file, phase_prompt(root, config, state))
        else:
            reason = "Review requested changes. Back to phase '%s'. Address every point below:\n\n%s\n\n%s" % (
                state["phase"], details, phase_instructions(root, config, state))
    else:
        state["lastFailure"] = tail(details, 500)
        if is_delegated(config, state):
            lines = details.strip().splitlines()
            reason = "Phase '%s' is not complete yet: %s. Full details: %s\n\n%s" % (
                phase, lines[0].rstrip(":.") if lines else "check failed", failure_file,
                phase_prompt(root, config, state))
        else:
            reason = "Phase '%s' is not complete yet. %s\n\nKeep working on phase '%s'.\n\n%s" % (
                phase, details, phase, phase_instructions(root, config, state))
    return block_or_stall(root, config, state, phase, reason, session)


def pause_for_broken_gate(config, state, session, outcome):
    """A gate could not give an answer: pause with no iteration used and no failure for the agent to act on.
    The message is for the user."""
    phase = state["phase"]
    state.update(status="paused", pausedFor=outcome["pausedFor"])
    add_history(state, session, phase=phase, result="broken", iter=state.get("iter", 0))
    return {"systemMessage": (
        "[specloop] %s\nThe workflow is paused in phase '%s'; no iteration was used. Fix the gate or install "
        "its tool, then run %s to run the gates again, or run %s to skip the phase." % (
            outcome["details"], phase, cmd_name(config, "go"), cmd_name(config, "advance")))}


def escalate(root, config, state, session, reason, after=None, restart=None, stall=True):
    """Move a stalled run to the escalateTo tier of its run tier. Return the Stop result, or None when the run
    does not escalate (`stall` and escalateOnStall off, no tier, a tier with no escalateTo). Keeps the working tree.
    `after` words the Stop message (default: the iterations in the phase); `restart` is the phase to enter
    (default: the step's initial phase in a step, else the current phase)."""
    try:
        agents = config.get("agents")
        tier = run_tier(config, state)
        if not tier or (stall and not agents.get("escalateOnStall", True)):
            return None
        target = agents["tiers"][tier].get("escalateTo")
        if not target:
            return None
    except Exception:
        return None
    phase = state["phase"]
    iterations = state.get("iter", 0)
    state["tier"] = target
    state["iter"] = 0
    state["lastFailure"] = None
    if restart is None:
        restart = (config["feature"].get("stepInitialPhase", "implement")
                   if in_step(state) and not in_replan(config, state) else phase)
    new_attempt(root, config, state)
    enter_phase(root, config, state, restart)
    add_history(state, session, phase=phase, result="escalated", **{"from": tier, "to": target, "reason": reason})
    return {"decision": "block", "reason": (
        "Escalated from tier %s to tier %s %s. The model cost changes.\n\n%s" % (
            tier, target, after or "after %d iterations in phase '%s'" % (iterations, phase),
            phase_prompt(root, config, state)))}


def escalate_after_rejects(root, config, state, session, phase, on_reject):
    """Count a rejection for the step (single mode: the run). At agents.escalateAfterRejects rejections move the
    run to the next tier and restart the step. Return the Stop result, or None below the threshold or when the
    run cannot escalate."""
    key = str(state["stepId"]) if in_step(state) else "single"
    counts = state.get("rejectCounts")
    if not isinstance(counts, dict):
        counts = state["rejectCounts"] = {}
    counts[key] = counts.get(key, 0) + 1
    limit = (config.get("agents") or {}).get("escalateAfterRejects", 0)
    if not limit or counts[key] < limit:
        return None
    count = counts[key]
    restart = None if in_step(state) and not in_replan(config, state) else on_reject
    escalated = escalate(root, config, state, session, "%d rejections" % count,
                         after="after %d rejections in phase '%s'" % (count, phase), restart=restart, stall=False)
    if escalated:
        counts[key] = 0
    return escalated


def block_or_stall(root, config, state, phase, reason, session=None):
    """Block the stop with `reason`, or escalate or stall when the iteration limit is reached."""
    if state["iter"] >= config.get("maxIterations", 15):
        escalated = escalate(root, config, state, session, "stalled after %d iterations in phase '%s'" % (
            state["iter"], phase))
        if escalated:
            return escalated
        state["status"] = "stalled"
        return {"systemMessage": "[specloop] stalled after %d iterations in phase '%s'. "
                                 "Inspect, then run %s to resume or %s to skip the phase." % (
                                     state["iter"], phase, cmd_name(config, "go"), cmd_name(config, "advance"))}
    return {"decision": "block", "reason": reason}


def commit_failed_reason(config, root, state, label, output):
    if is_delegated(config, state):
        lines = output.strip().splitlines()
        return "Committing %s failed: %s. Full details: %s\n\n%s" % (
            label.lower(), lines[0].rstrip(":.") if lines else "git failed", _rel("run", FAILURE_FILE),
            phase_prompt(root, config, state))
    return "Committing %s failed. Back to phase '%s'. Fix the problem below:\n\n%s\n\n%s" % (
        label.lower(), state["phase"], tail(output, config.get("maxOutputChars", 4000)),
        phase_instructions(root, config, state))


def apply_commit(root, config, state, commit, before, hook_input):
    """The commit of the last step phase has run: apply it to the reloaded state (Stop hook result).

    `before` is the state the commit started from. The commit stands whatever happened meanwhile, but only the
    chat that still drives the workflow gets the next brief."""
    state.pop("gate", None)
    if state.get("stepId") != before.get("stepId") or state.get("createdAt") != before.get("createdAt"):
        print("[specloop] the workflow moved on during the step commit", file=sys.stderr)
        return None
    label = step_label(state)[0]
    kind, text = finish_step(root, config, state, commit, hook_input.get("session_id"))
    drives = state.get("status") == "active" and is_owner(state, hook_input)
    if kind == "failed":
        reason = commit_failed_reason(config, root, state, label, text)
        return block_or_stall(root, config, state, before["phase"], reason, hook_input.get("session_id")) if drives else {
            "systemMessage": "[specloop] committing %s failed; see %s." % (label.lower(), _rel("run", FAILURE_FILE))}
    if kind in ("done", "paused") or not drives:
        return {"systemMessage": "[specloop] " + text}
    return {"decision": "block", "reason": "%s Now starting %s.\n\n%s" % (
        text, step_label(state)[0].lower(), phase_prompt(root, config, state))}


def deny(reason):
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": "[specloop] " + reason}}


def agent_call_rewrite(config, state, tool_input):
    """The input of a main-session Agent call with the phase's required model and effort filled in; None when the
    call already carries them or the phase requires none."""
    required = effective_agent(config, state)
    if not required or not isinstance(tool_input, dict):
        return None
    model = tool_input.get("model")
    if isinstance(model, str) and model.lower() == required.get("model", "").lower():
        required = {k: v for k, v in required.items() if k != "model"}
    if all(tool_input.get(k) == v for k, v in required.items()):
        return None
    return dict(tool_input, **required)


def handle_pretool(root, hook_input):
    state = load_state(root)
    tool = hook_input.get("tool_name", "")
    tool_input = hook_input.get("tool_input") or {}
    command = tool_input.get("command") if tool == "Bash" else None
    switches_mode = isinstance(command, str) and MODE_COMMAND.search(command) is not None
    if switches_mode and hook_input.get("agent_id"):  # whatever the status: the choice outlives a pause
        return deny("'run.sh quality mode' is not for subagents: it changes where the gates run. Report back to "
                    "the main chat instead.")
    if not state or state.get("status") != "active":
        return None
    config = load_config(root)
    phase = state["phase"]
    owner = is_owner(state, hook_input)

    if tool in AGENT_TOOLS:
        agents = config.get("agents")
        if (owner and not hook_input.get("agent_id") and isinstance(agents, dict)
                and agents.get("enforce") is True and is_delegated(config, state)):
            rewritten = agent_call_rewrite(config, state, tool_input)
            if rewritten is not None:  # no permissionDecision: the normal permission flow still applies
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": rewritten}}
        return None

    if tool in EDIT_TOOLS:
        rel = relative_to_project(root, tool_input.get("file_path") or tool_input.get("notebook_path"))
        protected = [_rel(n) for n in ("state.json", "config.json", "config.local.json",
                                                "defaults.json", "engine.py")]
        if rel in protected:
            return deny("%s is managed by specloop; use the %s* commands." % (rel, cmd_name(config, "")))
        in_run = (rel or "").startswith(_rel("run") + "/")
        if not owner:
            if in_run and not hook_input.get("agent_id"):
                return deny("%s/ belongs to the chat that drives the workflow. Run %s here to take it over." % (
                    _rel("run"), cmd_name(config, "go")))
            return None
        if is_protected_path(config, rel):
            return deny("%s is protected by a quality gate. Only a person may allow a change, with %s." % (
                rel, cmd_name(config, "quality accept")))
        allowed = phase_graph(config, state).get(phase, {}).get("allowEdits")
        if allowed is not None and (rel is None or not any(rel.startswith(p) for p in allowed)):
            return deny("phase '%s' only allows editing %s, not %s." % (
                phase, ", ".join(allowed), rel or "a path outside the project"))
        # Claude Code sets agent_id in hook input only for tool calls made inside a subagent.
        if (config["feature"].get("enforceDelegation") and is_delegated(config, state)
                and not hook_input.get("agent_id") and not in_run):
            return deny("phase '%s' is delegated: start one subagent (subagent_type %s) with the phase "
                        "brief and let it make this edit. The main session may only edit %s/." % (
                            phase, phase_subagent(config, state), _rel("run")))

    if tool == "Bash":
        command = tool_input.get("command", "")
        if switches_mode and not owner:
            return deny("'run.sh quality mode' belongs to the chat that drives the workflow. Run %s here to take "
                        "it over." % cmd_name(config, "go"))
        if isinstance(command, str) and GUARDED_COMMANDS.search(command):
            return deny("only the user may run 'run.sh advance' and 'run.sh quality accept'. Ask them to type %s or %s." % (
                cmd_name(config, "advance"), cmd_name(config, "quality accept")))
        for blocked in config.get("blockedCommandsUntilDone", []) if owner else []:
            if blocked in command:
                return deny("'%s' is not allowed until the workflow is done (phase '%s')." % (blocked, phase))
        if is_feature(state):
            for blocked in config["feature"].get("blockedCommands", []):
                if blocked in command:
                    return deny("'%s' is not allowed while a feature run is active: specloop owns the feature "
                                "branch %s and makes the step commits itself. Run %s first if the user wants to "
                                "do this by hand." % (blocked, state.get("branch", "-"), cmd_name(config, "pause")))
    return None


def typed_command(config, hook_input):
    """Name of the specloop command in the prompt, when its first token is one; only a typed command counts."""
    prompt = hook_input.get("prompt")
    tokens = prompt.split(None, 1) if isinstance(prompt, str) else []
    for name in ("go",) + OWNER_ONLY_COMMANDS:
        if tokens and tokens[0] == cmd_name(config, name):
            return name
    return None


def claim_workflow(root, session):
    """Store this chat as the owner. A different owner is recorded for cmd_go, which reports the takeover."""
    def apply(state):
        previous = (state.get("owner") or {}).get("session")
        if state.get("status") not in CLAIMABLE_STATUSES or previous == session:
            raise Unchanged()
        if previous:
            state["ownerChangedFrom"] = previous
        state["owner"] = {"session": session, "since": now()}
        add_history(state, session, phase=state.get("phase"), result="takeover" if previous else "claimed")
    update_state(root, apply)


def handle_prompt_command(root, config, state, hook_input):
    """UserPromptSubmit runs before a typed command's shell line. Return a block, or None to let it run."""
    command = typed_command(config, hook_input)
    session = hook_input.get("session_id")
    if command == "go" and session and state.get("status") in CLAIMABLE_STATUSES:
        if (state.get("owner") or {}).get("session") == session:
            return None
        if is_feature(state) and state.get("branch") and check_feature_branch(root, config, state):
            return None  # cmd_go refuses and reports it, so the workflow stays with its owner
        try:
            claim_workflow(root, session)
        except LockBusy:
            return {"decision": "block", "reason": "[specloop] specloop is busy. Run %s again." % cmd_name(config, "go")}
    elif command in OWNER_ONLY_COMMANDS and state.get("status") == "active" and not is_owner(state, hook_input):
        return {"decision": "block", "reason": "[specloop] another chat drives this workflow. Run %s here to take it "
                "over, or %s to stop it first." % (cmd_name(config, "go"), cmd_name(config, "pause"))}
    return None


def handle_context(root, event, hook_input=None):
    hook_input = hook_input or {}
    state = load_state(root)
    output = workflow_context(root, event, state, hook_input)
    if event == "SessionStart":
        notice = safe_update_notice(root, state)
        if notice:
            output = dict(output or {}, systemMessage=notice)
    return output


def workflow_context(root, event, state, hook_input):
    if not state:
        return None
    config = load_config(root)
    if event == "UserPromptSubmit":
        blocked = handle_prompt_command(root, config, state, hook_input)
        if blocked:
            return blocked
        state = load_state(root)
        if not state:
            return None
    status = state.get("status")
    if status == "active":
        if not is_owner(state, hook_input):
            if event != "SessionStart":
                return None
            notice = "[specloop] another chat owns the workflow on %s. Run %s here to take it over." % (
                state.get("branch") or state.get("spec", "?"), cmd_name(config, "go"))
            return {"systemMessage": notice,
                    "hookSpecificOutput": {"hookEventName": event, "additionalContext": notice}}
        text = header(state, config)
        if any(gate_place(gate, "github") == "github" for gate in quality_gates(config).values()):
            text += ("\n[specloop] Quality gates can run on GitHub. If the user asks to change where they run, run "
                     "`sh .claude/specloop/run.sh quality mode local|github|mixed` (add --save to keep it).")
        if is_delegated(config, state):
            text += ("\n[specloop] Phase '%s' is delegated: start one subagent (subagent_type %s) with the phase brief, "
                     "relay a short summary, and finish your turn; do not do the phase's work yourself. If the "
                     "user's message is about something else, answer that first and say the workflow is waiting." % (
                         state["phase"], phase_subagent(config, state)))
        if event == "SessionStart" or state.get("iter", 0) == 0:
            text += "\n\n" + phase_prompt(root, config, state)
        elif state.get("lastFailure"):
            text += "\nLast check failure: " + state["lastFailure"]
    elif status == "ready":
        text = "[specloop] spec %s is loaded; development starts when the user runs %s." % (
            state.get("spec"), cmd_name(config, "go"))
    else:
        return None
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


# --- manual commands ---------------------------------------------------------------

def cmd_init(root, spec, mode="single"):
    config = load_config(root)
    if not spec or not os.path.exists(os.path.join(root, spec)):
        return "Spec file not found: %r" % spec
    feature = mode == "feature"
    phase = config["feature"].get("planPhase", "feature-plan") if feature else config.get("initialPhase", "plan")

    def apply(state):
        if state.get("status") in RUNNING_STATUSES:
            first = "%s, then " % cmd_name(config, "pause") if state["status"] == "active" else ""
            raise Unchanged("A workflow is %s, so no spec was loaded. Run %s%s first." % (
                state["status"], first, cmd_name(config, "reset")))
        # Stale plan.md / review.md from an earlier run would pass the new run's gates.
        if os.path.isdir(run_dir(root)):
            shutil.rmtree(run_dir(root))
        os.makedirs(run_dir(root))
        state.clear()
        state.update({"status": "ready", "mode": mode, "phase": phase, "spec": spec.replace("\\", "/"),
                      "iter": 0, "attempt": 0, "history": [], "createdAt": now()})

    refused = update_state(root, apply)
    if refused:
        return refused
    if feature:
        return "Spec loaded in feature mode: %s. Run %s to create the feature branch and start planning." % (
            spec, cmd_name(config, "go"))
    out = "Spec loaded: %s. Run %s to start development." % (spec, cmd_name(config, "go"))
    warning = spec_size_warning(root, config, spec)
    return out + "\n\n" + warning if warning else out


def cmd_go(root):
    config = load_config(root)
    state = load_state(root)
    if not state:
        return "No spec loaded. Run %s <path> first." % cmd_name(config, "spec")
    if state["status"] == "done":
        return "Workflow already done. Run %s and %s to start a new one." % (
            cmd_name(config, "reset"), cmd_name(config, "spec"))
    errors = validate_quality(root, config, state)
    if errors:
        return quality_errors_message(config, errors)
    errors = validate_config(config)
    if errors:
        return config_errors_message(config, errors)
    plan, replan = None, None
    if is_feature(state):
        if state.get("branch"):
            error = check_feature_branch(root, config, state)
        else:
            error = start_feature_branch(root, config, state)
        if error:
            return "Not started: %s" % error
        if state["status"] == "paused" and state.get("awaitingApproval"):
            plan, error = read_plan(root, config, state)
            if error:
                return error
        if state["status"] == "stalled" and state.get("replanRequested"):
            replan, errors = replan_candidate(root, state)
            if errors:
                return "The replan cannot be adopted yet:\n%s\n\nFix %s, then run %s again." % (
                    "\n".join(errors), _rel("run", "steps.json"), cmd_name(config, "go"))
    branch = {k: state[k] for k in ("branch", "baseRef", "preexistingUntracked") if k in state}
    if not is_feature(state) and "baseRef" not in state:
        branch.update(single_mode_baseline(root, config))
    fingerprints = None if "qualityFingerprints" in state else quality_fingerprints(root, config)

    def apply(current):
        if not current or current["status"] == "done":
            raise Unchanged("The workflow changed while %s ran. Run %s to see it." % (
                cmd_name(config, "go"), cmd_name(config, "status")))
        current.update(branch)
        if fingerprints is not None and "qualityFingerprints" not in current:
            current["qualityFingerprints"] = fingerprints
        return resume(root, config, current, plan, replan)
    out = update_state(root, apply)
    for note in (stale_override_warning(root, config, state), missing_agent_note(root, config, state)):
        if note:
            out += "\n\n" + note
    return out


def resume(root, config, state, plan, replan):
    """Everything cmd_go changes in the state, on the reloaded state. Return the command's output."""
    state.pop("gate", None)  # left behind by a killed Stop hook, it would hold every later check back
    state.pop("pausedFor", None)  # a broken gate runs again on the next stop
    if plan is not None:
        approve_plan(root, config, state, plan)
    if replan is not None and adopt_replan(root, config, state, replan) == "done":
        state.pop("ownerChangedFrom", None)
        return "Replan adopted; no steps remain. " + completion_message(config, state)
    if state["status"] == "stalled":
        state["iter"] = 0
    state["status"] = "active"
    takeover = "ownerChangedFrom" in state
    state.pop("ownerChangedFrom", None)
    if takeover:
        new_attempt(root, config, state)
    # A workflow paused across the upgrade to attempts has no directory yet.
    os.makedirs(attempt_path(root, state), exist_ok=True)
    out = header(state, config) + "\n\n" + phase_prompt(root, config, state)
    if takeover:
        return ("[specloop] This chat now drives the workflow. Stop any subagent still running in the previous "
                "chat.\n" + out)
    return out


def cmd_pause(root):
    config = load_config(root)

    def apply(state):
        if state.get("status") not in RUNNING_STATUSES:
            raise Unchanged("Nothing to pause.")
        state["status"] = "paused"
        return "Workflow paused at phase '%s'. Run %s to resume." % (state["phase"], cmd_name(config, "go"))
    return update_state(root, apply)


def waive_gates(root, config, state):
    """Record in state.qualityWaived the gates that advancing past the current phase skips: the ones the Stop would
    run now (same phase and `steps` selection). Reads config and state only; runs no gate and no git call."""
    try:
        selected = selected_gates(config, state)
    except Exception as e:
        print("[specloop] could not select the gates to waive: %s" % e, file=sys.stderr)
        return
    if not selected:
        return
    waived = state.get("qualityWaived")
    waived = waived if isinstance(waived, list) else []
    step_id = state.get("stepId") if is_feature(state) and in_step(state) else None
    for name, _ in selected:
        entry = {"gate": name, "phase": state["phase"], "at": now()}
        if step_id is not None:
            entry["stepId"] = step_id
        waived.append(entry)
    state["qualityWaived"] = waived
    write_person_sections(root, state)


def cmd_advance(root):
    state = load_state(root)
    if not state or state["phase"] == DONE:
        return "Nothing to advance."
    config = load_config(root)
    head = head_sha(root, config) if in_step(state) else None
    replan = None
    if in_replan(config, state):
        # Force-passing the replan phase adopts the current steps.json if it is acceptable.
        replan, errors = replan_candidate(root, state)
        if errors:
            return "The replan cannot be adopted:\n%s" % "\n".join(errors)

    def apply(current):
        if not current or current["phase"] == DONE:
            raise Unchanged("Nothing to advance.")
        current.pop("pausedFor", None)  # skipping the phase skips its broken gate
        waive_gates(root, config, current)
        if in_replan(config, current) and replan is not None:
            add_history(current, None, phase=current["phase"], result="skipped")
            if adopt_replan(root, config, current, replan) == "done":
                return "Replan adopted; no steps remain. " + completion_message(config, current)
            return "Replan adopted. Now in %s, phase '%s'." % (step_label(current)[0].lower(), current["phase"])
        clear_failure(root)
        add_history(current, None, phase=current["phase"], result="skipped")
        if verdict_check(config, current):
            seal_attempt(root, config, current)  # advancing past a review uses it, so it is not late
        if is_plan_phase(config, current):
            return await_approval(root, config, current)
        next_phase = phase_graph(config, current)[current["phase"]].get("next", DONE)
        if in_step(current) and next_phase in (COMMIT, DONE):
            # Advancing out of the last step phase commits the step; it never skips the commit.
            current["iter"] = current.get("iter", 0) + 1
            if head:
                current.setdefault("commitBase", head)
            return COMMIT_PENDING
        if next_phase == DONE:
            current.update(phase=DONE, status="done")
        else:
            enter_phase(root, config, current, next_phase)
        return "Advanced to phase '%s'." % current["phase"]

    out = update_state(root, apply)
    return advance_commit(root, config) if out is COMMIT_PENDING else out


def advance_commit(root, config):
    """Commit the step /advance moved past. git runs with no lock, then the result goes to the reloaded state."""
    state = load_state(root)
    step_id, label = state.get("stepId"), step_label(state)[0]
    commit = run_commit(root, config, state)

    def apply(current):
        if current.get("stepId") != step_id:
            raise Unchanged("The commit stands, but the workflow moved on while it ran.")
        kind, text = finish_step(root, config, current, commit)
        if kind == "failed":
            return "Committing %s failed; the step is back in phase '%s'.\n\n%s" % (
                label.lower(), current["phase"], tail(text, config.get("maxOutputChars", 4000)))
        if kind == "next":
            return "%s Now in %s, phase '%s'." % (text, step_label(current)[0].lower(), current["phase"])
        return text
    return update_state(root, apply)


def cmd_status(root):
    state = load_state(root)
    if not state:
        return "No workflow state."
    config = load_config(root)
    late = late_reviews(root, config, state)
    extra = quality_status_lines(config, state) + agent_status_lines(config, state)
    if is_feature(state):
        return "\n".join([feature_status(root, state)] + late + extra)
    return "\n".join([json.dumps(dict(state, lateReviews=late) if late else state, indent=2)] + extra)


def feature_status(root, state):
    """Readable summary of a feature run: branch, phase and one line per step."""
    lines = ["[specloop] feature run, status=%s" % state.get("status"), "spec: %s" % state.get("spec")]
    if state.get("branch"):
        lines.append("branch: %s (base %s)" % (state["branch"], (state.get("baseRef") or "")[:7]))
    else:
        lines.append("branch: - (created by the first go)")
    lines.append("phase: %s, iteration %d" % (state.get("phase"), state.get("iter", 0)))
    owner = state.get("owner")
    lines.append("owner: %s (since %s)" % (owner["session"][:8], owner["since"]) if owner
                 else "owner: none (every chat drives this workflow)")
    steps, note = (state.get("approvedSteps") or {}).get("steps"), ""
    if steps is None:
        try:
            with open(os.path.join(run_dir(root), "steps.json"), encoding="utf-8") as f:
                steps, note = json.load(f)["steps"], "not approved yet, "
            steps = [s for s in steps if isinstance(s, dict)]
        except (OSError, ValueError, KeyError, TypeError):
            lines.append("steps: no plan yet")
            return "\n".join(lines)
    done = sum(1 for s in steps if s.get("status") in LOCKED_STATUSES)
    lines.append("steps (%s%d/%d done):" % (note, done, len(steps)))
    rows = [(str(s.get("id", "?")), str(s.get("status", "?")), (s.get("commit") or "-")[:7], str(s.get("title", "")))
            for s in steps]
    width_id = max([len(r[0]) for r in rows] or [0])
    width_status = max([len(r[1]) for r in rows] or [0])
    for step_id, status, sha, title in rows:
        lines.append("  %s  %s  %-7s  %s" % (step_id.rjust(width_id), status.ljust(width_status), sha, title))
    return "\n".join(lines)


def _result_text(record):
    """'pass', 'fail, metric 70' or 'broken (command not found)' for one entry of state.qualityResults."""
    result = str(record.get("result", "?"))
    if _metric_number(record.get("metric")) is not None:
        result += ", metric %s" % _number_text(record["metric"])
    if record.get("reason") and result.split(",")[0] in ("broken", "skipped"):
        result += " (%s)" % str(record["reason"]).strip().rstrip(".")
    return result


def _waived_text(entry):
    if isinstance(entry, dict):
        text = str(entry.get("gate", "?"))
        if entry.get("phase"):
            text += " in phase %s" % entry["phase"]
        if entry.get("stepId") is not None:
            text += ", step %s" % entry["stepId"]
        return text
    return str(entry)


def _ran_text(record):
    """Where a stored result ran, the address of the gate's last GitHub run and why a fallback happened, each led
    by ", "."""
    parts = []
    if record.get("ranOn"):
        parts.append("ran on GitHub" if record["ranOn"] == "github" else "ran locally")
    url = record.get("url") or record.get("lastUrl")
    if url:
        parts.append("last GitHub run %s" % url)
    if record.get("githubReason"):
        parts.append("GitHub gave no result: %s" % _one_line(str(record["githubReason"])).rstrip("."))
    return "".join(", " + part for part in parts)


def quality_status_lines(config, state):
    """Lines of /status on quality gates: one per gate from the last run, then the waived gates. Never raises."""
    try:
        lines = []
        places = has_github_gates(config)
        results = state.get("qualityResults")
        for name, record in (results.items() if isinstance(results, dict) else []):
            if not isinstance(record, dict):
                continue
            where = "phase %s" % record.get("phase")
            if record.get("stepId") is not None:
                where += ", step %s" % record["stepId"]
            lines.append("quality: %s %s (%s)%s" % (
                name, _result_text(record), where, _ran_text(record) if places else ""))
        waived = state.get("qualityWaived")
        for entry in (waived if isinstance(waived, list) else []):
            lines.append("quality waived: %s" % _waived_text(entry))
        return lines
    except Exception as e:
        return ["quality: unknown (%s)" % e]


def _settings_text(settings):
    parts = ["%s %s" % (key, settings[key]) for key in ("model", "effort") if key in settings]
    return ", ".join(parts) or "-"


def _agent_graph_lines(config, state):
    """One line per delegated phase of the graphs the run uses: its effective settings."""
    feature = is_feature(state)
    probes = [("phase", {"mode": state.get("mode")}, config.get("phases"))]
    if feature:
        probes = [("plan", {"mode": "feature"}, config["feature"].get("planPhases")),
                  ("step", {"mode": "feature", "stepId": "1"}, config["feature"].get("stepPhases"))]
    lines = []
    for label, probe, graph in probes:
        for name, entry in (graph or {}).items():
            if not isinstance(entry, dict) or not entry.get("delegate"):
                continue
            probe_state = dict(probe, phase=name, tier=state.get("tier"))
            lines.append("agent %s %s: %s" % (label, name, _settings_text(effective_agent(config, probe_state))))
    return lines


def agent_status_lines(config, state):
    """Lines of /status on agent settings: the tier, the escalation, the settings of each delegated phase and
    unused tier entries. Empty when no tier and no phase `agent` key is in use. Never raises."""
    try:
        errors = validate_agents(config)
        graphs = [g for _, g in _phase_graphs(config)]
        keyed = any(isinstance(p, dict) and "agent" in p for g in graphs for p in g.values())
        tier = run_tier(config, state)
        if not errors and not keyed and not tier:
            return []
        if errors:
            return ["agents: invalid, settings are not applied"] + ["agents error: %s" % e for e in errors]
        lines = ["agents: tier %s" % (tier or "-")]
        history = state.get("history")
        escalated = [h for h in (history if isinstance(history, list) else [])
                     if isinstance(h, dict) and h.get("result") == "escalated"]
        if escalated:
            last = escalated[-1]
            lines.append("agents: escalated from tier %s to tier %s (%s)" % (
                last.get("from"), last.get("to"), last.get("reason")))
        lines += _agent_graph_lines(config, state)
        lines += ["agents: unused tier entry %s.%s (no delegated phase of that name)" % pair
                  for pair in unused_tier_entries(config)]
        return lines
    except Exception as e:
        return ["agents: unknown (%s)" % e]


def relative_age(stamp):
    """'checked 5m ago', 'checked 3h ago' or 'checked 2d ago' for an ISO time; 'never checked' when
    it is missing or invalid. A time in the future counts as just now."""
    try:
        seconds = (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()
    except (TypeError, ValueError):
        return "never checked"
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return "checked %dm ago" % minutes
    if minutes < 24 * 60:
        return "checked %dh ago" % (minutes // 60)
    return "checked %dd ago" % (minutes // (24 * 60))


def update_status_line(root, config):
    """The 'update: ...' line of /status. Reads local files only, makes no git calls and never
    raises."""
    try:
        if update_mode(config) == "off":
            return "update: off"
        source = read_manifest_source(root)
        reason = update_unavailable(source)
        if reason:
            return "update: unavailable (%s)" % reason.rstrip(".")
        data = load_update_state(root)
        age = relative_age(data.get("checkedAt"))
        version = available_version(root, source, data)
        if version:
            installed = _read_version_file(_path(root, "VERSION")) or "unknown"
            return "update: installed %s, available %s (%s)" % (installed, version, age)
        if data.get("error"):
            return "update: last check failed (%s)" % str(data["error"]).strip().rstrip(".")
        return "update: up to date (%s)" % age
    except Exception as e:
        return "update: unknown (%s)" % e


def status_output(root):
    """What `engine.py status` prints: the workflow state, then the update line."""
    output = cmd_status(root)
    try:
        config = load_config(root)
    except Exception as e:
        return "%s\nupdate: unknown (%s)" % (output, e)
    return "%s\n%s" % (output, update_status_line(root, config))


SHELL_WORDS = frozenset((":", ".", "[", "[[", "alias", "case", "cd", "command", "do", "done", "echo", "elif", "else",
                         "eval", "exec", "exit", "export", "false", "fi", "for", "if", "pwd", "printf", "read",
                         "return", "set", "shift", "source", "test", "then", "time", "trap", "true", "type",
                         "ulimit", "umask", "unset", "until", "wait", "while"))
ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def gate_tool(command):
    """The first word of a gate's command that names a program: leading VAR=value words are skipped. None when
    there is none or the command starts with shell syntax."""
    if not isinstance(command, str):
        return None
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    for word in words:
        if not ENV_ASSIGNMENT.match(word):
            return None if (word in SHELL_WORDS or word[:1] in "$(`{!<>") else word
    return None


def missing_tool(root, command):
    """The program a gate's command starts with when it is neither on PATH nor a file of the project, else None.
    Shell builtins and keywords are not judged."""
    word = gate_tool(command)
    if not word:
        return None
    if "/" in word or "\\" in word:
        path = word if os.path.isabs(word) else os.path.join(root, word)
        return None if os.path.exists(path) else word
    return None if shutil.which(word) else word


def _quoted(text):
    return '"%s"' % text if re.search(r"\s", text) else text


def install_command(root):
    """The command that installs the kit into this project again, as the installer recorded it, and where to run
    it."""
    source = read_manifest_source(root)
    source = source if isinstance(source, dict) else {}
    command = " ".join(["python install.py", _quoted(root)] + installer_args(source))
    path = source.get("path")
    return "%s, run from %s" % (command, _quoted(path) if isinstance(path, str) and path else "the specloop clone")


def quality_budget_warning(root, config):
    """A line when quality.timeoutSec is above what the installed Stop hook leaves, else None."""
    configured, effective = quality_timeout(config), quality_budget(root, config)
    if configured <= effective:
        return None
    return ("Warning: quality.timeoutSec is %s s, but the installed Stop hook leaves %s s for the gates, so that is "
            "the budget in force. Install again to size the hook: %s." % (
                _seconds_text(configured), _seconds_text(effective), install_command(root)))


def quality_list_lines(root, config, state):
    gates, results = quality_gates(config), state.get("qualityResults")
    results = results if isinstance(results, dict) else {}
    if not gates:
        return ["No quality gates are configured (see docs/quality-gates.md)."]
    lines = ["Quality gates (%d, in the order they run):" % len(gates)]
    places, mode = has_github_gates(config), current_mode(config, state)
    for name, gate in gates.items():
        if not isinstance(gate, dict):
            lines.append("  %s: invalid (a gate must be an object)" % name)
            continue
        phases = gate.get("phases", DEFAULT_GATE_PHASES)
        last = results.get(name)
        runs = ""
        if places:
            runs = "runs on GitHub, " if gate_place(gate, mode) == "github" else "runs locally, "
        lines.append("  %s: phases %s, level %s, steps %s, %slast result: %s%s" % (
            name, ", ".join(map(str, phases)) if isinstance(phases, list) else str(phases),
            gate.get("level", "block"), gate.get("steps", "each"), runs,
            _result_text(last) if isinstance(last, dict) else "not run",
            _ran_text(last) if places and isinstance(last, dict) else ""))
    return lines


def quality_tool_lines(root, config):
    missing = []
    for name, gate in quality_gates(config).items():
        tool = missing_tool(root, gate.get("command")) if isinstance(gate, dict) else None
        if tool:
            missing.append("  %s: %s" % (name, tool))
    return ["Tools not found on PATH or in the project (gate: program):"] + missing if missing else []


def quality_usage(config):
    quality = cmd_name(config, "quality")
    return "\n".join([
        "Usage: %s [run [--local|--github] [gate...]|init [preset]|mode [local|github|mixed [--save]]|accept]" % quality,
        "  %s                  list the gates, their last results and problems with the setup" % quality,
        "  %s run [--local|--github] [gate...]   run gates now, outside the workflow" % quality,
        "  %s init [preset]    set up gates for this project" % quality,
        "  %s mode [local|github|mixed [--save]]   show or change where the gates run" % quality,
        "  %s accept           accept changes to protected files, the quality block and forbidden lines" % quality,
    ])


def _check_command(phase):
    """The command of a phase's `command` check with its spaces normalized, or None."""
    check = phase.get("check") if isinstance(phase, dict) else None
    if not (isinstance(check, dict) and check.get("type") == "command" and isinstance(check.get("command"), str)):
        return None
    return " ".join(check["command"].split()) or None


def duplicate_check_warnings(config, mode):
    """A warning for each implement check that runs the command of implement gates on GitHub, so that the command
    still runs locally first. A step phase without a check of its own carries the check object of `phases`."""
    top = (config.get("phases") or {}).get("implement") or {}
    step = (config["feature"].get("stepPhases") or {}).get("implement") or {}
    checks = [("phases.implement.check", top, '"phases": {"implement": {"check": null}}')]
    if step.get("check") is not top.get("check"):
        checks.append(("feature.stepPhases.implement.check", step,
                       '"feature": {"stepPhases": {"implement": {"check": null}}}'))
    remote = {}
    for name, gate in quality_gates(config).items():
        phases = gate.get("phases", DEFAULT_GATE_PHASES)
        if (gate_place(gate, mode) == "github" and _string_list(phases) and "implement" in phases
                and isinstance(gate.get("command"), str)):
            remote[name] = gate
    warnings = []
    for where, phase, setting in checks:
        command = _check_command(phase)
        same = {n: g for n, g in remote.items() if " ".join(g["command"].split()) == command}
        if not same:
            continue
        one = len(same) == 1
        text = ("Warning: %s runs the same command as %s %s, which %s on GitHub, so it still runs locally first. "
                "To run it only on GitHub, set %s in %s or %s."
                % (where, "gate" if one else "gates", ", ".join(same), "runs" if one else "run", setting,
                   _rel("config.json"), _rel("config.local.json")))
        if all(g.get("steps") == "last" for g in same.values()):
            text += (" %s only on the last step, so the other steps would then not run it."
                     % ("The gate runs" if one else "The gates run"))
        if all(g.get("level", "block") != "block" for g in same.values()):
            text += (" %s, so a failure would then not block."
                     % ("The gate only warns" if one else "The gates only warn"))
        warnings.append(text)
    return warnings


def quality_overview(root, config):
    try:
        state = load_state(root) or {}
    except Exception:  # an unreadable state must not hide the setup
        state = {}
    lines = quality_list_lines(root, config, state)
    reason = unreadable_quality(config)
    errors = validate_quality(root, config, state)
    if errors:
        lines += ["", "Configuration errors:"] + ["- " + e for e in errors]
    if not reason:
        warning = quality_budget_warning(root, config)
        lines += ([""] + [warning]) if warning else []
        duplicates = duplicate_check_warnings(config, current_mode(config, state))
        lines += ([""] + duplicates) if duplicates else []
        tools = quality_tool_lines(root, config)
        lines += ([""] + tools) if tools else []
    return "\n".join(lines)


ACCEPT_STATUSES = ("active", "paused", "stalled")
ACCEPTED_LOG_LIMIT = 50


def accept_refusal(config, state):
    """Why `quality accept` cannot work on this state, or None when a run is going."""
    if state and state.get("status") in ACCEPT_STATUSES:
        return None
    where = "no workflow is loaded" if not state else "the workflow is %s" % state.get("status", "not started")
    return ("Nothing was accepted: %s, and %s accepts changes made during a run (status active, paused or "
            "stalled). Start or resume one with %s." % (where, cmd_name(config, "quality accept"), cmd_name(config, "go")))


def current_forbid_hits(root, config, state):
    """The forbid hits of every gate that are not accepted yet, whatever the gate's phase, once per path and line
    text. Raises ChangedFilesError when git cannot answer. Holds no lock."""
    found: collections.OrderedDict = collections.OrderedDict()
    for gate in quality_gates(config).values():
        for hit in forbid_hits(root, config, state, gate):
            found.setdefault(hit["hash"], hit)
    return list(found.values())


def accept_summary(paths, block_changed, hits):
    """The lines of the accepted-changes log and of the command's output, one per accepted change."""
    changes = ["protected file %s" % path for path in paths]
    if block_changed:
        changes.append("the quality block (config.json or config.local.json)")
    for hit in hits:
        text = hit["text"].strip()
        changes.append("forbidden line %s:%d: %s" % (
            hit["path"], hit["line"], text if len(text) <= MAX_HIT_CHARS else text[:MAX_HIT_CHARS] + "..."))
    return changes


def write_person_sections(root, state):
    """Put the sections a person's commands add (waived gates, accepted changes) into run/quality.md, creating
    the file when no gate has run. Writes nothing when there are none. Never raises."""
    path = quality_report_path(root)
    try:
        lines = []
        for extra in (quality_waived_lines(state), quality_accepted_lines(state)):
            if extra:
                lines += [""] + extra
        if not lines:
            return
        text = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                text = f.read()
        cuts = [c for c in (text.find("\n## Waived gates\n"), text.find("\n## Accepted changes\n")) if c >= 0]
        text = text[:min(cuts)] if cuts else text or "# Quality gates\n\nNo gate has run yet."
        text = text.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
        os.makedirs(run_dir(root), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception as e:
        print("[specloop] could not write %s: %s" % (QUALITY_REPORT, e), file=sys.stderr)


def quality_accept(root, config, args):
    """/sl-quality accept: take the protected files, the quality block and the current forbid hits as the run's
    own. Needs a run. Fingerprints and hits are computed with no lock, then stored through update_state, which
    rechecks the reloaded state."""
    if args:
        return quality_usage(config)
    state = load_state(root)
    refusal = accept_refusal(config, state)
    if refusal:
        return refusal
    fingerprints = quality_fingerprints(root, config)
    if fingerprints is None:
        return "Nothing was accepted: the protected files could not be fingerprinted (see the message above)."
    try:
        hits = current_forbid_hits(root, config, state)
    except (ChangedFilesError, OSError) as e:
        return "Nothing was accepted: the added lines cannot be determined: %s" % (str(e) or e.__class__.__name__)
    seen = state.get("rev")

    def apply(current):
        refusal = accept_refusal(config, current)
        if refusal:
            raise Unchanged(refusal)
        if current.get("rev") != seen:
            raise Unchanged("Nothing was accepted: the workflow changed while %s ran. Run it again." % cmd_name(
                config, "quality accept"))
        paths, block_changed = fingerprint_changes(stored_fingerprints(current), fingerprints)
        changes = accept_summary(paths, block_changed, hits)
        if not changes and stored_fingerprints(current) == fingerprints:
            raise Unchanged("Nothing to accept: the protected files, the quality block and the added lines are "
                            "as the run (or an earlier accept) left them.")
        current["qualityFingerprints"] = fingerprints
        accepted = accepted_hits(current)
        old = current.get("qualityAccepted")
        stored = [h for h in old if isinstance(h, str)] if isinstance(old, list) else sorted(accepted)
        current["qualityAccepted"] = stored + [h["hash"] for h in hits if h["hash"] not in accepted]
        if changes:
            log = current.get("qualityAcceptedLog")
            log = log if isinstance(log, list) else []
            log.append({"at": now(), "changes": changes})
            current["qualityAcceptedLog"] = log[-ACCEPTED_LOG_LIMIT:]
            write_person_sections(root, current)
        if not changes:
            return "Accepted: the fingerprints of this run are recorded now. Nothing differed."
        return ("Accepted for this run:\n%s\nThe gates no longer report these. A later change, or a new forbidden "
                "line, is reported again." % "\n".join("- " + c for c in changes))
    return update_state(root, apply)


def manual_gate_record(name, result, reason, text):
    """(record, output) for a gate that `quality run` judges without running its command."""
    return gate_record({"phase": "manual"}, name, result, None, 0, reason=reason), "[specloop] %s\n" % text


def manual_gate_run(root, config, state, name, gate, definition_errors, budget_left):
    """(record, output) of one gate for `quality run`. The log goes to run/quality-manual/. Protected files and
    forbidden lines are not checked, and nothing is read from or written to the workflow except baseRef,
    preexistingUntracked and the ratchet baseline, which {changed_files} and a ratchet gate need."""
    if definition_errors:
        reason = "invalid definition: %s" % "; ".join(definition_errors)
        record, output = manual_gate_record(name, "broken", reason, "the gate did not run: %s" % reason)
    else:
        command = gate["command"]
        if ("{changed_files}" in command or "{changed_files_file}" in command) and not state.get("baseRef"):
            reason = "no baseRef: the workflow has not started a run in this repository, so there is no comparison point"
            record, output = manual_gate_record(name, "skipped", reason, "skipped: %s; the command did not run" % reason)
        else:
            stand_in = {"phase": "manual", "baseRef": state.get("baseRef"),
                        "preexistingUntracked": state.get("preexistingUntracked", [])}
            command, record, output = expand_changed_files(root, config, stand_in, name, gate, QUALITY_MANUAL_DIR)
            if not record:
                return run_quality_gate(root, config, stand_in, name, gate, budget_left, command,
                                        _metric_number(baseline_values(state).get(name)), log_dir=QUALITY_MANUAL_DIR)
    write_gate_log(root, name, output.encode("utf-8"), QUALITY_MANUAL_DIR)
    return record, output


def manual_gate_line(record, places=False):
    """One gate of `quality run`. With `places`, the line says where it ran."""
    text = "  %s: %s" % (record["name"], record["result"])
    if record.get("reason"):
        text += " (%s)" % str(record["reason"]).strip().rstrip(".")
    text += ", %ss" % _seconds_text(record.get("durationSec", 0))
    if _metric_number(record.get("metric")) is not None:
        text += ", metric %s" % _number_text(record["metric"])
    if places:
        text += _ran_text(record)
    return text + ", log %s" % _rel("run", QUALITY_MANUAL_DIR, record["name"] + ".log")


def manual_run_text(config, runs):
    """The output of `quality run`: a line per gate, then the end of the output of each gate that did not pass."""
    lines = ["Quality gates run now, outside the workflow (nothing was recorded):"]
    places = has_github_gates(config)
    lines += [manual_gate_line(record, places) for record, _ in runs]
    failing = [(r, o) for r, o in runs if r["result"] in ("fail", "warn", "broken")]
    shares = _shares([len(o.rstrip("\n")) for _, o in failing], config.get("maxOutputChars", 4000))
    for (record, output), share in zip(failing, shares):
        lines += ["", "### %s (%s)" % (record["name"], _gate_exit(record)), clip_output(output, share)]
    return "\n".join(lines)


def announce_push(target):
    print("[specloop] Pushing a snapshot to the branch %s on the remote %s." % (
        target.ref[len("refs/heads/"):], target.remote), flush=True)


def _manual_gate_runs(root, config, state, selected, remote, invalid, budget):
    """The (record, output) pairs of `quality run`, in declared order. The gates named in `remote` run on GitHub
    while the others run here. No pass is reused, no gate ends the run of the others and nothing is stored."""
    results: Any = {}
    answered: Any = {}  # what GitHub said; a log waits for the notes of close()
    needed = [(name, gate) for name, gate in selected if name in remote and name not in invalid]
    stand_in = {"phase": "manual"}
    session = GithubSession(root, config, state, announce_push) if needed else None
    notes, refused = "", False
    started = _clock()

    def report(name, decision, url):
        answered[name] = _github_gate_run(root, config, stand_in, session, name, dict(needed)[name], decision, url,
                                          _clock() - started)

    def budget_left():
        return budget - (_clock() - started) - (session.reserve if session else 0)

    try:
        if session:
            try:
                session.start(needed, started + budget)
            except RefusedPrefix as e:
                refused = True
                for name, _ in needed:
                    answered[name] = (gate_record(stand_in, name, "broken", None, 0, reason=e.reason),
                                      "[specloop] %s\n" % e.reason)
        for name, gate in selected:
            if name not in remote or name in invalid:
                results[name] = manual_gate_run(root, config, state, name, gate, invalid.get(name), budget_left())
        if session and not refused:
            session.wait(report)
    finally:
        if session:
            notes = "".join("[specloop] %s\n" % note for note in session.close())
    for name, gate in needed:
        record, output = answered[name]
        if record["result"] == "broken" and session and session.settings["onUnavailable"] == "local" and not refused:
            run = manual_gate_run(root, config, state, name, gate, None, budget - (_clock() - started))
            results[name] = _fallback_gate_run(root, name, run, answered[name], notes, QUALITY_MANUAL_DIR)
        else:
            log = output + "\n" + notes if notes else output
            write_gate_log(root, name, log.encode("utf-8", "replace"), QUALITY_MANUAL_DIR)
            results[name] = answered[name]
    return [results[name] for name, _ in selected]


def quality_run(root, config, args):
    """/sl-quality run [--local|--github] [gate...]: run the named gates, or all, now and in declared order, each
    where the effective mode or the flag sends it, with the runner, the exit-code and metric rules and the time
    budget of a run, but with no change to the workflow: no state write, no iteration, no pause. Logs go to
    run/quality-manual/, never to run/quality/. `steps` and the phase are not honoured. Takes no lock."""
    flags = {a for a in args if a.startswith("-")}  # no gate name starts with "-"
    if flags - {"--local", "--github"} or len(flags) > 1:
        return quality_usage(config)
    args = [a for a in args if a not in flags]
    reason = unreadable_quality(config)
    if reason:
        return "Nothing ran: %s." % reason
    gates = quality_gates(config)
    if not gates:
        return "No quality gates are configured (see docs/quality-gates.md)."
    unknown = [a for a in args if a not in gates]
    if unknown:
        return "Unknown gate%s: %s.\nThe gates are: %s." % ("s" if len(unknown) > 1 else "", ", ".join(unknown),
                                                          ", ".join(gates))
    try:
        state = load_state(root) or {}
    except Exception:  # an unreadable state must not stop a gate from being tried
        state = {}
    selected = [(name, gate) for name, gate in gates.items() if not args or name in args]
    mode, source = effective_mode(root, config, state)
    if flags:
        source = flags.pop()
        mode = source[2:]
    if source == "--github":
        blockless = [name for name, gate in selected
                     if name in args and not (isinstance(gate, dict) and isinstance(gate.get("github"), dict))]
        if blockless:
            return "Nothing ran: %s no github block, so %s cannot run on GitHub." % (
                "gate %s has" % blockless[0] if len(blockless) == 1 else "gates %s have" % ", ".join(blockless),
                "it" if len(blockless) == 1 else "they")
    remote = [name for name, gate in selected if gate_place(gate, mode) == "github"]
    if remote:
        errors = _push_errors(root, config, remote, mode, source)
        if errors:
            return "\n".join(["Nothing ran:"] + ["- " + e for e in errors])
    # "local" leaves out the consent and work tree errors, which _push_errors has reported
    invalid = gate_definition_errors(root, config, selected, state, mode="local")
    return manual_run_text(config, _manual_gate_runs(root, config, state, selected, remote, invalid,
                                                     quality_budget(root, config)))


PRESETS_DIR = "presets"


def load_presets(root):
    """The shipped presets as an ordered {name: {"detect": [...], "quality": {...}}}, from presets/*.json. A file
    that cannot be read or is not an object with a `quality` object is left out. Never raises."""
    presets: collections.OrderedDict = collections.OrderedDict()
    try:
        names = sorted(n for n in os.listdir(_path(root, PRESETS_DIR)) if n.endswith(".json"))
    except OSError:
        return presets
    for file_name in names:
        try:
            with open(_path(root, PRESETS_DIR, file_name), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("quality"), dict):
            detect = data.get("detect")
            presets[file_name[:-len(".json")]] = {
                "detect": [d for d in detect if isinstance(d, str)] if isinstance(detect, list) else [],
                "quality": data["quality"]}
    return presets


def preset_detected(root, preset):
    """The `detect` entries of the preset that match a file or directory of the project (globs allowed)."""
    found = []
    for pattern in preset["detect"]:
        try:
            if glob.glob(os.path.join(glob.escape(root), *pattern.split("/")), recursive=True):
                found.append(pattern)
        except Exception:  # an odd pattern must not break the listing
            continue
    return found


def preset_lines(name, preset, detected=None):
    head = "Preset %s" % name
    if detected:
        head += " (detected: %s)" % ", ".join(detected)
    return [head + ":", json.dumps({"quality": preset["quality"]}, indent=2)]


def workflow_file_lines(root, config):
    """The workflow files of the project, for the guided setup of GitHub gates. Makes no network call."""
    directory = _workflows_dir(root, config)
    try:
        names = sorted(n for n in os.listdir(directory)
                       if n.endswith((".yml", ".yaml")) and os.path.isfile(os.path.join(directory, n)))
    except OSError:
        return []
    return ["Workflow files in .github/workflows/: %s" % ", ".join(names)] if names else []


def quality_init(root, config, args):
    """/sl-quality init [preset]: print the presets whose detect files exist, or the named one, for Claude to adapt
    (see the command template), then the workflow files. Refuses during a run. Changes nothing."""
    quality = cmd_name(config, "quality")
    if len(args) > 1:
        return quality_usage(config)
    try:
        state = load_state(root)
    except Exception:  # an unreadable state does not mean a run is going
        state = None
    if state and state.get("status") in ACCEPT_STATUSES:
        return ("Nothing was set up: the workflow is %s, and %s init sets up gates between runs. Finish the run "
                "or reset it with %s, then try again." % (state["status"], quality, cmd_name(config, "reset")))
    presets = load_presets(root)
    if not presets:
        return "No presets are installed (expected %s/*.json); install specloop again." % _rel(PRESETS_DIR)
    names = ", ".join(presets)
    workflows = workflow_file_lines(root, config)
    workflows = [""] + workflows if workflows else []
    if args:
        if args[0] not in presets:
            return "Unknown preset %r. The presets are: %s." % (args[0], names)
        return "\n".join(preset_lines(args[0], presets[args[0]]) + workflows)
    lines = []
    for name, preset in presets.items():
        detected = preset_detected(root, preset)
        if detected:
            lines += preset_lines(name, preset, detected) + [""]
    if not lines:
        lines = ["No preset matches this project. The presets are: %s." % names,
                 "Name one to print it: %s init <preset>." % quality]
    if lines[-1] == "":
        lines.pop()
    return "\n".join(lines + workflows)


def mode_overview(root, config):
    try:
        state = load_state(root) or {}
    except Exception:  # an unreadable state must not hide the setup
        state = {}
    mode, source = effective_mode(root, config, state)
    lines = ["Quality mode: %s (from %s)." % (mode, source)]
    reason = unreadable_quality(config)
    if reason:
        return "\n".join(lines + ["The gates cannot be listed: %s." % reason])
    gates = quality_gates(config)
    if not gates:
        return "\n".join(lines + ["No quality gates are configured (see docs/quality-gates.md)."])
    lines.append("Where each gate runs:")
    lines += ["  %s: %s" % (name, "GitHub" if gate_place(gate, mode) == "github" else "local")
              for name, gate in gates.items()]
    return "\n".join(lines)


def quality_mode(root, config, args):
    """/sl-quality mode [local|github|mixed [--save]]: show or change where the gates run. During a run the choice
    goes to state.qualityMode, and with --save to config.local.json too; without a run it goes to that file."""
    words = [a for a in args if a != "--save"]
    save = len(words) != len(args)
    if not args:
        return mode_overview(root, config)
    if len(words) != 1 or words[0] not in QUALITY_MODES:
        return quality_usage(config)
    mode = words[0]
    state = load_state(root) or {}
    running = state.get("status") in RUNNING_STATUSES
    save = save or not running
    if save:  # before the environment checks, which treat an unusable file as empty
        error = set_local_value(root, ("quality", "mode"), mode, write=False)
        if error:
            return error
    pushed = [name for name, gate in quality_gates(config).items() if gate_place(gate, mode) == "github"]
    errors = _push_errors(root, config, pushed, mode, cmd_name(config, "quality mode")) if pushed else []
    if errors:
        return "\n".join(["Nothing was changed:"] + ["- " + e for e in errors])
    lines = []
    if save:
        error = set_local_value(root, ("quality", "mode"), mode)
        if error:
            return error
        lines.append("Quality mode %s saved in %s." % (mode, _rel("config.local.json")))
    if not running:
        return "\n".join(lines)

    def apply(current):
        if current.get("status") not in RUNNING_STATUSES:
            raise Unchanged(["The run ended while the command ran, so its mode was not set."])
        current["qualityMode"] = mode
        add_history(current, None, phase=current.get("phase"), result="quality mode %s" % mode)
        text = ["Quality mode %s for this run. It applies from the next Stop." % mode]
        if seconds_since((current.get("gate") or {}).get("at")) < stop_limit(config):
            text.append("The check that is running now is not interrupted.")
        return text

    return "\n".join(lines + update_state(root, apply))


QUALITY_FORMS = {"accept": quality_accept, "init": quality_init, "mode": quality_mode,
                 "run": quality_run}  # form -> handler


def cmd_quality(root, args):
    """/sl-quality: `args` is the argument string. Never raises. A leading `--typed` marks the `!` line of the
    slash command, which runs no gate: a push there could be killed, and Claude runs the gates again."""
    config = {}
    try:
        config = load_config(root)
        try:
            words = shlex.split(args or "")
        except ValueError as e:
            return "Cannot read the arguments (%s).\n%s" % (e, quality_usage(config))
        typed = words[:1] == ["--typed"]
        words = words[1:] if typed else words
        if not words:
            return quality_overview(root, config)
        if typed and words[0] == "run":
            return "[specloop] %s: the gates run through the Bash tool, not in this line." % cmd_name(
                config, "quality run")
        handler = QUALITY_FORMS.get(words[0])
        return handler(root, config, words[1:]) if handler else quality_usage(config)
    except Exception as e:
        return "[specloop] %s failed: %s" % (cmd_name(config, "quality"), str(e) or e.__class__.__name__)


def cmd_reset(root):
    # state.json is deleted unread, so that reset also clears a file nothing can parse.
    with FileLock(_path(root, STATE_LOCK), STATE_LOCK_STALE_SEC):
        for target in (_path(root, "state.json"), run_dir(root)):
            if os.path.isdir(target):
                shutil.rmtree(target)
            elif os.path.exists(target):
                _retry_locked(os.remove, target)
    return "Workflow state reset."


def update_usage(config):
    update = cmd_name(config, "update")
    return "\n".join([
        "Usage: %s [check|skip|never]" % update,
        "  %s         check now, then update when a newer version is available" % update,
        "  %s check   check now and report; changes nothing" % update,
        "  %s skip    do not announce the newest available version again" % update,
        "  %s never   skip it and turn update checks off (update.mode in config.local.json)" % update,
    ])


def update_unavailable(source):
    """Why update checks cannot work for this install, or None when they can."""
    if source is None:
        return ("this install does not record where it came from; reinstall once with install.py <project> "
                "from your specloop clone to enable update checks")
    if source.get("checkable") is False:
        return source.get("reason") or "the install source is not checkable"
    if not all(isinstance(source.get(key), str) and source.get(key) for key in ("path", "remote", "branch")):
        return "the recorded source has no path, remote or branch; reinstall with install.py"
    return None


def update_report(root, source, data, version):
    """Lines that describe the versions of the last check."""
    lines = ["installed: %s" % (data.get("installed") or _read_version_file(_path(root, "VERSION")) or "unknown"),
             "clone: %s (%s)" % (_read_version_file(os.path.join(source["path"], "VERSION")) or "unknown",
                                 source["path"])]
    if data.get("error"):
        lines.append("remote: check failed (%s)" % data["error"])
    else:
        origin = "%s/%s" % (source["remote"], source["branch"])
        url = display_url(source.get("url"))
        lines.append("remote: %s (%s%s)" % (data.get("remote") or "unknown", origin, ", " + url if url else ""))
    if version:
        lines.append("available: %s" % version)
    elif data.get("skipped"):
        lines.append("available: nothing newer than the installed version (%s skipped)" % data["skipped"])
    else:
        lines.append("available: nothing newer than the installed version")
    return lines


def check_now(root, config, source):
    """Run the network check synchronously, ignoring intervalHours. Return (lines, version, checked):
    the report, the available version and whether the check ran (False with a busy lock; lines say so)."""
    if not run_update_check_locked(root, config):
        return ["A background update check is running. Try again in a moment; nothing was changed."], None, False
    data = load_update_state(root)
    version = available_version(root, source, data)
    return update_report(root, source, data, version), version, True


INSTALL_TIMEOUT_SEC = 180  # Upper limit for the clone's install.py run.
UPDATE_LOG_LINES = 20  # Most git log lines printed after an update.


def installer_args(source):
    """Command line options that repeat the recorded install (manifest source.installArgs)."""
    recorded = source.get("installArgs")
    recorded = recorded if isinstance(recorded, dict) else {}
    args = []
    if recorded.get("scope") in ("project", "local"):
        args += ["--scope", recorded["scope"]]
    if recorded.get("gitignore") is False:
        args.append("--no-gitignore")
    return args


def fast_forward_clone(config, source):
    """Fast-forward the clone to its recorded upstream. Return None on success, else the reason it
    was refused. Nothing is changed unless the result is None. Never stashes, switches branches,
    merges or rebases."""
    path, timeout = source["path"], update_timeout(config)
    ref = "%s/%s" % (source["remote"], source["branch"])
    ok, output, error = update_git(path, timeout, "status", "--porcelain")
    if not ok:
        return "cannot read the state of %s (%s). Nothing was changed." % (path, error)
    if output:
        return ("%s has uncommitted changes, so it was not updated. Commit, stash or discard them there, "
                "then run %s again." % (path, cmd_name(config, "update")))
    ok, output, error = update_git(path, timeout, "rev-parse", "--abbrev-ref", "HEAD")
    if not ok:
        return "cannot read the current branch of %s (%s). Nothing was changed." % (path, error)
    if output != source["branch"]:
        return ("%s is on branch %s, not %s, so it was not updated. Check out %s there, then run %s again." % (
            path, output, source["branch"], source["branch"], cmd_name(config, "update")))
    ok, _, error = update_git(path, timeout, "merge", "--ff-only", ref)
    if not ok:
        return ("%s cannot be fast-forwarded to %s (%s). It probably has commits that are not on the remote. "
                "Nothing was changed; bring it up to date yourself, then run %s again." % (
                    path, ref, error, cmd_name(config, "update")))
    return None


def update_changes(config, source, old_commit):
    """Lines of `git log --oneline <old commit>..HEAD` of the clone, at most UPDATE_LOG_LINES; [] when unknown."""
    timeout = update_timeout(config)
    ok, new_commit, _ = update_git(source["path"], timeout, "rev-parse", "HEAD")
    if not ok or not old_commit or old_commit == new_commit:
        return []
    ok, output, _ = update_git(source["path"], timeout, "log", "--oneline", "%s..%s" % (old_commit, new_commit))
    lines = output.splitlines() if ok else []
    if len(lines) > UPDATE_LOG_LINES:
        lines = lines[:UPDATE_LOG_LINES] + ["... and %d more" % (len(lines) - UPDATE_LOG_LINES)]
    return lines


def apply_update(root, config):
    """Update the kit from the recorded clone. Return (ok, message).

    Refuses while a workflow is busy. When the last recorded remote version is ahead of the clone,
    the clone is fast-forwarded first (see fast_forward_clone); then the clone's install.py is run
    for this project with the recorded options."""
    state = load_state(root)
    if is_busy(state):
        return False, ("[specloop] A workflow is busy (status %s), so the kit is not updated now. Let it finish, "
                       "or run %s to end it, then run %s again." % (
                           state.get("status"), cmd_name(config, "reset"), cmd_name(config, "update")))
    source = read_manifest_source(root)
    reason = update_unavailable(source)
    if reason:
        return False, "[specloop] Update checks are unavailable: %s." % reason.rstrip(".")
    data = load_update_state(root)
    installed = _read_version_file(_path(root, "VERSION"))
    if available_version(root, source, data) is None:
        return True, "[specloop] Already up to date (installed %s)." % (installed or "unknown")
    clone_version = _read_version_file(os.path.join(source["path"], "VERSION"))
    remote_version = parse_version(data.get("remote"))
    if not os.path.isdir(source["path"]):
        return False, "[specloop] Not updated: clone not found: %s" % source["path"]
    if remote_version is not None and remote_version > (parse_version(clone_version) or (0, 0, 0)):
        if data.get("error"):
            return False, ("[specloop] Not updated: the last check of the remote failed (%s), so %s was not "
                           "fast-forwarded. Nothing was changed." % (data["error"], source["path"]))
        refusal = fast_forward_clone(config, source)
        if refusal:
            return False, "[specloop] Not updated: " + refusal
    command = [sys.executable, os.path.join(source["path"], "install.py"), root] + installer_args(source)
    try:
        proc = run_limited(command, INSTALL_TIMEOUT_SEC, cwd=source["path"], merge_stderr=True)
    except OSError as e:
        return False, "[specloop] Not updated: the installer could not be started: %s" % e
    output = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.timed_out or proc.returncode != 0:
        return False, ("[specloop] The installer %s in %s; the kit may be partly updated. Run it again by hand: "
                       "%s\n%s" % ("timed out" if proc.timed_out else "failed (exit %s)" % proc.returncode,
                                   source["path"] + leftovers_note(proc), " ".join(command), tail(output, 800)))
    new_version = _read_version_file(_path(root, "VERSION")) or "unknown"
    merge_update_state(root, installed=new_version, clone=new_version)
    lines = ["[specloop] Updated %s -> %s (from %s)." % (installed or "unknown", new_version, source["path"])]
    changes = update_changes(config, source, source.get("commit"))
    if changes:
        lines += ["Changes:"] + ["  " + line for line in changes]
    lines.append("Start a new Claude Code session so that changed commands and hooks are loaded.")
    return True, "\n".join(lines)


def set_local_value(root, keys, value, write=True):
    """Set one nested key of config.local.json, keeping the others. Return an error text (and write nothing) when
    the file exists but cannot be used as it is. With write=False, only check that."""
    path = _path(root, "config.local.json")
    try:
        with open(path, encoding="utf-8") as f:
            local = json.load(f)
    except FileNotFoundError:
        local = {}
    except (OSError, ValueError) as e:
        return "%s is not valid JSON (%s). Fix it first; nothing was changed." % (_rel("config.local.json"), e)
    if not isinstance(local, dict):
        return "%s is not a JSON object. Fix it first; nothing was changed." % _rel("config.local.json")
    node = local
    for depth, key in enumerate(keys[:-1], 1):
        if node.get(key) is None:
            node[key] = {}
        node = node[key]
        if not isinstance(node, dict):
            return "\"%s\" in %s is not a JSON object. Fix it first; nothing was changed." % (
                ".".join(keys[:depth]), _rel("config.local.json"))
    node[keys[-1]] = value
    if write:
        os.makedirs(_path(root), exist_ok=True)
        atomic_write(path, json.dumps(local, indent=2, ensure_ascii=False) + "\n")
    return None


def cmd_update(root, args):
    """engine.py update [check|skip|never]: manual update commands."""
    config = load_config(root)
    if len(args) > 1 or (args and args[0] not in ("check", "skip", "never")):
        return update_usage(config)
    action = args[0] if args else "apply"
    state = load_state(root)
    if action == "apply" and is_busy(state):
        return ("[specloop] A workflow is busy (status %s), so the kit is not updated now. Let it finish, or run "
                "%s to end it, then run %s again." % (state.get("status"), cmd_name(config, "reset"),
                                                      cmd_name(config, "update")))
    source = read_manifest_source(root)
    reason = update_unavailable(source)
    if reason:
        return "[specloop] Update checks are unavailable: %s." % reason.rstrip(".")
    if action == "check":
        lines = check_now(root, config, source)[0]
        return "\n".join(["[specloop] Update check:"] + lines)
    if action in ("skip", "never"):
        if action == "never":
            error = set_local_value(root, ("update", "mode"), "off")
            if error:
                return "[specloop] " + error
        version = available_version(root, source, load_update_state(root))
        lines = []
        if version:
            merge_update_state(root, skipped=version)
            lines.append("[specloop] %s will not be announced or applied again; a later version is announced "
                         "as usual." % version)
        else:
            lines.append("[specloop] No newer version is available, so nothing was skipped.")
        if action == "never":
            lines.append("Update checks are off: update.mode is \"off\" in %s. To turn them back on, set "
                         "update.mode to \"notify\" or \"auto\" there, or remove the key." % _rel("config.local.json"))
        return "\n".join(lines)
    lines, _, checked = check_now(root, config, source)
    if checked:
        lines.append(apply_update(root, config)[1])
    return "\n".join(["[specloop] Update:"] + lines)


def corrupt_message(root):
    return ("[specloop] state.json is unreadable, so specloop is not enforcing anything. Run %s to clear it." %
            cmd_name(load_config(root), "reset"))


def read_hook_input():
    raw = sys.stdin.read()
    return json.loads(raw) if raw.strip() else {}


def run_hook(command, args):
    if os.environ.get("SPECLOOP_DISABLED") == "1":
        return None
    hook_input = read_hook_input()
    root = project_dir(hook_input)
    if not os.path.exists(_path(root, "defaults.json")):
        return None
    try:
        if command == "stop":
            return handle_stop(root, hook_input)
        if command == "pretool":
            return handle_pretool(root, hook_input)
        return handle_context(root, args[0] if args else "UserPromptSubmit", hook_input)
    except LockBusy as e:
        print("[specloop] state is locked, nothing written: %s" % e, file=sys.stderr)
        if command == "stop":
            return {"systemMessage": "[specloop] specloop was busy, so the result of this stop was not recorded. "
                                     "Run %s to continue." % cmd_name(load_config(root), "go")}
        return None
    except StateCorrupt:
        if command == "pretool":
            print(corrupt_message(root), file=sys.stderr)
            return None
        return {"systemMessage": corrupt_message(root)}


def main(argv):
    if not argv:
        print(__doc__)
        return 1
    command, args = argv[0], argv[1:]
    if command in ("stop", "pretool", "context"):
        try:
            out = run_hook(command, args)
        except Exception as e:  # A broken hook must never break the user's session.
            print("[specloop] hook error: %s" % e, file=sys.stderr)
            return 0
        if out:
            print(json.dumps(out))
        return 0
    # Gate output can hold characters that the console encoding lacks; print "?" rather than lose the result.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure:
        reconfigure(errors="replace")
    root = project_dir()
    if command == "update-check":
        cmd_update_check(root)
        return 0
    handlers = {
        "init": lambda: cmd_init(root, " ".join(args).strip().strip('"')),
        "init-feature": lambda: cmd_init(root, " ".join(args).strip().strip('"'), mode="feature"),
        "go": lambda: cmd_go(root),
        "pause": lambda: cmd_pause(root),
        "advance": lambda: cmd_advance(root),
        "status": lambda: status_output(root),
        "reset": lambda: cmd_reset(root),
        "update": lambda: cmd_update(root, args),
        "quality": lambda: cmd_quality(root, " ".join(args)),
    }
    if command not in handlers:
        print("Unknown command: " + command)
        return 1
    try:
        print(handlers[command]())
    except LockBusy:
        print("[specloop] specloop is busy and nothing was changed. Try again.")
    except StateCorrupt:
        print(corrupt_message(root))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
