#!/usr/bin/env python3
"""Parse `perf script` output for do_wp_page / wp_page_copy COW kprobes.

Correlates do_wp_page and wp_page_copy events to separate real parent-shared
COW page copies (wp_page_copy with vmf->page != 0) from zero-page faults
(wp_page_copy with vmf->page == 0) and page reuse, maps faulting addresses to
/proc/<pid>/maps VMAs, and resolves source file:line via addr2line when available.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from collections import Counter


# Example perf script header lines:
#   cow_demo 12345 [001] 1234.567890: probe:cow_do_wp_page_99: (ffffffff813dca20) addr=0x... real_addr=0x...
#   cow_demo 12345 1234.567890: probe:cow_do_wp_page_99: (ffffffff813dca20) addr=0x...
HEADER_RE = re.compile(
    r"^(?P<comm>.+?)\s+(?P<pid>\d+)(?:/(?P<tid>\d+))?\s+"
    r"(?:\[(?P<cpu>\d+)\]\s+)?(?P<time>\d+\.\d+):\s+"
    r"(?P<event>[^:]+:[^:]+):\s+\((?P<ip>[0-9a-fA-F]+)\)\s*(?P<args>.*)$"
)

FRAME_RE = re.compile(
    r"^\s+(?P<ip>[0-9a-fA-F]+)\s+(?P<sym>.+?)\s+\((?P<dso>[^)]+)\)\s*$"
)

KV_RE = re.compile(r"([a-zA-Z0-9_]+)=(0x[0-9a-fA-F]+|\d+)")

MAPS_RE = re.compile(
    r"^([0-9a-fA-F]+)-([0-9a-fA-F]+)\s+(\S+)\s+([0-9a-fA-F]+)\s+\S+\s+\d+\s*(.*)$"
)


def parse_maps(maps_path):
    vmas = []
    if not maps_path or not os.path.isfile(maps_path):
        return vmas
    with open(maps_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = MAPS_RE.match(line.strip())
            if not m:
                continue
            vmas.append(
                {
                    "start": int(m.group(1), 16),
                    "end": int(m.group(2), 16),
                    "perms": m.group(3),
                    "offset": int(m.group(4), 16),
                    "path": m.group(5).strip() or "[anon]",
                }
            )
    return vmas


def find_vma(vmas, addr):
    if addr is None:
        return None
    for vma in vmas:
        if vma["start"] <= addr < vma["end"]:
            return vma
    return None


def is_kernel_frame(ip_hex, dso):
    if dso in ("[kernel.kallsyms]", "vmlinux") or dso.startswith("[kernel"):
        return True
    try:
        if int(ip_hex, 16) >= 0xFFFF000000000000:
            return True
    except ValueError:
        pass
    return False


def parse_perf_script(path):
    events = []
    current = None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.rstrip("\n")
            if not line.strip():
                if current is not None:
                    events.append(current)
                    current = None
                continue

            hm = HEADER_RE.match(line)
            if hm:
                if current is not None:
                    events.append(current)
                kv = {}
                for k, v in KV_RE.findall(hm.group("args")):
                    kv[k] = int(v, 0)
                current = {
                    "comm": hm.group("comm").strip(),
                    "pid": int(hm.group("pid")),
                    "tid": int(hm.group("tid")) if hm.group("tid") else int(hm.group("pid")),
                    "cpu": hm.group("cpu") or "-",
                    "time": float(hm.group("time")),
                    "event": hm.group("event"),
                    "ip": hm.group("ip"),
                    "args": kv,
                    "kernel_frames": [],
                    "user_frames": [],
                }
                continue

            if current is not None:
                fm = FRAME_RE.match(line)
                if fm:
                    frame = {
                        "ip": fm.group("ip"),
                        "sym": fm.group("sym").strip(),
                        "dso": fm.group("dso").strip(),
                    }
                    if is_kernel_frame(frame["ip"], frame["dso"]):
                        current["kernel_frames"].append(frame)
                    else:
                        current["user_frames"].append(frame)

    if current is not None:
        events.append(current)
    return events


class Addr2LineResolver:
    def __init__(self, vmas):
        self.vmas = vmas
        self.addr2line = shutil.which("addr2line")
        self.cache = {}
        self.is_pie_cache = {}

    def _is_pie(self, dso):
        if dso in self.is_pie_cache:
            return self.is_pie_cache[dso]
        pie = True
        try:
            out = subprocess.check_output(
                ["readelf", "-h", dso], stderr=subprocess.DEVNULL, text=True
            )
            if "Type:" in out and "EXEC (" in out:
                pie = False
        except Exception:
            pie = True
        self.is_pie_cache[dso] = pie
        return pie

    def _runtime_to_file_addr(self, dso, ip_int):
        if not self._is_pie(dso):
            return ip_int
        for vma in self.vmas:
            if vma["path"] == dso and vma["start"] <= ip_int < vma["end"]:
                return ip_int - vma["start"] + vma["offset"]
        return None

    def resolve(self, dso, ip_hex):
        if not self.addr2line or not dso.startswith("/") or not os.path.isfile(dso):
            return None
        key = (dso, ip_hex)
        if key in self.cache:
            return self.cache[key]
        try:
            ip_int = int(ip_hex, 16)
        except ValueError:
            self.cache[key] = None
            return None

        target_addr = self._runtime_to_file_addr(dso, ip_int)
        if target_addr is None:
            self.cache[key] = None
            return None

        try:
            out = subprocess.check_output(
                [self.addr2line, "-e", dso, hex(target_addr)],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            if out and not out.startswith("??"):
                self.cache[key] = out
                return out
        except Exception:
            pass

        self.cache[key] = None
        return None


def correlate_events(events, probe_mode, do_wp_probe, wp_copy_probe):
    """Correlate do_wp_page and wp_page_copy into classified COW records."""
    records = []

    if probe_mode == "wp_page_copy":
        for ev in events:
            page = ev["args"].get("page", 0)
            kind = "REAL_COW_COPY" if page != 0 else "ZERO_PAGE"
            records.append({"kind": kind, "primary": ev, "do_wp": None, "wp_copy": ev})
        return records

    if probe_mode == "do_wp_page":
        for ev in events:
            records.append({"kind": "DO_WP_PAGE", "primary": ev, "do_wp": ev, "wp_copy": None})
        return records

    # probe_mode == "both": match each do_wp_page with its immediate wp_page_copy
    # for the same (tid, addr) when present.
    pending_do_wp = {}
    for ev in events:
        ename = ev["event"]
        addr = ev["args"].get("addr")
        key = (ev["tid"], addr)

        if ename == do_wp_probe or "do_wp_page" in ename:
            if key in pending_do_wp:
                prev = pending_do_wp.pop(key)
                records.append(
                    {
                        "kind": "WP_REUSE_OR_OTHER",
                        "primary": prev,
                        "do_wp": prev,
                        "wp_copy": None,
                    }
                )
            pending_do_wp[key] = ev
        elif ename == wp_copy_probe or "wp_page_copy" in ename:
            matched_do_wp = pending_do_wp.pop(key, None)
            page = ev["args"].get("page", 0)
            kind = "REAL_COW_COPY" if page != 0 else "ZERO_PAGE"
            records.append(
                {
                    "kind": kind,
                    "primary": matched_do_wp or ev,
                    "do_wp": matched_do_wp,
                    "wp_copy": ev,
                }
            )
        else:
            records.append({"kind": "OTHER", "primary": ev, "do_wp": ev, "wp_copy": None})

    for leftover in pending_do_wp.values():
        records.append(
            {
                "kind": "WP_REUSE_OR_OTHER",
                "primary": leftover,
                "do_wp": leftover,
                "wp_copy": None,
            }
        )

    records.sort(key=lambda r: r["primary"]["time"])
    return records


def format_vma_label(vma, args):
    if vma:
        return f"{vma['path']} ({vma['perms']} {hex(vma['start'])}-{hex(vma['end'])})"
    vs = args.get("vma_start")
    ve = args.get("vma_end")
    if vs is not None and ve is not None:
        return f"[vma {hex(vs)}-{hex(ve)}]"
    return "[unknown]"


def main():
    parser = argparse.ArgumentParser(description="Parse COW perf script output.")
    parser.add_argument("--perf-script", required=True, help="Path to perf script output")
    parser.add_argument("--maps", default="", help="Path to /proc/<pid>/maps snapshot")
    parser.add_argument("--probe-mode", default="both")
    parser.add_argument("--do-wp-probe", default="probe:cow_do_wp_page")
    parser.add_argument("--wp-copy-probe", default="probe:cow_wp_page_copy")
    parser.add_argument("--include-zero-page", action="store_true")
    parser.add_argument("--show-kernel-stack", action="store_true")
    args = parser.parse_args()

    vmas = parse_maps(args.maps)
    raw_events = parse_perf_script(args.perf_script)
    records = correlate_events(
        raw_events, args.probe_mode, args.do_wp_probe, args.wp_copy_probe
    )
    resolver = Addr2LineResolver(vmas)

    counts = Counter(r["kind"] for r in records)

    displayed = []
    for rec in records:
        if rec["kind"] == "ZERO_PAGE" and not args.include_zero_page:
            continue
        displayed.append(rec)

    print("========================================================================")
    print("Fork Child COW Memory Modification Trace Report (perf -g)")
    print("========================================================================")
    print(f"Probe mode             : {args.probe_mode}")
    print(f"Raw probe samples      : {len(raw_events)}")
    print(f"Classified events      : {len(records)}")
    zero_label = "ZERO_PAGE (shown)   " if args.include_zero_page else "ZERO_PAGE (filtered)"
    print(f"  REAL_COW_COPY        : {counts.get('REAL_COW_COPY', 0)}")
    print(f"  {zero_label} : {counts.get('ZERO_PAGE', 0)}")
    if counts.get("WP_REUSE_OR_OTHER", 0):
        print(f"  WP_REUSE_OR_OTHER    : {counts.get('WP_REUSE_OR_OTHER', 0)}")
    if counts.get("DO_WP_PAGE", 0):
        print(f"  DO_WP_PAGE           : {counts.get('DO_WP_PAGE', 0)}")
    print("========================================================================")

    if not displayed:
        print("No matching COW modification events recorded.")
        return 0

    for idx, rec in enumerate(displayed, start=1):
        ev = rec["primary"]
        wp_ev = rec["wp_copy"]
        a = ev["args"]
        real_addr = a.get("real_addr", a.get("addr"))
        page_addr = a.get("addr")
        orig_pte = a.get("orig_pte")
        page_ptr = wp_ev["args"].get("page") if wp_ev else None
        vma = find_vma(vmas, real_addr)

        print(f"\n[Event #{idx}] {rec['kind']}")
        print(
            f"  Process    : {ev['comm']} (pid={ev['pid']}, tid={ev['tid']}, cpu={ev['cpu']}, time={ev['time']:.6f})"
        )
        if real_addr is not None:
            print(f"  Fault Addr : real_addr={hex(real_addr)}  page_addr={hex(page_addr)}")
        if orig_pte is not None:
            pfn = (orig_pte >> 12) & 0xFFFFFFFFFF
            print(f"  PTE / Page : orig_pte={hex(orig_pte)} (pfn={hex(pfn)})" + (f"  vmf->page={hex(page_ptr)}" if page_ptr is not None else ""))
        print(f"  Memory VMA : {format_vma_label(vma, a)}")

        user_frames = ev["user_frames"]
        if not user_frames and wp_ev is not None:
            user_frames = wp_ev["user_frames"]

        print("  User Stack :")
        if not user_frames:
            print("    <no user frames captured>")
        else:
            for depth, fr in enumerate(user_frames):
                loc = resolver.resolve(fr["dso"], fr["ip"])
                loc_str = f" [{loc}]" if loc else ""
                print(f"    #{depth:<2d} 0x{fr['ip']} {fr['sym']} ({fr['dso']}){loc_str}")

        if args.show_kernel_stack:
            print("  Kernel Stack:")
            for depth, fr in enumerate(ev["kernel_frames"]):
                print(f"    #{depth:<2d} 0x{fr['ip']} {fr['sym']} ({fr['dso']})")

    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
