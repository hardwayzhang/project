#!/usr/bin/env python3
"""Continuous Linux perf uprobe watchdog for pthread_create call stacks.

Monitors multiple matching processes concurrently (daemon_multi mode), records
frame-pointer call graphs whenever pthread_create is invoked, and automatically
runs `perf report --stdio` when each monitored process exits or on shutdown.
"""

import argparse
from datetime import datetime
import logging
import os
from pathlib import Path
import platform
import re
import signal
import subprocess
import sys
import tempfile
import threading
from typing import Dict, IO, Iterable, List, Optional, Sequence, Set, Tuple

LOG = logging.getLogger("watchdog_pthread_create")

DEFAULT_MATCH = "DIYRoom"
DEFAULT_INTERVAL = 0.5
DEFAULT_OUTPUT_DIR = "./perf_watchdog_output"
DEFAULT_PROBE_GROUP = "probe_watchdog"
DEFAULT_PROBE_NAME = "pthread_create"
DEFAULT_PERF_BIN = "perf"

NATURAL_EXIT_TIMEOUT_SEC = 2.0
SIGINT_TIMEOUT_SEC = 5.0
SIGTERM_TIMEOUT_SEC = 3.0
SIGKILL_TIMEOUT_SEC = 2.0

_SUDO_VALUE_FLAGS = {"-C", "-D", "-R", "-T", "-U", "-g", "-h", "-p", "-r", "-t", "-u"}

_LIB_NAME_RE = re.compile(r"^(?:libc\.so\.6|libc-[0-9.]+\.so|libpthread\.so\.0|libpthread-[0-9.]+\.so)$")
_NM_DEFINED_RE = re.compile(r"^\s*[0-9a-fA-F]+\s+[TWtwi]\s+(?P<sym>[^\s]+)\s*$")
_LDCONFIG_LINE_RE = re.compile(r"^\s*(?P<name>[^\s]+)\s+\((?P<flags>[^)]*)\)\s+=>\s+(?P<path>.+?)\s*$")


class ProcessInfo:
    __slots__ = ("pid", "cmdline", "comm", "start_time")

    def __init__(
        self,
        pid: int,
        cmdline: str,
        comm: str,
        start_time: Optional[int],
    ) -> None:
        self.pid = pid
        self.cmdline = cmdline
        self.comm = comm
        self.start_time = start_time

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ProcessInfo):
            return NotImplemented
        return (
            self.pid == other.pid
            and self.cmdline == other.cmdline
            and self.comm == other.comm
            and self.start_time == other.start_time
        )

    def __repr__(self) -> str:
        return (
            f"ProcessInfo(pid={self.pid!r}, cmdline={self.cmdline!r}, "
            f"comm={self.comm!r}, start_time={self.start_time!r})"
        )


class RecordingSession:
    __slots__ = (
        "pid",
        "cmdline",
        "start_time",
        "probe_event",
        "timestamp",
        "data_path",
        "report_path",
        "proc",
        "output_file",
        "started_at",
    )

    def __init__(
        self,
        pid: int,
        cmdline: str,
        start_time: Optional[int],
        probe_event: str,
        timestamp: str,
        data_path: Path,
        report_path: Path,
        proc: subprocess.Popen,
        output_file: IO[bytes],
        started_at: datetime,
    ) -> None:
        self.pid = pid
        self.cmdline = cmdline
        self.start_time = start_time
        self.probe_event = probe_event
        self.timestamp = timestamp
        self.data_path = data_path
        self.report_path = report_path
        self.proc = proc
        self.output_file = output_file
        self.started_at = started_at


def _arch_ldconfig_hints() -> Tuple[str, ...]:
    machine = platform.machine().lower()
    mapping = {
        "x86_64": ("x86-64",),
        "amd64": ("x86-64",),
        "aarch64": ("aarch64",),
        "arm64": ("aarch64",),
        "i386": ("libc6",),
        "i686": ("libc6",),
    }
    return mapping.get(machine, ())


