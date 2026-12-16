#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BTF_HELPER="${SCRIPT_DIR}/btf_offset.py"
REPORT_PARSER="${SCRIPT_DIR}/parse_cow_report.py"

TARGET_PID=""
READY_FILE=""
OUT_DIR=""
PROBE_MODE="both"
EXCLUDE_ZERO_PAGE=1
SYMBOLIC=0
SHOW_KERNEL_STACK=0
QUIET=0

usage() {
    cat <<'EOF'
Usage: trace_cow.sh -p <child_pid> [options]

Trace Copy-on-Write (COW) modifications made by a forked child process to
parent-inherited memory via perf kprobes on do_wp_page / wp_page_copy.

Required:
  -p, --pid <pid>              Target child PID to trace.

Options:
  --ready-file <path>          Write "READY" atomically once perf record is attached.
  --out-dir <dir>              Directory for perf.data, maps.txt, and report
                               (default: /tmp/cow_trace_<pid>_<ts>).
  --probe-mode <mode>          One of: both (default), wp_page_copy, do_wp_page.
                               "both" probes do_wp_page + wp_page_copy and correlates
                               them so real shared-page COW copies are separated from
                               zero-page faults and page reuse.
  --include-zero-page          Do not filter zero-page faults (vmf->page == NULL).
  --symbolic                   Use symbolic perf probe args (requires kernel debuginfo)
                               instead of BTF-resolved register offsets.
  --show-kernel-stack          Include kernel call stack frames in the parsed report.
  -q, --quiet                  Suppress status logs (still prints final report).
  -h, --help                   Show this help message.

Environment:
  PERF_BIN                     Explicit path to perf binary.
EOF
}

log() {
    if [[ "$QUIET" -eq 0 ]]; then
        echo "[trace_cow] $*" >&2
    fi
}

die() {
    echo "[trace_cow] ERROR: $*" >&2
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -p|--pid)
            TARGET_PID="${2:-}"
            shift 2
            ;;
        --ready-file)
            READY_FILE="${2:-}"
            shift 2
            ;;
        --out-dir)
            OUT_DIR="${2:-}"
            shift 2
            ;;
        --probe-mode)
            PROBE_MODE="${2:-}"
            shift 2
            ;;
        --include-zero-page)
            EXCLUDE_ZERO_PAGE=0
            shift
            ;;
        --symbolic)
            SYMBOLIC=1
            shift
            ;;
        --show-kernel-stack)
            SHOW_KERNEL_STACK=1
            shift
            ;;
        -q|--quiet)
            QUIET=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (use --help for usage)"
            ;;
    esac
done

[[ -n "$TARGET_PID" ]] || die "Missing required -p <child_pid> argument"
[[ "$TARGET_PID" =~ ^[0-9]+$ ]] || die "Invalid PID: $TARGET_PID"
[[ -d "/proc/${TARGET_PID}" ]] || die "Process ${TARGET_PID} does not exist"

case "$PROBE_MODE" in
    both|wp_page_copy|do_wp_page) ;;
    *) die "Invalid --probe-mode: ${PROBE_MODE} (expected: both, wp_page_copy, do_wp_page)" ;;
esac

if [[ "$(id -u)" -ne 0 ]]; then
    die "Must run as root (e.g. via sudo) to register kprobes and trace events"
fi

find_perf_bin() {
    if [[ -n "${PERF_BIN:-}" ]]; then
        [[ -x "$PERF_BIN" ]] || die "PERF_BIN is not executable: $PERF_BIN"
        echo "$PERF_BIN"
        return 0
    fi

    if command -v perf >/dev/null 2>&1; then
        if perf --version >/dev/null 2>&1; then
            command -v perf
            return 0
        fi
    fi

    local candidate
    candidate="$(ls -1 /usr/lib/linux-tools-*/perf 2>/dev/null | sort -V | tail -n 1 || true)"
    if [[ -n "$candidate" && -x "$candidate" ]]; then
        echo "$candidate"
        return 0
    fi

    die "No working perf binary found. Install linux-tools-generic or set PERF_BIN."
}

