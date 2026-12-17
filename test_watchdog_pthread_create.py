#!/usr/bin/env python3
"""Unit and integration tests for watchdog_pthread_create.py and diy_room_demo."""

import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from typing import Dict, List
import unittest
from unittest import mock

import watchdog_pthread_create as wd


def _create_fake_proc_entry(
    proc_root: Path,
    pid: int,
    *,
    comm: str,
    state: str,
    ppid: int,
    cmdline: List[str],
    starttime: int = 1000,
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # Build /proc/<pid>/stat with 22+ fields so starttime (field 22) is at rest[19].
    fields = [state, str(ppid)] + ["0"] * 17 + [str(starttime), "0", "0"]
    (pdir / "stat").write_text(f"{pid} ({comm}) {' '.join(fields)}\n", encoding="utf-8")
    raw_cmd = b"\x00".join(arg.encode("utf-8") for arg in cmdline) + (b"\x00" if cmdline else b"")
    (pdir / "cmdline").write_bytes(raw_cmd)


class TestArgParser(unittest.TestCase):
    def test_defaults_and_flags(self) -> None:
        parser = wd.build_arg_parser()
        args = parser.parse_args([])
        self.assertEqual(args.match, "DIYRoom")
        self.assertEqual(args.interval, 0.5)
        self.assertEqual(args.output_dir, "./perf_watchdog_output")
        self.assertEqual(args.probe_group, "probe_watchdog")
        self.assertEqual(args.probe_name, "pthread_create")
        self.assertIsNone(args.lib_path)
        self.assertTrue(args.keep_data)
        self.assertEqual(args.perf_bin, "perf")
        self.assertFalse(args.sudo)

        args2 = parser.parse_args(
            [
                "--match",
                "CustomTag",
                "--interval",
                "0.25",
                "--output-dir",
                "/tmp/out",
                "--probe-group",
                "mygrp",
                "--probe-name",
                "myprobe",
                "--lib-path",
                "/lib/libc.so.6",
                "--no-keep-data",
                "--perf-bin",
                "/usr/bin/perf",
                "--sudo",
            ]
        )
        self.assertEqual(args2.match, "CustomTag")
        self.assertEqual(args2.interval, 0.25)
        self.assertEqual(args2.output_dir, "/tmp/out")
        self.assertEqual(args2.probe_group, "mygrp")
        self.assertEqual(args2.probe_name, "myprobe")
        self.assertEqual(args2.lib_path, "/lib/libc.so.6")
        self.assertFalse(args2.keep_data)
        self.assertEqual(args2.perf_bin, "/usr/bin/perf")
        self.assertTrue(args2.sudo)

        args3 = parser.parse_args(["--keep-data"])
        self.assertTrue(args3.keep_data)


class TestLibraryDetection(unittest.TestCase):
    def test_real_host_detects_defined_pthread_create(self) -> None:
        detected = wd.detect_pthread_library()
        self.assertTrue(os.path.isfile(detected))
        self.assertTrue(wd.library_defines_symbol(detected, "pthread_create"))

    def test_glibc_234_plus_picks_libc_over_stub_libpthread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stub_pthread = os.path.join(tmp, "libpthread.so.0")
            libc = os.path.join(tmp, "libc.so.6")
            Path(stub_pthread).write_bytes(b"stub")
            Path(libc).write_bytes(b"libc")

            def fake_defines(path: str, symbol: str = "pthread_create") -> bool:
                return path == os.path.realpath(libc)

            with mock.patch.object(wd, "collect_candidate_libraries", return_value=[os.path.realpath(stub_pthread), os.path.realpath(libc)]):
                with mock.patch.object(wd, "library_defines_symbol", side_effect=fake_defines):
                    self.assertEqual(wd.detect_pthread_library(), os.path.realpath(libc))

    def test_older_glibc_picks_libpthread(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            libc = os.path.join(tmp, "libc.so.6")
            libpthread = os.path.join(tmp, "libpthread.so.0")
            Path(libc).write_bytes(b"libc")
            Path(libpthread).write_bytes(b"pthread")

            def fake_defines(path: str, symbol: str = "pthread_create") -> bool:
                return path == os.path.realpath(libpthread)

            with mock.patch.object(wd, "collect_candidate_libraries", return_value=[os.path.realpath(libc), os.path.realpath(libpthread)]):
                with mock.patch.object(wd, "library_defines_symbol", side_effect=fake_defines):
                    self.assertEqual(wd.detect_pthread_library(), os.path.realpath(libpthread))

    def test_explicit_lib_path_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom = os.path.join(tmp, "custom_libc.so")
            Path(custom).write_bytes(b"dummy")
            self.assertEqual(wd.detect_pthread_library(lib_path=custom), os.path.realpath(custom))
            with self.assertRaises(RuntimeError):
                wd.detect_pthread_library(lib_path=os.path.join(tmp, "missing.so"))


class TestProcessDiscovery(unittest.TestCase):
    def test_discovers_matches_and_excludes_self_children_perf_zombies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp)
            # Wrapper sudo parent running watchdog
            _create_fake_proc_entry(
                proc_root,
                100,
                comm="sudo",
                state="S",
                ppid=1,
                cmdline=["sudo", "python3", "watchdog_pthread_create.py", "--match", "DIYRoom"],
            )
            # Watchdog itself
            _create_fake_proc_entry(
                proc_root,
                101,
                comm="python3",
                state="R",
                ppid=100,
                cmdline=["python3", "watchdog_pthread_create.py", "--match", "DIYRoom"],
            )
            # Watchdog child process (even if not named perf)
            _create_fake_proc_entry(
                proc_root,
                102,
                comm="helper",
                state="S",
                ppid=101,
                cmdline=["helper", "DIYRoom"],
            )
            # Unrelated perf process
            _create_fake_proc_entry(
                proc_root,
                103,
                comm="perf",
                state="S",
                ppid=1,
                cmdline=["/usr/bin/perf", "record", "-o", "DIYRoom.data"],
            )
            # Custom --perf-bin process
            _create_fake_proc_entry(
                proc_root,
                104,
                comm="my_perf_mock",
                state="S",
                ppid=1,
                cmdline=["/tmp/my_perf_mock", "record", "DIYRoom"],
            )
            # Watchdog-spawned `sudo perf` child and its grandchild
            _create_fake_proc_entry(
                proc_root,
                108,
                comm="sudo",
                state="S",
                ppid=101,
                cmdline=["sudo", "/tmp/my_perf_mock", "record", "-o", "DIYRoom.data"],
            )
            _create_fake_proc_entry(
                proc_root,
                109,
                comm="worker",
                state="S",
                ppid=108,
                cmdline=["/usr/libexec/helper", "DIYRoom"],
            )
            # Unrelated `sudo -u root perf` process with flags taking arguments
            _create_fake_proc_entry(
                proc_root,
                110,
                comm="sudo",
                state="S",
                ppid=1,
                cmdline=["sudo", "-u", "root", "LC_ALL=C", "/usr/bin/perf", "record", "-o", "DIYRoom.data"],
            )
            # Zombie matching process
            _create_fake_proc_entry(
                proc_root,
                105,
                comm="diy_room_demo",
                state="Z",
                ppid=1,
                cmdline=["./diy_room_demo", "--tag", "DIYRoom"],
            )
            # Kernel thread (empty cmdline)
            _create_fake_proc_entry(
                proc_root,
                106,
                comm="kworker/0:0",
                state="I",
                ppid=2,
                cmdline=[],
            )
            # Unrelated process
            _create_fake_proc_entry(
                proc_root,
                107,
                comm="bash",
                state="S",
                ppid=1,
                cmdline=["/bin/bash"],
            )
            # Two valid concurrent DIYRoom targets
            _create_fake_proc_entry(
                proc_root,
                201,
                comm="diy_room_demo",
                state="S",
                ppid=1,
                cmdline=["./diy_room_demo", "--tag", "DIYRoom"],
                starttime=5555,
            )
            _create_fake_proc_entry(
                proc_root,
                202,
                comm="diy_room_demo",
                state="S",
                ppid=1,
                cmdline=["./diy_room_demo", "--tag", "DIYRoom-2"],
                starttime=6666,
            )

            matches = wd.discover_matching_processes(
                "DIYRoom",
                self_pid=101,
                child_pids=[102, 108],
                perf_bin="/tmp/my_perf_mock",
                proc_root=str(proc_root),
                script_name="watchdog_pthread_create.py",
            )
            self.assertEqual([m.pid for m in matches], [201, 202])
            self.assertEqual(matches[0].start_time, 5555)
            self.assertEqual(matches[1].start_time, 6666)


class TestEnsureUprobe(unittest.TestCase):
    def test_reuses_existing_probe(self) -> None:
        list_out = "  probe_watchdog:pthread_create (on pthread_create@/lib/x86_64-linux-gnu/libc.so.6)\n"
        with mock.patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=["perf", "probe", "-l"],
                returncode=0,
                stdout=list_out,
                stderr="",
            )
            event = wd.ensure_uprobe("perf", "/lib/x86_64-linux-gnu/libc.so.6", "probe_watchdog", "pthread_create")
            self.assertEqual(event, "probe_watchdog:pthread_create")
            mock_run.assert_called_once()

    def test_creates_probe_when_absent_and_ignores_suffix_collision(self) -> None:
        list_out = "  probe_watchdog:pthread_create_1 (on pthread_create@/lib/x86_64-linux-gnu/libc.so.6)\n"
        with mock.patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(["perf", "probe", "-l"], 0, list_out, ""),
                subprocess.CompletedProcess(["perf", "probe", "-x", "/lib/libc.so.6", "probe_watchdog:pthread_create=pthread_create"], 0, "Added new event\n", ""),
            ]
            event = wd.ensure_uprobe("perf", "/lib/libc.so.6", "probe_watchdog", "pthread_create")
            self.assertEqual(event, "probe_watchdog:pthread_create")
            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(
                mock_run.call_args_list[1][0][0],
                ["perf", "probe", "-x", "/lib/libc.so.6", "probe_watchdog:pthread_create=pthread_create"],
            )

    def test_permission_error_includes_hint(self) -> None:
        with mock.patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(["perf", "probe", "-l"], 0, "", ""),
                subprocess.CompletedProcess(["perf", "probe"], 255, "", "Failed to open uprobe_events: Permission denied"),
                subprocess.CompletedProcess(["perf", "probe", "-l"], 0, "", ""),
            ]
            with self.assertRaises(RuntimeError) as ctx:
                wd.ensure_uprobe("perf", "/lib/libc.so.6", "probe_watchdog", "pthread_create")
            self.assertIn("CAP_PERFMON", str(ctx.exception))

    def test_use_sudo_prefixes_probe_commands(self) -> None:
        with mock.patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                subprocess.CompletedProcess(["sudo", "/usr/bin/perf", "probe", "-l"], 0, "", ""),
                subprocess.CompletedProcess(
                    ["sudo", "/usr/bin/perf", "probe", "-x", "/lib/libc.so.6", "probe_watchdog:pthread_create=pthread_create"],
                    0,
                    "Added new event\n",
                    "",
                ),
            ]
            event = wd.ensure_uprobe(
                "/usr/bin/perf",
                "/lib/libc.so.6",
                "probe_watchdog",
                "pthread_create",
                use_sudo=True,
            )
            self.assertEqual(event, "probe_watchdog:pthread_create")
            self.assertEqual(
                mock_run.call_args_list[0][0][0],
                ["sudo", "/usr/bin/perf", "probe", "-l"],
            )
            self.assertEqual(
                mock_run.call_args_list[1][0][0],
                ["sudo", "/usr/bin/perf", "probe", "-x", "/lib/libc.so.6", "probe_watchdog:pthread_create=pthread_create"],
            )


