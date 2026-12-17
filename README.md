# Linux `perf probe` Watchdog for `pthread_create`

A continuous multi-process Linux `perf` uprobe watchdog (`watchdog_pthread_create.py`) and a matching `DIYRoom` C demo program (`diy_room_demo.c`) for capturing and reporting `pthread_create` frame-pointer call stacks.

## Files

- `watchdog_pthread_create.py` — Continuous `daemon_multi` watchdog that scans `/proc/<pid>/cmdline`, ensures a `pthread_create` uprobe via `perf probe`, records concurrent matching processes with `perf record -c 1 -g --call-graph fp`, and runs `perf report --stdio` when each process exits or when the watchdog shuts down.
- `diy_room_demo.c` + `Makefile` — C sample program simulating `DIYRoom` by periodically creating threads from two distinct non-inlined helpers (`spawn_audio_worker` and `spawn_video_worker`), compiled with `-fno-omit-frame-pointer -g -pthread`.
- `test_watchdog_pthread_create.py` — Unit and end-to-end tests (using mocked `perf` subprocesses plus the real compiled `diy_room_demo` binary).

## Prerequisites & Linux Permission Requirements

Real `perf probe` + `perf record` execution requires a Linux host with:

1. **Python 3.6+** (standard library only, tested for Python 3.6.8+ compatibility).
2. **`perf` installed** (e.g. `linux-tools-common` and `linux-tools-$(uname -r)` on Ubuntu/Debian, or `perf` on RHEL/Fedora).
3. **Privileges**:
   - Run as `root` (`sudo`), **or** grant `CAP_PERFMON` + `CAP_SYS_ADMIN` (for registering uprobes in tracefs `/sys/kernel/tracing/uprobe_events` or `/sys/kernel/debug/tracing/uprobe_events`).
   - If running non-root with `CAP_PERFMON`, ensure `/proc/sys/kernel/perf_event_paranoid` permits profiling (typically `<= 0` or `-1`):
     ```bash
     sudo sysctl -w kernel.perf_event_paranoid=-1
     ```
4. **Frame pointers**: Target binaries (such as `diy_room_demo`) should be compiled with `-fno-omit-frame-pointer -g` so `--call-graph fp` unwinds user-space call stacks cleanly.

## Build & Run the Demo Program

```bash
make
./diy_room_demo --tag DIYRoom --duration 6 --interval 1
```

Options for `diy_room_demo`:
- `--tag NAME` — Tag included in logs and `/proc/<pid>/cmdline` (default: `DIYRoom`)
- `--duration SECONDS` — Total run time in seconds (default: `6.0`)
- `--interval SECONDS` — Delay between thread-creation cycles (default: `1.0`)

## Run the Watchdog

In one terminal, run as root (`sudo python3 ...`) **or** as a normal user with `--sudo` (when sudoers permits `sudo perf` but not `sudo python3`):

```bash
# Option A: non-root user with `sudo perf` access
python3 watchdog_pthread_create.py \
  --sudo \
  --match DIYRoom \
  --interval 0.5 \
  --output-dir ./perf_watchdog_output

# Option B: running directly as root
sudo python3 watchdog_pthread_create.py \
  --match DIYRoom \
  --interval 0.5 \
  --output-dir ./perf_watchdog_output
```

In another terminal, start one or more demo processes concurrently:

```bash
./diy_room_demo --tag DIYRoom --duration 6 --interval 1 &
./diy_room_demo --tag DIYRoom --duration 8 --interval 1 &
wait
```

When each `DIYRoom` process exits (or when you send `SIGINT` / `SIGTERM` to the watchdog), the watchdog flushes `perf record` with `SIGINT`, runs `perf report --stdio`, writes `report_<pid>_<ts>.txt`, and logs a concise call-stack summary.

### Watchdog CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `--match` | `DIYRoom` | Substring matched against `/proc/<pid>/cmdline` |
| `--interval` | `0.5` | Process discovery polling interval (seconds) |
| `--output-dir` | `./perf_watchdog_output` | Output directory for `perf_*.data` and `report_*.txt` |
| `--probe-group` | `probe_watchdog` | `perf probe` uprobe event group |
| `--probe-name` | `pthread_create` | `perf probe` uprobe event name |
| `--lib-path` | *(auto-detect)* | Explicit path to shared library defining `pthread_create` (auto-detects glibc `>= 2.34` `libc.so.6` vs older `libpthread.so.0`) |
| `--keep-data` / `--no-keep-data` | `--keep-data` | Keep or delete `perf_<pid>_<ts>.data` after `perf report` completes |
| `--perf-bin` | `perf` | Path or command name for the `perf` binary |
| `--sudo` | off | Prefix all `perf` commands with `sudo` (run watchdog as non-root when only `sudo perf` is permitted) |
| `-v`, `--verbose` | off | Enable debug logging |

### Output Files

- `<output-dir>/perf_<pid>_<ts>.data` — Raw `perf record` capture (deleted after reporting if `--no-keep-data` is set).
- `<output-dir>/report_<pid>_<ts>.txt` — Metadata header plus full `perf report --stdio` call-stack output.

## Running Tests

```bash
make test
```

This builds `diy_room_demo` and runs `test_watchdog_pthread_create.py` (unit tests for library detection, `/proc` filtering, uprobe setup, multi-PID recording, timeout fallbacks, and an end-to-end daemon test against real `diy_room_demo` processes using a mock `--perf-bin`).