PERF="$(find_perf_bin)"
log "Using perf binary: ${PERF} ($("$PERF" --version 2>&1 | head -n 1))"

if [[ -z "$OUT_DIR" ]]; then
    OUT_DIR="/tmp/cow_trace_${TARGET_PID}_$(date +%Y%m%d_%H%M%S)"
fi
mkdir -p "$OUT_DIR"

PERF_DATA="${OUT_DIR}/perf.data"
PERF_SCRIPT_OUT="${OUT_DIR}/perf_script.txt"
PERF_RECORD_LOG="${OUT_DIR}/perf_record.log"
MAPS_FILE="${OUT_DIR}/maps.txt"
REPORT_FILE="${OUT_DIR}/cow_report.txt"
CTL_FIFO="${OUT_DIR}/perf_ctl.fifo.$$"
ACK_FIFO="${OUT_DIR}/perf_ack.fifo.$$"

PROBE_DO_WP="cow_do_wp_page_$$"
PROBE_WP_COPY="cow_wp_page_copy_$$"
ADDED_PROBES=()
PERF_PID=""
CLEANED_UP=0

cleanup() {
    if [[ "$CLEANED_UP" -eq 1 ]]; then
        return
    fi
    CLEANED_UP=1

    if [[ -n "$PERF_PID" ]] && kill -0 "$PERF_PID" 2>/dev/null; then
        kill -INT "$PERF_PID" 2>/dev/null || true
        wait "$PERF_PID" 2>/dev/null || true
    fi

    rm -f "$CTL_FIFO" "$ACK_FIFO" 2>/dev/null || true

    if [[ "${#ADDED_PROBES[@]}" -gt 0 ]]; then
        local del_args=()
        for p in "${ADDED_PROBES[@]}"; do
            del_args+=(-d "probe:${p}")
        done
        "$PERF" probe -q "${del_args[@]}" 2>/dev/null || true
    fi
}

on_signal() {
    if [[ -n "$PERF_PID" ]] && kill -0 "$PERF_PID" 2>/dev/null; then
        kill -INT "$PERF_PID" 2>/dev/null || true
    fi
}

trap cleanup EXIT
trap on_signal INT TERM

# Snapshot target /proc/<pid>/maps before workload runs.
if [[ -r "/proc/${TARGET_PID}/maps" ]]; then
    cp "/proc/${TARGET_PID}/maps" "$MAPS_FILE"
else
    die "Cannot read /proc/${TARGET_PID}/maps"
fi

# Build perf probe argument definitions.
DO_WP_DEF=""
WP_COPY_DEF=""

if [[ "$SYMBOLIC" -eq 1 ]]; then
    DO_WP_DEF="${PROBE_DO_WP}=do_wp_page addr=vmf->address real_addr=vmf->real_address orig_pte=vmf->orig_pte.pte vma_start=vmf->vma->vm_start vma_end=vmf->vma->vm_end"
    WP_COPY_DEF="${PROBE_WP_COPY}=wp_page_copy addr=vmf->address real_addr=vmf->real_address orig_pte=vmf->orig_pte.pte page=vmf->page vma_start=vmf->vma->vm_start vma_end=vmf->vma->vm_end"