def _candidate_libraries_from_maps(maps_path: str = "/proc/self/maps") -> List[str]:
    candidates: List[str] = []
    try:
        with open(maps_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.strip().split(None, 5)
                if len(parts) < 6:
                    continue
                path = parts[5].strip()
                if not path.startswith("/"):
                    continue
                if path.endswith(" (deleted)"):
                    continue
                if _LIB_NAME_RE.match(os.path.basename(path)):
                    candidates.append(path)
    except OSError:
        return []
    return candidates


def _candidate_libraries_from_ldconfig() -> List[str]:
    try:
        res = subprocess.run(
            ["ldconfig", "-p"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
    except FileNotFoundError:
        return []
    if res.returncode != 0:
        return []

    arch_hints = _arch_ldconfig_hints()
    preferred: List[str] = []
    fallback: List[str] = []

    for line in res.stdout.splitlines():
        m = _LDCONFIG_LINE_RE.match(line)
        if not m:
            continue
        name = m.group("name")
        if name not in ("libc.so.6", "libpthread.so.0"):
            continue
        flags = m.group("flags").lower()
        path = m.group("path")
        if arch_hints and any(h in flags for h in arch_hints):
            preferred.append(path)
        else:
            fallback.append(path)

    return preferred + fallback


def _candidate_libraries_from_standard_dirs() -> List[str]:
    search_dirs = [
        "/lib/x86_64-linux-gnu",
        "/usr/lib/x86_64-linux-gnu",
        "/lib64",
        "/usr/lib64",
        "/lib/aarch64-linux-gnu",
        "/usr/lib/aarch64-linux-gnu",
        "/lib",
        "/usr/lib",
    ]
    candidates: List[str] = []
    for directory in search_dirs:
        for lib_name in ("libc.so.6", "libpthread.so.0"):
            candidates.append(os.path.join(directory, lib_name))
    return candidates


def collect_candidate_libraries() -> List[str]:
    """Collect deduplicated candidate libc / libpthread paths on the system."""
    raw: List[str] = []
    raw.extend(_candidate_libraries_from_maps())
    raw.extend(_candidate_libraries_from_ldconfig())
    raw.extend(_candidate_libraries_from_standard_dirs())

    seen: Set[str] = set()
    resolved_list: List[str] = []
    for path in raw:
        if not os.path.isfile(path):
            continue
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            resolved_list.append(real)
    return resolved_list


def _symbol_matches(sym: str, target: str) -> bool:
    return sym == target or sym.startswith(f"{target}@")


def library_defines_symbol(lib_path: str, symbol: str = "pthread_create") -> Optional[bool]:
    """Check whether `lib_path` defines `symbol` in its dynamic symbol table.

    Returns True if defined, False if inspected and not defined, or None if no
    ELF inspection tool is available.
    """
    # 1. nm -D --defined-only
    try:
        res = subprocess.run(
            ["nm", "-D", "--defined-only", lib_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                m = _NM_DEFINED_RE.match(line)
                if m and _symbol_matches(m.group("sym"), symbol):
                    return True
            return False
    except FileNotFoundError:
        pass

    # 2. readelf -Ws --dyn-syms
    try:
        res = subprocess.run(
            ["readelf", "-Ws", "--dyn-syms", lib_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                # Format: Num: Value Size Type Bind Vis Ndx Name
                if len(parts) < 8:
                    continue
                sym_type = parts[3]
                ndx = parts[6]
                name = parts[7]
                if sym_type == "FUNC" and ndx != "UND" and _symbol_matches(name, symbol):
                    return True
            return False
    except FileNotFoundError:
        pass

    # 3. objdump -T
    try:
        res = subprocess.run(
            ["objdump", "-T", lib_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if "*UND*" in line:
                    continue
                parts = line.split()
                if parts and _symbol_matches(parts[-1], symbol):
                    return True
            return False
    except FileNotFoundError:
        pass

    return None


def build_perf_cmd(perf_bin: str, args: Sequence[str], use_sudo: bool = False) -> List[str]:
    """Build a perf command list, optionally prefixed with `sudo`."""
    prefix = ["sudo", perf_bin] if use_sudo else [perf_bin]
    return prefix + list(args)


def _perf_probe_finds_symbol(
    perf_bin: str,
    lib_path: str,
    symbol: str = "pthread_create",
    use_sudo: bool = False,
) -> bool:
    try:
        res = subprocess.run(
            build_perf_cmd(perf_bin, ["probe", "-x", lib_path, "-F", f"{symbol}*"], use_sudo=use_sudo),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    if res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        token = line.strip()
        if _symbol_matches(token, symbol):
            return True
    return False


def detect_pthread_library(
    lib_path: Optional[str] = None,
    perf_bin: str = DEFAULT_PERF_BIN,
    use_sudo: bool = False,
) -> str:
    """Resolve the shared library defining `pthread_create`.

    Handles glibc >= 2.34 (merged into libc.so.6 while libpthread.so.0 is a stub)
    and older glibc (defined in libpthread.so.0), plus explicit --lib-path override.
    """
    if lib_path:
        resolved = os.path.realpath(lib_path)
        if not os.path.isfile(resolved):
            raise RuntimeError(f"Specified --lib-path does not exist: {lib_path}")
        return resolved

    candidates = collect_candidate_libraries()
    if not candidates:
        raise RuntimeError(
            "Could not find libc.so.6 or libpthread.so.0; pass --lib-path explicitly."
        )

    unresolved_tools = False
    for candidate in candidates:
        defined = library_defines_symbol(candidate, "pthread_create")
        if defined is True:
            return candidate
        if defined is None:
            unresolved_tools = True

    if unresolved_tools:
        for candidate in candidates:
            if _perf_probe_finds_symbol(perf_bin, candidate, "pthread_create", use_sudo=use_sudo):
                return candidate
        LOG.warning(
            "Could not inspect ELF symbols (nm/readelf/objdump unavailable); falling back to %s",
            candidates[0],
        )
        return candidates[0]

    raise RuntimeError(
        "None of the candidate libraries define pthread_create: "
        + ", ".join(candidates)
        + ". Pass --lib-path explicitly."
    )


def parse_perf_probe_list(output: str) -> List[Tuple[str, str]]:
    """Parse `perf probe -l` stdout into (event_name, full_line) tuples."""
    entries: List[Tuple[str, str]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        event = line.split()[0]
        if ":" in event:
            entries.append((event, line))
    return entries


def _format_permission_hint(stderr: str) -> str:
    lower = stderr.lower()
    if any(
        token in lower
        for token in (
            "permission denied",
            "operation not permitted",
            "uprobe_events",
            "perf_event_paranoid",
            "cap_perfmon",
            "cap_sys_admin",
            "debugfs",
            "tracefs",
        )
    ):
        return (
            " (Hint: perf uprobe requires root or CAP_PERFMON/CAP_SYS_ADMIN, "
            "write access to tracefs uprobe_events, and a permissive "
            "/proc/sys/kernel/perf_event_paranoid; or pass --sudo if `sudo perf` is allowed.)"
        )
    return ""


def _find_matching_probe(
    probes: Sequence[Tuple[str, str]],
    probe_group: str,
    probe_name: str,
    lib_path: str,
) -> Optional[str]:
    if probe_group:
        expected = f"{probe_group}:{probe_name}"
        for event, _ in probes:
            if event == expected:
                return event
        return None

    lib_base = os.path.basename(lib_path)
    fallback: Optional[str] = None
    for event, line in probes:
        if event.endswith(f":{probe_name}"):
            if lib_path in line or lib_base in line:
                return event
            if fallback is None:
                fallback = event
    return fallback


def ensure_uprobe(
    perf_bin: str,
    lib_path: str,
    probe_group: str,
    probe_name: str,
    use_sudo: bool = False,
) -> str:
    """Ensure the pthread_create uprobe event exists, reusing it if already registered."""
    list_cmd = build_perf_cmd(perf_bin, ["probe", "-l"], use_sudo=use_sudo)
    try:
        list_res = subprocess.run(
            list_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Command not found: {list_cmd[0]!r} (perf_bin={perf_bin!r}). "
            "Install linux-tools/perf or pass --perf-bin."
        ) from exc

    if list_res.returncode == 0:
        existing = _find_matching_probe(
            parse_perf_probe_list(list_res.stdout),
            probe_group,
            probe_name,
            lib_path,
        )
        if existing:
            LOG.info("Reusing existing perf uprobe event: %s", existing)
            return existing

    probe_target = f"{probe_group}:{probe_name}=pthread_create" if probe_group else f"{probe_name}=pthread_create"
    add_cmd = build_perf_cmd(perf_bin, ["probe", "-x", lib_path, probe_target], use_sudo=use_sudo)
    LOG.info("Creating perf uprobe: %s", " ".join(add_cmd))
    add_res = subprocess.run(
        add_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        check=False,
    )

    if add_res.returncode != 0:
        # Handle concurrent creation race where the probe already exists.
        recheck = subprocess.run(
            list_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )
        if recheck.returncode == 0:
            existing = _find_matching_probe(
                parse_perf_probe_list(recheck.stdout),
                probe_group,
                probe_name,
                lib_path,
            )
            if existing:
                LOG.info("Reusing existing perf uprobe event after race: %s", existing)
                return existing

        err_text = (add_res.stderr or add_res.stdout or "").strip()
        hint = _format_permission_hint(err_text)
        raise RuntimeError(
            f"Failed to register perf uprobe ({' '.join(add_cmd)}), "
            f"exit={add_res.returncode}: {err_text}{hint}"
        )

    if probe_group:
        return f"{probe_group}:{probe_name}"

    recheck = subprocess.run(
        list_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        check=False,
    )
    if recheck.returncode == 0:
        created = _find_matching_probe(
            parse_perf_probe_list(recheck.stdout),
            "",
            probe_name,
            lib_path,
        )
        if created:
            return created
    return probe_name


def parse_proc_stat(stat_content: str) -> Optional[Tuple[str, str, int, Optional[int]]]:
    """Parse /proc/<pid>/stat into (comm, state, ppid, starttime)."""
    lparen = stat_content.find("(")
    rparen = stat_content.rfind(")")
    if lparen == -1 or rparen == -1 or rparen <= lparen:
        return None
    comm = stat_content[lparen + 1 : rparen]
    rest = stat_content[rparen + 1 :].strip().split()
    if len(rest) < 2:
        return None
    state = rest[0]
    try:
        ppid = int(rest[1])
    except ValueError:
        return None
    start_time: Optional[int] = None
    if len(rest) >= 20:
        try:
            start_time = int(rest[19])
        except ValueError:
            start_time = None
    return comm, state, ppid, start_time


def read_proc_stat(pid: int, proc_root: str = "/proc") -> Optional[Tuple[str, str, int, Optional[int]]]:
    try:
        with open(os.path.join(proc_root, str(pid), "stat"), "r", encoding="utf-8", errors="replace") as fh:
            return parse_proc_stat(fh.read())
    except OSError:
        return None


def read_proc_cmdline(pid: int, proc_root: str = "/proc") -> Optional[List[str]]:
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    if not raw:
        return []
    parts = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00")]
    while parts and parts[-1] == "":
        parts.pop()
    return parts


def is_perf_process(argv: Sequence[str], comm: str, perf_bin: str = DEFAULT_PERF_BIN) -> bool:
    """Return True if the process is a `perf` invocation."""
    if not argv:
        return False
    perf_base = os.path.basename(perf_bin)
    perf_comm_prefix = perf_base[:15]
    argv0_base = os.path.basename(argv[0])

    if argv0_base in ("perf", perf_base):
        return True
    if comm in ("perf", perf_comm_prefix):
        return True
    if argv0_base == "sudo":
        skip_next = False
        after_double_dash = False
        for arg in argv[1:]:
            if skip_next:
                skip_next = False
                continue
            if not after_double_dash:
                if arg == "--":
                    after_double_dash = True
                    continue
                if arg in _SUDO_VALUE_FLAGS:
                    skip_next = True
                    continue
                if arg.startswith("-"):
                    continue
            if "=" in arg and not arg.startswith("/"):
                continue
            return os.path.basename(arg) in ("perf", perf_base)
    return False


def _collect_wrapper_ancestors(
    self_pid: int,
    script_name: str,
    proc_root: str = "/proc",
) -> Set[int]:
    """Exclude direct wrapper ancestors (e.g. `sudo python3 watchdog_pthread_create.py ...`)."""
    excluded: Set[int] = set()
    cur_pid = self_pid
    for _ in range(8):
        stat = read_proc_stat(cur_pid, proc_root=proc_root)
        if stat is None:
            break
        _, _, ppid, _ = stat
        if ppid <= 1 or ppid == cur_pid or ppid in excluded:
            break
        argv = read_proc_cmdline(ppid, proc_root=proc_root)
        if argv and any(script_name in arg for arg in argv):
            excluded.add(ppid)
        cur_pid = ppid
    return excluded


def is_pid_alive(pid: int, expected_start_time: Optional[int] = None, proc_root: str = "/proc") -> bool:
    stat = read_proc_stat(pid, proc_root=proc_root)
    if stat is None:
        return False
    _, state, _, start_time = stat
    if state in ("Z", "X", "x"):
        return False
    if expected_start_time is not None and start_time is not None and start_time != expected_start_time:
        return False
    return True


def discover_matching_processes(
    match_keyword: str,
    *,
    self_pid: Optional[int] = None,
    child_pids: Iterable[int] = (),
    perf_bin: str = DEFAULT_PERF_BIN,
    proc_root: str = "/proc",
    script_name: Optional[str] = None,
) -> List[ProcessInfo]:
    """Scan /proc/<pid>/cmdline and return live processes matching `match_keyword`."""
    if self_pid is None:
        self_pid = os.getpid()
    if script_name is None:
        script_name = os.path.basename(__file__)

    child_pid_set = set(child_pids)
    wrapper_ancestors = _collect_wrapper_ancestors(self_pid, script_name, proc_root=proc_root)
    excluded_pids = {self_pid} | child_pid_set | wrapper_ancestors

    matches: List[ProcessInfo] = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return matches

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in excluded_pids:
            continue

        stat = read_proc_stat(pid, proc_root=proc_root)
        if stat is None:
            continue
        comm, state, ppid, start_time = stat
        if state in ("Z", "X", "x"):
            continue
        if ppid == self_pid or ppid in child_pid_set:
            continue

        argv = read_proc_cmdline(pid, proc_root=proc_root)
        if not argv:
            continue
        if is_perf_process(argv, comm, perf_bin=perf_bin):
            continue

        cmdline = " ".join(argv)
        if match_keyword in cmdline:
            matches.append(
                ProcessInfo(
                    pid=pid,
                    cmdline=cmdline,
                    comm=comm,
                    start_time=start_time,
                )
            )

    matches.sort(key=lambda info: info.pid)
    return matches


def summarize_perf_report(report_stdout: str, max_stack_lines: int = 15) -> str:
    """Build a concise log summary from `perf report --stdio` output."""
    header_metrics: List[str] = []
    stack_lines: List[str] = []

    for line in report_stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# Samples:") or stripped.startswith("# Event count"):
            header_metrics.append(stripped.lstrip("# ").strip())
            continue
        if stripped.startswith("#"):
            continue
        if len(stack_lines) < max_stack_lines:
            stack_lines.append(line.rstrip())

    parts: List[str] = []
    if header_metrics:
        parts.append(" | ".join(header_metrics))
    if stack_lines:
        parts.append("Top call-stack lines:\n" + "\n".join(f"  {line}" for line in stack_lines))
    else:
        parts.append("No sampled call stacks in perf report output.")
    return "\n".join(parts)


class WatchdogDaemon:
    """Daemon monitoring multiple matching processes with perf uprobe recording."""

    def __init__(
        self,
        *,
        match: str = DEFAULT_MATCH,
        interval: float = DEFAULT_INTERVAL,
        output_dir: str = DEFAULT_OUTPUT_DIR,
        probe_group: str = DEFAULT_PROBE_GROUP,
        probe_name: str = DEFAULT_PROBE_NAME,
        lib_path: Optional[str] = None,
        keep_data: bool = True,
        perf_bin: str = DEFAULT_PERF_BIN,
        use_sudo: bool = False,
        proc_root: str = "/proc",
        natural_exit_timeout: float = NATURAL_EXIT_TIMEOUT_SEC,
        sigint_timeout: float = SIGINT_TIMEOUT_SEC,
        sigterm_timeout: float = SIGTERM_TIMEOUT_SEC,
    ) -> None:
        self.match = match
        self.interval = interval
        self.output_dir = Path(output_dir)
        self.probe_group = probe_group
        self.probe_name = probe_name
        self.lib_path = lib_path
        self.keep_data = keep_data
        self.perf_bin = perf_bin
        self.use_sudo = use_sudo
        self.proc_root = proc_root
        self.natural_exit_timeout = natural_exit_timeout
        self.sigint_timeout = sigint_timeout
        self.sigterm_timeout = sigterm_timeout

        self.resolved_lib_path: Optional[str] = None
        self.probe_event: Optional[str] = None
        self.sessions: Dict[int, RecordingSession] = {}
        self.shutdown_event = threading.Event()
        self._shutdown_signal: Optional[str] = None

    def setup(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.resolved_lib_path = detect_pthread_library(
            lib_path=self.lib_path,
            perf_bin=self.perf_bin,
            use_sudo=self.use_sudo,
        )
        LOG.info("Using pthread_create library: %s", self.resolved_lib_path)
        self.probe_event = ensure_uprobe(
            perf_bin=self.perf_bin,
            lib_path=self.resolved_lib_path,
            probe_group=self.probe_group,
            probe_name=self.probe_name,
            use_sudo=self.use_sudo,
        )
        LOG.info("Ready with uprobe event: %s", self.probe_event)

    def _allocate_paths(self, pid: int, now: datetime) -> Tuple[str, Path, Path]:
        base_ts = now.strftime("%Y%m%d_%H%M%S")
        ts = base_ts
        counter = 1
        while True:
            data_path = self.output_dir / f"perf_{pid}_{ts}.data"
            report_path = self.output_dir / f"report_{pid}_{ts}.txt"
            if not data_path.exists() and not report_path.exists():
                return ts, data_path, report_path
            ts = f"{base_ts}_{counter}"
            counter += 1

    def start_recording(self, proc_info: ProcessInfo) -> Optional[RecordingSession]:
        if not self.probe_event:
            raise RuntimeError("Watchdog setup() must be called before start_recording().")

        now = datetime.now()
        ts, data_path, report_path = self._allocate_paths(proc_info.pid, now)
        cmd = build_perf_cmd(
            self.perf_bin,
            [
                "record",
                "-e",
                self.probe_event,
                "-c",
                "1",
                "-p",
                str(proc_info.pid),
                "-g",
                "--call-graph",
                "fp",
                "-o",
                str(data_path),
            ],
            use_sudo=self.use_sudo,
        )

        output_file = tempfile.TemporaryFile(mode="w+b")
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=output_file,
                stderr=subprocess.STDOUT,
                # Keep sudo perf in the foreground process group so terminal Ctrl-C
                # delivers SIGINT to sudo perf even when watchdog runs as non-root.
                start_new_session=not self.use_sudo,
            )
        except OSError as exc:
            output_file.close()
            LOG.error("Failed to start perf record for pid=%d: %s", proc_info.pid, exc)
            return None

        session = RecordingSession(
            pid=proc_info.pid,
            cmdline=proc_info.cmdline,
            start_time=proc_info.start_time,
            probe_event=self.probe_event,
            timestamp=ts,
            data_path=data_path,
            report_path=report_path,
            proc=proc,
            output_file=output_file,
            started_at=now,
        )
        self.sessions[proc_info.pid] = session
        LOG.info(
            "Started recording pid=%d (perf_pid=%d) event=%s data=%s cmdline=%r",
            proc_info.pid,
            proc.pid,
            self.probe_event,
            data_path,
            proc_info.cmdline,
        )
        return session

    def stop_perf_record(
        self,
        session: RecordingSession,
        *,
        target_exited: bool = False,
    ) -> Tuple[Optional[int], str]:
        """Cleanly wait for or terminate `perf record` with SIGINT and timeout fallbacks.

        When the target process has already exited (or when `--sudo` is enabled),
        wait briefly for `perf record -p <pid>` to flush and exit on its own before
        sending signals. Any PermissionError from signaling a root-owned `sudo perf`
        process is handled gracefully without crashing.
        """
        proc = session.proc
        if proc.poll() is None and (target_exited or self.use_sudo):
            natural_wait = min(self.natural_exit_timeout, self.sigint_timeout)
            try:
                proc.wait(timeout=natural_wait)
            except subprocess.TimeoutExpired:
                pass

        if proc.poll() is None:
            sigint_eperm = False
            try:
                proc.send_signal(signal.SIGINT)
            except ProcessLookupError:
                pass
            except PermissionError:
                sigint_eperm = True
                LOG.warning(
                    "Cannot signal root-owned perf record (perf_pid=%d, target_pid=%d) as non-root; "
                    "waiting up to %.1fs for it to exit naturally",
                    proc.pid,
                    session.pid,
                    self.sigint_timeout,
                )

            if sigint_eperm:
                try:
                    proc.wait(timeout=self.sigint_timeout)
                except subprocess.TimeoutExpired:
                    LOG.warning(
                        "perf record (perf_pid=%d, target_pid=%d) is still running after %.1fs "
                        "and cannot be signaled without root privileges",
                        proc.pid,
                        session.pid,
                        self.sigint_timeout,
                    )
            else:
                try:
                    proc.wait(timeout=self.sigint_timeout)
                except subprocess.TimeoutExpired:
                    LOG.warning(
                        "perf record (perf_pid=%d, target_pid=%d) did not exit after SIGINT; sending SIGTERM",
                        proc.pid,
                        session.pid,
                    )
                    sigterm_eperm = False
                    try:
                        proc.send_signal(signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        sigterm_eperm = True
                        LOG.warning(
                            "Cannot send SIGTERM to perf record (perf_pid=%d, target_pid=%d) due to permissions; "
                            "waiting up to %.1fs",
                            proc.pid,
                            session.pid,
                            self.sigterm_timeout,
                        )
                    try:
                        proc.wait(timeout=self.sigterm_timeout)
                    except subprocess.TimeoutExpired:
                        if sigterm_eperm:
                            LOG.warning(
                                "perf record (perf_pid=%d, target_pid=%d) is still running after %.1fs",
                                proc.pid,
                                session.pid,
                                self.sigterm_timeout,
                            )
                        else:
                            LOG.warning(
                                "perf record (perf_pid=%d, target_pid=%d) did not exit after SIGTERM; sending SIGKILL",
                                proc.pid,
                                session.pid,
                            )
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                            except PermissionError:
                                LOG.warning(
                                    "Cannot send SIGKILL to perf record (perf_pid=%d, target_pid=%d) due to permissions",
                                    proc.pid,
                                    session.pid,
                                )
                            try:
                                proc.wait(timeout=SIGKILL_TIMEOUT_SEC)
                            except subprocess.TimeoutExpired:
                                pass

        captured = ""
        try:
            session.output_file.flush()
            session.output_file.seek(0)
            raw_output = session.output_file.read()
            if isinstance(raw_output, bytes):
                captured = raw_output.decode("utf-8", errors="replace").strip()
            else:
                captured = str(raw_output).strip()
        except OSError:
            pass
        finally:
            try:
                session.output_file.close()
            except OSError:
                pass

        return proc.returncode, captured

    def analyze_session(
        self,
        session: RecordingSession,
        reason: str,
        *,
        target_exited: bool = False,
    ) -> Optional[Path]:
        """Stop perf record, run `perf report --stdio`, save report, and log summary."""
        record_rc, record_log = self.stop_perf_record(session, target_exited=target_exited)
        ended_at = datetime.now()

        if not session.data_path.exists() or session.data_path.stat().st_size == 0:
            LOG.warning(
                "No perf data collected for pid=%d (%s, perf_rc=%s, file=%s)%s",
                session.pid,
                reason,
                record_rc,
                session.data_path,
                f": {record_log}" if record_log else "",
            )
            if not self.keep_data and session.data_path.exists():
                try:
                    session.data_path.unlink()
                except OSError:
                    pass
            return None

        report_cmd = build_perf_cmd(
            self.perf_bin,
            ["report", "--stdio", "-i", str(session.data_path)],
            use_sudo=self.use_sudo,
        )
        res = subprocess.run(
            report_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=False,
        )

        header = [
            f"# Watchdog perf report ({reason})",
            f"# Target PID: {session.pid}",
            f"# Target Cmdline: {session.cmdline}",
            f"# Probe Event: {session.probe_event}",
            f"# Started: {session.started_at.strftime('%Y-%m-%dT%H:%M:%S')}",
            f"# Ended: {ended_at.strftime('%Y-%m-%dT%H:%M:%S')}",
            f"# Perf Data: {session.data_path}",
            f"# Perf Record Exit Code: {record_rc}",
            f"# Perf Report Exit Code: {res.returncode}",
            "",
        ]
        body = res.stdout or ""
        if res.stderr:
            body = f"{body}\n# perf report stderr:\n{res.stderr}"

        session.report_path.write_text("\n".join(header) + body, encoding="utf-8")

        summary = summarize_perf_report(res.stdout or "")
        LOG.info(
            "Analyzed pid=%d (%s) -> report=%s\n%s",
            session.pid,
            reason,
            session.report_path,
            summary,
        )

        if not self.keep_data:
            try:
                session.data_path.unlink()
                LOG.info("Removed perf data (--no-keep-data): %s", session.data_path)
            except OSError as exc:
                LOG.warning("Failed to remove %s: %s", session.data_path, exc)

        return session.report_path

    def tick(self) -> List[Path]:
        """Run one monitoring cycle: finalize exited targets and attach to new ones."""
        generated_reports: List[Path] = []

        # 1. Check active sessions for exited target PIDs or exited perf record processes.
        finished: List[Tuple[int, str, bool]] = []
        for pid, session in list(self.sessions.items()):
            perf_exited = session.proc.poll() is not None
            target_alive = is_pid_alive(pid, expected_start_time=session.start_time, proc_root=self.proc_root)
            if not target_alive:
                finished.append((pid, "target process exited", True))
            elif perf_exited:
                finished.append((pid, f"perf record exited (rc={session.proc.returncode})", False))

        for pid, reason, target_exited in finished:
            session = self.sessions.pop(pid, None)
            if session is not None:
                report = self.analyze_session(session, reason=reason, target_exited=target_exited)
                if report is not None:
                    generated_reports.append(report)

        # 2. Discover new matching processes and attach perf record concurrently.
        child_pids = [s.proc.pid for s in self.sessions.values()]
        matches = discover_matching_processes(
            self.match,
            child_pids=child_pids,
            perf_bin=self.perf_bin,
            proc_root=self.proc_root,
        )
        for proc_info in matches:
            if proc_info.pid in self.sessions:
                continue
            self.start_recording(proc_info)

        return generated_reports

    def shutdown_all(self, reason: str = "watchdog shutdown") -> List[Path]:
        """Stop all active recordings and analyze their collected perf.data files."""
        generated_reports: List[Path] = []
        active_pids = sorted(self.sessions.keys())
        if active_pids:
            LOG.info("Stopping %d active recording(s): %s", len(active_pids), active_pids)
        for pid in active_pids:
            session = self.sessions.pop(pid, None)
            if session is not None:
                target_exited = not is_pid_alive(
                    pid,
                    expected_start_time=session.start_time,
                    proc_root=self.proc_root,
                )
                report = self.analyze_session(session, reason=reason, target_exited=target_exited)
                if report is not None:
                    generated_reports.append(report)
        return generated_reports

    def request_shutdown(self, signum: int, _frame: object = None) -> None:
        try:
            sig_name = signal.Signals(signum).name
        except ValueError:
            sig_name = str(signum)
        self._shutdown_signal = sig_name
        self.shutdown_event.set()

    def install_signal_handlers(self) -> None:
        signal.signal(signal.SIGINT, self.request_shutdown)
        signal.signal(signal.SIGTERM, self.request_shutdown)

    def run(self) -> int:
        self.setup()
        self.install_signal_handlers()
        LOG.info(
            "Watchdog daemon_multi started: match=%r interval=%.2fs event=%s output_dir=%s keep_data=%s sudo=%s",
            self.match,
            self.interval,
            self.probe_event,
            self.output_dir,
            self.keep_data,
            self.use_sudo,
        )
        try:
            while not self.shutdown_event.is_set():
                self.tick()
                self.shutdown_event.wait(timeout=self.interval)
        finally:
            reason = (
                f"watchdog shutdown ({self._shutdown_signal})"
                if self._shutdown_signal
                else "watchdog shutdown"
            )
            self.shutdown_all(reason=reason)
            LOG.info("Watchdog exited cleanly.")
        return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Continuous Linux perf uprobe watchdog for pthread_create call stacks "
            "(supports multiple concurrent matching processes)."
        )
    )
    parser.add_argument(
        "--match",
        default=DEFAULT_MATCH,
        help=f"Keyword to match in /proc/<pid>/cmdline (default: {DEFAULT_MATCH})",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL,
        help=f"Polling interval in seconds (default: {DEFAULT_INTERVAL})",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory for perf.data and report files (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--probe-group",
        default=DEFAULT_PROBE_GROUP,
        help=f"perf uprobe event group name (default: {DEFAULT_PROBE_GROUP})",
    )
    parser.add_argument(
        "--probe-name",
        default=DEFAULT_PROBE_NAME,
        help=f"perf uprobe event name (default: {DEFAULT_PROBE_NAME})",
    )
    parser.add_argument(
        "--lib-path",
        default=None,
        help="Explicit path to shared library defining pthread_create (default: auto-detect)",
    )
    keep_group = parser.add_mutually_exclusive_group()
    keep_group.add_argument(
        "--keep-data",
        dest="keep_data",
        action="store_true",
        help="Keep perf_<pid>_<ts>.data files after generating reports (default)",
    )
    keep_group.add_argument(
        "--no-keep-data",
        dest="keep_data",
        action="store_false",
        help="Delete perf_<pid>_<ts>.data files after generating reports",
    )
    parser.set_defaults(keep_data=True)
    parser.add_argument(
        "--perf-bin",
        default=DEFAULT_PERF_BIN,
        help=f"Path or command name for perf binary (default: {DEFAULT_PERF_BIN})",
    )
    parser.add_argument(
        "--sudo",
        action="store_true",
        default=False,
        help="Prefix perf invocations with `sudo` (run watchdog as non-root when only `sudo perf` is permitted)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.interval <= 0:
        parser.error("--interval must be a positive number")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    daemon = WatchdogDaemon(
        match=args.match,
        interval=args.interval,
        output_dir=args.output_dir,
        probe_group=args.probe_group,
        probe_name=args.probe_name,
        lib_path=args.lib_path,
        keep_data=args.keep_data,
        perf_bin=args.perf_bin,
        use_sudo=args.sudo,
    )
    try:
        return daemon.run()
    except RuntimeError as exc:
        LOG.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