class TestDaemonMocked(unittest.TestCase):
    def test_multi_process_lifecycle_and_no_keep_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp) / "proc"
            out_dir = Path(tmp) / "out"
            _create_fake_proc_entry(proc_root, 301, comm="diy_room_demo", state="S", ppid=1, cmdline=["./diy_room_demo", "--tag", "DIYRoom"], starttime=111)
            _create_fake_proc_entry(proc_root, 302, comm="diy_room_demo", state="S", ppid=1, cmdline=["./diy_room_demo", "--tag", "DIYRoom"], starttime=222)

            spawned_cmds: List[List[str]] = []
            fake_procs: Dict[int, mock.MagicMock] = {}

            def fake_popen(cmd, **kwargs):
                spawned_cmds.append(cmd)
                target_pid = int(cmd[cmd.index("-p") + 1])
                data_file = Path(cmd[cmd.index("-o") + 1])
                proc = mock.MagicMock()
                proc.pid = 9000 + target_pid
                proc.returncode = None
                proc.poll.side_effect = lambda: proc.returncode

                def handle_signal(sig):
                    if sig == signal.SIGINT:
                        data_file.write_bytes(b"PERFILE2_MOCK_DATA")
                        proc.returncode = 0

                proc.send_signal.side_effect = handle_signal
                proc.wait.side_effect = lambda timeout=None: proc.returncode
                fake_procs[target_pid] = proc
                return proc

            fake_report_out = textwrap.dedent(
                """\
                # Samples: 6 of event 'probe_watchdog:pthread_create'
                # Event count (approx.): 6
                #
                   100.00%  diy_room_demo  libc.so.6  [.] pthread_create
                            |
                            |--50.00%--spawn_audio_worker
                            |          run_room_loop
                            |          main
                             --50.00%--spawn_video_worker
                                       run_room_loop
                                       main
                """
            )

            daemon = wd.WatchdogDaemon(
                match="DIYRoom",
                interval=0.1,
                output_dir=str(out_dir),
                keep_data=False,
                proc_root=str(proc_root),
            )
            daemon.output_dir.mkdir(parents=True, exist_ok=True)
            daemon.probe_event = "probe_watchdog:pthread_create"

            with mock.patch("subprocess.Popen", side_effect=fake_popen):
                with mock.patch("subprocess.run") as mock_run:
                    mock_run.return_value = subprocess.CompletedProcess(["perf", "report"], 0, fake_report_out, "")

                    # Tick 1: both PIDs discovered and recorded concurrently
                    daemon.tick()
                    self.assertEqual(sorted(daemon.sessions.keys()), [301, 302])
                    self.assertEqual(len(spawned_cmds), 2)
                    for cmd in spawned_cmds:
                        self.assertEqual(cmd[:6], ["perf", "record", "-e", "probe_watchdog:pthread_create", "-c", "1"])
                        self.assertIn("-g", cmd)
                        self.assertIn("--call-graph", cmd)
                        self.assertEqual(cmd[cmd.index("--call-graph") + 1], "fp")

                    # PID 301 exits (removed from /proc) while PID 302 stays alive
                    for f in (proc_root / "301").iterdir():
                        f.unlink()
                    (proc_root / "301").rmdir()

                    reports = daemon.tick()
                    self.assertEqual(len(reports), 1)
                    self.assertEqual(list(daemon.sessions.keys()), [302])
                    fake_procs[301].send_signal.assert_called_once_with(signal.SIGINT)
                    report_text = reports[0].read_text(encoding="utf-8")
                    self.assertIn("spawn_audio_worker", report_text)
                    self.assertIn("spawn_video_worker", report_text)
                    # --no-keep-data deleted perf_301_*.data
                    self.assertEqual(list(out_dir.glob("perf_301_*.data")), [])

                    # Graceful shutdown flushes and analyzes remaining PID 302
                    shutdown_reports = daemon.shutdown_all(reason="watchdog shutdown (SIGTERM)")
                    self.assertEqual(len(shutdown_reports), 1)
                    self.assertEqual(daemon.sessions, {})
                    fake_procs[302].send_signal.assert_called_once_with(signal.SIGINT)
                    self.assertEqual(list(out_dir.glob("perf_*.data")), [])
                    self.assertEqual(len(list(out_dir.glob("report_*.txt"))), 2)

    def test_stop_perf_record_timeout_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daemon = wd.WatchdogDaemon(
                output_dir=tmp,
                sigint_timeout=0.05,
                sigterm_timeout=0.05,
            )
            proc = mock.MagicMock()
            proc.pid = 4242
            proc.returncode = -9
            proc.poll.return_value = None
            proc.wait.side_effect = [
                subprocess.TimeoutExpired(["perf"], 0.05),
                subprocess.TimeoutExpired(["perf"], 0.05),
                -9,
            ]
            out_f = tempfile.TemporaryFile(mode="w+b")
            out_f.write(b"perf warning: \xff invalid utf-8\n")
            out_f.flush()
            session = wd.RecordingSession(
                pid=1234,
                cmdline="./diy_room_demo --tag DIYRoom",
                start_time=100,
                probe_event="probe_watchdog:pthread_create",
                timestamp="20261217_120000",
                data_path=Path(tmp) / "perf_1234.data",
                report_path=Path(tmp) / "report_1234.txt",
                proc=proc,
                output_file=out_f,
                started_at=wd.datetime.now(),
            )

            rc, captured = daemon.stop_perf_record(session)
            self.assertEqual(rc, -9)
            self.assertIn("perf warning:", captured)
            self.assertEqual(
                proc.send_signal.call_args_list,
                [mock.call(signal.SIGINT), mock.call(signal.SIGTERM)],
            )
            proc.kill.assert_called_once()

    def test_sudo_mode_prefixes_record_and_report_and_waits_for_natural_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp) / "proc"
            out_dir = Path(tmp) / "out"
            _create_fake_proc_entry(
                proc_root,
                401,
                comm="diy_room_demo",
                state="S",
                ppid=1,
                cmdline=["./diy_room_demo", "--tag", "DIYRoom"],
                starttime=333,
            )

            spawned_cmds: List[List[str]] = []
            popen_kwargs: List[Dict[str, object]] = []
            fake_proc_holder: Dict[str, mock.MagicMock] = {}

            def fake_popen(cmd, **kwargs):
                spawned_cmds.append(cmd)
                popen_kwargs.append(kwargs)
                data_file = Path(cmd[cmd.index("-o") + 1])
                proc = mock.MagicMock()
                proc.pid = 9401
                proc.returncode = None
                proc.poll.side_effect = lambda: proc.returncode

                # Simulate `sudo perf record -p <pid>` flushing and exiting naturally
                # when waited on after target exit (no SIGINT required).
                def natural_wait(timeout=None):
                    data_file.write_bytes(b"PERFILE2_SUDO_MOCK")
                    proc.returncode = 0
                    return 0

                proc.wait.side_effect = natural_wait
                fake_proc_holder["proc"] = proc
                return proc

            daemon = wd.WatchdogDaemon(
                match="DIYRoom",
                interval=0.1,
                output_dir=str(out_dir),
                perf_bin="/usr/bin/perf",
                use_sudo=True,
                proc_root=str(proc_root),
                natural_exit_timeout=0.5,
                sigint_timeout=0.5,
            )
            daemon.output_dir.mkdir(parents=True, exist_ok=True)
            daemon.probe_event = "probe_watchdog:pthread_create"

            with mock.patch("subprocess.Popen", side_effect=fake_popen):
                with mock.patch("subprocess.run") as mock_run:
                    mock_run.return_value = subprocess.CompletedProcess(
                        ["sudo", "/usr/bin/perf", "report"],
                        0,
                        "# Samples: 2 of event 'probe_watchdog:pthread_create'\n  100.00% diy_room_demo\n",
                        "",
                    )

                    daemon.tick()
                    self.assertEqual(len(spawned_cmds), 1)
                    self.assertEqual(
                        spawned_cmds[0][:7],
                        ["sudo", "/usr/bin/perf", "record", "-e", "probe_watchdog:pthread_create", "-c", "1"],
                    )
                    self.assertFalse(popen_kwargs[0]["start_new_session"])

                    # Target PID 401 exits
                    for f in (proc_root / "401").iterdir():
                        f.unlink()
                    (proc_root / "401").rmdir()

                    reports = daemon.tick()
                    self.assertEqual(len(reports), 1)
                    # perf exited naturally during wait; no signal needed
                    fake_proc_holder["proc"].send_signal.assert_not_called()
                    report_cmd = mock_run.call_args_list[0][0][0]
                    self.assertEqual(report_cmd[:5], ["sudo", "/usr/bin/perf", "report", "--stdio", "-i"])

    def test_stop_perf_record_handles_permission_error_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            daemon = wd.WatchdogDaemon(
                output_dir=tmp,
                use_sudo=True,
                natural_exit_timeout=0.05,
                sigint_timeout=0.05,
                sigterm_timeout=0.05,
            )

            # Case 1: PermissionError on SIGINT, process still running after wait timeout -> no crash.
            proc1 = mock.MagicMock()
            proc1.pid = 5151
            proc1.returncode = None
            proc1.poll.return_value = None
            proc1.send_signal.side_effect = PermissionError("Operation not permitted")
            proc1.wait.side_effect = [
                subprocess.TimeoutExpired(["sudo", "perf"], 0.05),
                subprocess.TimeoutExpired(["sudo", "perf"], 0.05),
            ]
            session1 = wd.RecordingSession(
                pid=1111,
                cmdline="./diy_room_demo --tag DIYRoom",
                start_time=100,
                probe_event="probe_watchdog:pthread_create",
                timestamp="20261217_120001",
                data_path=Path(tmp) / "perf_1111.data",
                report_path=Path(tmp) / "report_1111.txt",
                proc=proc1,
                output_file=tempfile.TemporaryFile(mode="w+b"),
                started_at=wd.datetime.now(),
            )
            with self.assertLogs(wd.LOG, level="WARNING") as logs1:
                rc1, _ = daemon.stop_perf_record(session1, target_exited=False)
            self.assertIsNone(rc1)
            proc1.send_signal.assert_called_once_with(signal.SIGINT)
            proc1.kill.assert_not_called()
            self.assertTrue(any("Cannot signal root-owned perf record" in msg for msg in logs1.output))

            # Case 2: PermissionError on SIGINT, but process exits during the fallback wait.
            proc2 = mock.MagicMock()
            proc2.pid = 5252
            proc2.returncode = None
            proc2.poll.side_effect = lambda: proc2.returncode
            proc2.send_signal.side_effect = PermissionError("Operation not permitted")
            wait_calls = {"n": 0}

            def wait_then_exit(timeout=None):
                wait_calls["n"] += 1
                if wait_calls["n"] == 1:
                    raise subprocess.TimeoutExpired(["sudo", "perf"], 0.05)
                proc2.returncode = 0
                return 0

            proc2.wait.side_effect = wait_then_exit
            session2 = wd.RecordingSession(
                pid=2222,
                cmdline="./diy_room_demo --tag DIYRoom",
                start_time=200,
                probe_event="probe_watchdog:pthread_create",
                timestamp="20261217_120002",
                data_path=Path(tmp) / "perf_2222.data",
                report_path=Path(tmp) / "report_2222.txt",
                proc=proc2,
                output_file=tempfile.TemporaryFile(mode="w+b"),
                started_at=wd.datetime.now(),
            )
            rc2, _ = daemon.stop_perf_record(session2, target_exited=True)
            self.assertEqual(rc2, 0)
            self.assertEqual(wait_calls["n"], 2)