else
    [[ -f "$BTF_HELPER" ]] || die "Missing BTF helper: $BTF_HELPER"
    eval "$(python3 "$BTF_HELPER" --format shell)"
    log "Resolved BTF offsets (${ARG1_REG}): addr=${VMF_ADDR} real_addr=${VMF_REAL_ADDR} orig_pte=${VMF_ORIG_PTE} page=${VMF_PAGE} vma=${VMF_VMA} (start=${VMA_START}, end=${VMA_END})"

    VMA_DEREF_START="+${VMA_START}(+${VMF_VMA}(${ARG1_REG})):x64"
    VMA_DEREF_END="+${VMA_END}(+${VMF_VMA}(${ARG1_REG})):x64"
    VMA_FLAGS_ARG=""
    if [[ -n "${VMA_FLAGS:-}" ]]; then
        VMA_FLAGS_ARG=" vma_flags=+${VMA_FLAGS}(+${VMF_VMA}(${ARG1_REG})):x64"
    fi

    DO_WP_DEF="${PROBE_DO_WP}=do_wp_page addr=+${VMF_ADDR}(${ARG1_REG}):x64 real_addr=+${VMF_REAL_ADDR}(${ARG1_REG}):x64 orig_pte=+${VMF_ORIG_PTE}(${ARG1_REG}):x64 vma_start=${VMA_DEREF_START} vma_end=${VMA_DEREF_END}${VMA_FLAGS_ARG}"
    WP_COPY_DEF="${PROBE_WP_COPY}=wp_page_copy addr=+${VMF_ADDR}(${ARG1_REG}):x64 real_addr=+${VMF_REAL_ADDR}(${ARG1_REG}):x64 orig_pte=+${VMF_ORIG_PTE}(${ARG1_REG}):x64 page=+${VMF_PAGE}(${ARG1_REG}):x64 vma_start=${VMA_DEREF_START} vma_end=${VMA_DEREF_END}${VMA_FLAGS_ARG}"
fi

register_probes() {
    # Register all probes in a single `perf probe` invocation so kernels with
    # large vmlinux debuginfo only load symbols once.
    local probe_args=()
    local names=()
    while [[ $# -ge 2 ]]; do
        names+=("$1")
        probe_args+=(--add "$2")
        shift 2
    done
    "$PERF" probe -q -f "${probe_args[@]}" || die "Failed to register perf probes: ${probe_args[*]}"
    for name in "${names[@]}"; do
        ADDED_PROBES+=("$name")
        log "Registered probe: probe:${name}"
    done
}

EVENT_ARGS=()
case "$PROBE_MODE" in
    both)
        register_probes "$PROBE_DO_WP" "$DO_WP_DEF" "$PROBE_WP_COPY" "$WP_COPY_DEF"
        EVENT_ARGS+=(-e "probe:${PROBE_DO_WP}" -e "probe:${PROBE_WP_COPY}")
        ;;
    do_wp_page)
        register_probes "$PROBE_DO_WP" "$DO_WP_DEF"
        EVENT_ARGS+=(-e "probe:${PROBE_DO_WP}")
        ;;
    wp_page_copy)
        register_probes "$PROBE_WP_COPY" "$WP_COPY_DEF"
        EVENT_ARGS+=(-e "probe:${PROBE_WP_COPY}")
        if [[ "$EXCLUDE_ZERO_PAGE" -eq 1 ]]; then
            EVENT_ARGS+=(--filter "page != 0")
        fi
        ;;
esac

[[ -d "/proc/${TARGET_PID}" ]] || die "Target process ${TARGET_PID} exited before perf record could attach"

log "Starting perf record -g on PID ${TARGET_PID} (mode=${PROBE_MODE})..."

# `perf record -h` exits with 129; capture output safely under `set -euo pipefail`.
PERF_RECORD_HELP="$("$PERF" record -h 2>&1 || true)"

if grep -q -- '--control' <<<"$PERF_RECORD_HELP" && grep -q -- '-D, --delay' <<<"$PERF_RECORD_HELP"; then
    # Deterministic handshake (perf >= 5.9): start perf with events disabled (-D -1),
    # then send "enable" over control FIFO and wait for "ack" after synthesis completes.
    mkfifo "$CTL_FIFO" "$ACK_FIFO"
    exec 3<>"$CTL_FIFO"
    exec 4<>"$ACK_FIFO"

    "$PERF" record -g -p "$TARGET_PID" -D -1 \
        --control="fifo:${CTL_FIFO},${ACK_FIFO}" \
        -o "$PERF_DATA" "${EVENT_ARGS[@]}" >"$PERF_RECORD_LOG" 2>&1 &
    PERF_PID=$!

    printf 'enable\n' >&3
    ack=""
    if ! IFS= read -r -t 10 ack <&4 || [[ "$ack" != "ack" ]]; then
        exec 3>&- 4>&-
        cat "$PERF_RECORD_LOG" >&2 || true
        die "perf record control handshake failed (ack='${ack}')"
    fi
    exec 3>&- 4>&-