class TestEndToEndWithRealDemoBinary(unittest.TestCase):
    """End-to-end test using the compiled real diy_room_demo and a mock perf binary."""

    def test_real_diy_room_demo_processes_and_daemon_lifecycle(self) -> None:
        repo_dir = Path(__file__).resolve().parent
        demo_bin = repo_dir / "diy_room_demo"
        if not demo_bin.exists():
            self.skipTest("diy_room_demo binary not built")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "output"
            probe_state = tmp_path / "probes.txt"
            mock_perf = tmp_path / "mock_perf.py"

            mock_perf.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env python3
                    import os, pathlib, signal, sys, time

                    STATE = pathlib.Path({str(probe_state)!r})
                    args = sys.argv[1:]
                    if not args:
                        sys.exit(2)

                    sub = args[0]
                    if sub == "probe":
                        if "-l" in args:
                            if STATE.exists():
                                sys.stdout.write(STATE.read_text(encoding="utf-8"))
                            sys.exit(0)
                        if "-x" in args:
                            lib = args[args.index("-x") + 1]
                            spec = args[-1]
                            event = spec.split("=", 1)[0]
                            line = f"  {{event}} (on pthread_create@{{lib}})\\n"
                            existing = STATE.read_text(encoding="utf-8") if STATE.exists() else ""
                            if event not in existing:
                                STATE.write_text(existing + line, encoding="utf-8")
                            print(f"Added new event: {{event}}")
                            sys.exit(0)

                    if sub == "record":
                        pid = args[args.index("-p") + 1]
                        out = pathlib.Path(args[args.index("-o") + 1])
                        event = args[args.index("-e") + 1]
                        count = args[args.index("-c") + 1]
                        if count != "1":
                            sys.exit(3)
                        stop = False

                        def on_sig(signum, frame):
                            global stop
                            stop = True

                        signal.signal(signal.SIGINT, on_sig)
                        signal.signal(signal.SIGTERM, on_sig)
                        while not stop:
                            if not pathlib.Path(f"/proc/{{pid}}").exists():
                                break
                            time.sleep(0.05)
                        out.write_text(f"MOCK_PERF_DATA pid={{pid}} event={{event}}\\n", encoding="utf-8")
                        sys.exit(0)

                    if sub == "report":
                        in_path = pathlib.Path(args[args.index("-i") + 1])
                        content = in_path.read_text(encoding="utf-8").strip()
                        print("# Samples: 4 of event 'probe_watchdog:pthread_create'")
                        print("# Event count (approx.): 4")
                        print("#")
                        print(f"   100.00%  diy_room_demo  libc.so.6  [.] pthread_create  # {{content}}")
                        print("            |--50.00%--spawn_audio_worker")
                        print("             --50.00%--spawn_video_worker")
                        sys.exit(0)

                    sys.exit(1)
                    """
                ),
                encoding="utf-8",
            )
            mock_perf.chmod(mock_perf.stat().st_mode | stat.S_IXUSR)

            unique_tag = f"DIYRoomTest_{os.getpid()}"
            watchdog_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(repo_dir / "watchdog_pthread_create.py"),
                    "--match",
                    unique_tag,
                    "--interval",
                    "0.1",
                    "--output-dir",
                    str(out_dir),
                    "--perf-bin",
                    str(mock_perf),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
            )

            demo_short_1 = None
            demo_short_2 = None
            demo_long = None
            try:
                # Wait briefly for watchdog to finish setup and register probe.
                deadline = time.monotonic() + 5.0
                while not probe_state.exists() and watchdog_proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not probe_state.exists():
                    watchdog_proc.terminate()
                    out, _ = watchdog_proc.communicate(timeout=3.0)
                    self.fail(f"Watchdog did not register uprobe via mock perf (rc={watchdog_proc.returncode}):\n{out}")

                # Start two concurrent short-lived DIYRoom processes and one longer-lived process.
                demo_short_1 = subprocess.Popen(
                    [str(demo_bin), "--tag", f"{unique_tag}_A", "--duration", "0.8", "--interval", "0.35"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    universal_newlines=True,
                )
                demo_short_2 = subprocess.Popen(
                    [str(demo_bin), "--tag", f"{unique_tag}_B", "--duration", "0.8", "--interval", "0.35"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    universal_newlines=True,
                )
                demo_long = subprocess.Popen(
                    [str(demo_bin), "--tag", f"{unique_tag}_LONG", "--duration", "10.0", "--interval", "1.0"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    universal_newlines=True,
                )

                self.assertEqual(demo_short_1.wait(timeout=5.0), 0)
                self.assertEqual(demo_short_2.wait(timeout=5.0), 0)

                # Wait until reports for both exited short processes are written.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    reports = list(out_dir.glob("report_*.txt"))
                    has_1 = any(f"report_{demo_short_1.pid}_" in p.name for p in reports)
                    has_2 = any(f"report_{demo_short_2.pid}_" in p.name for p in reports)
                    if has_1 and has_2:
                        break
                    time.sleep(0.05)

                # Gracefully stop watchdog while demo_long is still running.
                watchdog_proc.send_signal(signal.SIGTERM)
                watchdog_out, _ = watchdog_proc.communicate(timeout=8.0)
                self.assertEqual(watchdog_proc.returncode, 0, msg=watchdog_out)

                reports = sorted(out_dir.glob("report_*.txt"))
                data_files = sorted(out_dir.glob("perf_*.data"))
                self.assertEqual(len(reports), 3, msg=f"Expected 3 reports, got {reports}\n{watchdog_out}")
                self.assertEqual(len(data_files), 3)

                for pid in (demo_short_1.pid, demo_short_2.pid, demo_long.pid):
                    matching = [p for p in reports if p.name.startswith(f"report_{pid}_")]
                    self.assertEqual(len(matching), 1, msg=f"Missing report for pid={pid}: {reports}")
                    text = matching[0].read_text(encoding="utf-8")
                    self.assertIn(f"# Target PID: {pid}", text)
                    self.assertIn("spawn_audio_worker", text)
                    self.assertIn("spawn_video_worker", text)
            finally:
                for p in (demo_short_1, demo_short_2, demo_long, watchdog_proc):
                    if p is not None:
                        if p.poll() is None:
                            p.terminate()
                            try:
                                p.wait(timeout=3.0)
                            except subprocess.TimeoutExpired:
                                p.kill()
                                p.wait(timeout=2.0)
                        if p.stdout is not None:
                            p.stdout.close()


if __name__ == "__main__":
    unittest.main()