else
    # Legacy perf compatibility (e.g. perf 5.4): only use universal flags (-g -p -o -e).
    "$PERF" record -g -p "$TARGET_PID" -o "$PERF_DATA" "${EVENT_ARGS[@]}" >"$PERF_RECORD_LOG" 2>&1 &
    PERF_PID=$!

    tries=0
    attached=0
    while (( tries < 250 )); do
        if ! kill -0 "$PERF_PID" 2>/dev/null; then
            cat "$PERF_RECORD_LOG" >&2 || true
            die "perf record exited prematurely before attaching"
        fi
        if [[ ! -d "/proc/${TARGET_PID}" ]]; then
            die "Target process ${TARGET_PID} exited while perf record was attaching"
        fi
        if [[ -f "$PERF_DATA" ]] && ls -l "/proc/${PERF_PID}/fd" 2>/dev/null | grep -q 'perf_event'; then
            # Allow perf to finish /proc/<pid> MMAP/COMM synthesis before signaling READY.
            sleep 0.15
            attached=1
            break
        fi
        sleep 0.02
        ((tries += 1))
    done
    if [[ "$attached" -ne 1 ]]; then
        cat "$PERF_RECORD_LOG" >&2 || true
        die "Timed out waiting for perf record to attach to PID ${TARGET_PID}"
    fi
fi

log "perf record attached and enabled (perf PID=${PERF_PID})"

if [[ -n "$READY_FILE" ]]; then
    mkdir -p "$(dirname "$READY_FILE")"
    printf 'READY\n' > "${READY_FILE}.tmp.$$"
    mv "${READY_FILE}.tmp.$$" "$READY_FILE"
    log "Signaled ready file: ${READY_FILE}"
fi

# Wait for perf record to exit (it exits automatically when TARGET_PID exits,
# or when signaled with SIGINT/SIGTERM).
set +e
wait "$PERF_PID"
PERF_RC=$?
set -e
PERF_PID=""

if [[ "$PERF_RC" -ne 0 && "$PERF_RC" -ne 130 && "$PERF_RC" -ne 143 ]]; then
    cat "$PERF_RECORD_LOG" >&2 || true
    die "perf record failed with exit code ${PERF_RC}"
fi

# Refresh maps if target is still alive (captures any later mappings).
if [[ -r "/proc/${TARGET_PID}/maps" ]]; then
    cp "/proc/${TARGET_PID}/maps" "$MAPS_FILE" 2>/dev/null || true
fi

log "Extracting perf script output..."
"$PERF" script -i "$PERF_DATA" > "$PERF_SCRIPT_OUT"

PARSER_ARGS=(
    --perf-script "$PERF_SCRIPT_OUT"
    --maps "$MAPS_FILE"
    --probe-mode "$PROBE_MODE"
    --do-wp-probe "probe:${PROBE_DO_WP}"
    --wp-copy-probe "probe:${PROBE_WP_COPY}"
)
if [[ "$EXCLUDE_ZERO_PAGE" -eq 0 ]]; then
    PARSER_ARGS+=(--include-zero-page)
fi
if [[ "$SHOW_KERNEL_STACK" -eq 1 ]]; then
    PARSER_ARGS+=(--show-kernel-stack)
fi

python3 "$REPORT_PARSER" "${PARSER_ARGS[@]}" | tee "$REPORT_FILE"

if [[ -n "${SUDO_UID:-}" && -n "${SUDO_GID:-}" ]]; then
    chown -R "${SUDO_UID}:${SUDO_GID}" "$OUT_DIR" 2>/dev/null || true
fi

log "Artifacts saved in: ${OUT_DIR}"
