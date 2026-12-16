#!/usr/bin/env python3
"""Resolve kernel struct field byte offsets from /sys/kernel/btf/vmlinux.

Used by trace_cow.sh to build `perf probe` kprobe fetch arguments for
`do_wp_page(struct vm_fault *vmf)` and `wp_page_copy(struct vm_fault *vmf)`
without requiring kernel DWARF debuginfo packages.
"""

import argparse
import json
import platform
import struct
import sys

BTF_MAGIC = 0xEB9F

# BTF type kinds
BTF_KIND_INT = 1
BTF_KIND_PTR = 2
BTF_KIND_ARRAY = 3
BTF_KIND_STRUCT = 4
BTF_KIND_UNION = 5
BTF_KIND_ENUM = 6
BTF_KIND_FWD = 7
BTF_KIND_TYPEDEF = 8
BTF_KIND_VOLATILE = 9
BTF_KIND_CONST = 10
BTF_KIND_RESTRICT = 11
BTF_KIND_FUNC = 12
BTF_KIND_FUNC_PROTO = 13
BTF_KIND_VAR = 14
BTF_KIND_DATASEC = 15
BTF_KIND_FLOAT = 16
BTF_KIND_DECL_TAG = 17
BTF_KIND_TYPE_TAG = 18
BTF_KIND_ENUM64 = 19

MODIFIER_KINDS = {
    BTF_KIND_TYPEDEF,
    BTF_KIND_VOLATILE,
    BTF_KIND_CONST,
    BTF_KIND_RESTRICT,
    BTF_KIND_TYPE_TAG,
}


def arg1_register():
    arch = platform.machine()
    if arch in ("x86_64", "amd64"):
        return "%di"
    if arch in ("aarch64", "arm64"):
        return "%x0"
    if arch == "riscv64":
        return "%a0"
    raise RuntimeError(f"Unsupported architecture for kprobe arg1 register: {arch}")


def parse_btf(btf_path):
    with open(btf_path, "rb") as f:
        data = f.read()

    if len(data) < 24:
        raise RuntimeError(f"BTF file too small: {btf_path}")

    magic_le = struct.unpack_from("<H", data, 0)[0]
    if magic_le == BTF_MAGIC:
        endian = "<"
    elif struct.unpack_from(">H", data, 0)[0] == BTF_MAGIC:
        endian = ">"
    else:
        raise RuntimeError(f"Invalid BTF magic in {btf_path}: {hex(magic_le)}")

    _, version, _flags, hdr_len, type_off, type_len, str_off, str_len = (
        struct.unpack_from(f"{endian}HBBIIIII", data, 0)
    )
    if version != 1:
        raise RuntimeError(f"Unsupported BTF version: {version}")

    strs = data[hdr_len + str_off : hdr_len + str_off + str_len]

    def get_str(off):
        if off == 0 or off >= len(strs):
            return ""
        end = strs.find(b"\x00", off)
        if end == -1:
            end = len(strs)
        return strs[off:end].decode("utf-8", "replace")

    types_buf = data[hdr_len + type_off : hdr_len + type_off + type_len]
    pos = 0
    tid = 1
    types = {}

    while pos < len(types_buf):
        name_off, info, size_type = struct.unpack_from(f"{endian}III", types_buf, pos)
        pos += 12
        kind = (info >> 24) & 0x1F
        vlen = info & 0xFFFF
        kflag = (info >> 31) & 1
        name = get_str(name_off)
        extra = None

        if kind == BTF_KIND_INT:
            pos += 4
        elif kind == BTF_KIND_ARRAY:
            pos += 12
        elif kind in (BTF_KIND_STRUCT, BTF_KIND_UNION):
            members = []
            for _ in range(vlen):
                m_name, m_type, m_off = struct.unpack_from(f"{endian}III", types_buf, pos)
                pos += 12
                bit_off = (m_off & 0xFFFFFF) if kflag else m_off
                members.append((get_str(m_name), m_type, bit_off))
            extra = members
        elif kind == BTF_KIND_ENUM:
            pos += vlen * 8
        elif kind == BTF_KIND_FUNC_PROTO:
            params = []
            for _ in range(vlen):
                p_name, p_type = struct.unpack_from(f"{endian}II", types_buf, pos)
                pos += 8
                params.append((get_str(p_name), p_type))
            extra = params
        elif kind == BTF_KIND_VAR:
            pos += 4
        elif kind == BTF_KIND_DATASEC:
            pos += vlen * 12
        elif kind == BTF_KIND_DECL_TAG:
            pos += 4
        elif kind == BTF_KIND_ENUM64:
            pos += vlen * 12
        elif kind in (
            BTF_KIND_PTR,
            BTF_KIND_FWD,
            BTF_KIND_TYPEDEF,
            BTF_KIND_VOLATILE,
            BTF_KIND_CONST,
            BTF_KIND_RESTRICT,
            BTF_KIND_FUNC,
            BTF_KIND_FLOAT,
            BTF_KIND_TYPE_TAG,
        ):
            pass
        else:
            raise RuntimeError(f"Unknown BTF kind {kind} at type_id={tid}")

        types[tid] = (kind, name, size_type, extra)
        tid += 1

    return types


def unwrap_modifiers(types, tid):
    seen = set()
    while tid and tid in types and tid not in seen:
        seen.add(tid)
        kind, _name, size_type, _extra = types[tid]
        if kind in MODIFIER_KINDS:
            tid = size_type
        else:
            break
    return tid


def flatten_struct_fields(types, struct_tid, base_bit=0, out=None):
    if out is None:
        out = {}
    kind, _name, _st, members = types[struct_tid]
    if kind not in (BTF_KIND_STRUCT, BTF_KIND_UNION) or not members:
        return out

    for m_name, m_type, bit_off in members:
        abs_bit = base_bit + bit_off
        u_type = unwrap_modifiers(types, m_type)
        u_kind = types[u_type][0] if u_type in types else 0
        if not m_name and u_kind in (BTF_KIND_STRUCT, BTF_KIND_UNION):
            flatten_struct_fields(types, u_type, abs_bit, out)
        elif m_name and m_name not in out:
            if abs_bit % 8 == 0:
                out[m_name] = abs_bit // 8
    return out


def find_struct(types, struct_name):
    for tid, (kind, name, _st, _extra) in types.items():
        if kind == BTF_KIND_STRUCT and name == struct_name:
            return tid
    raise RuntimeError(f"struct {struct_name} not found in BTF")


def resolve_offsets(btf_path):
    types = parse_btf(btf_path)
    vmf_fields = flatten_struct_fields(types, find_struct(types, "vm_fault"))
    vma_fields = flatten_struct_fields(types, find_struct(types, "vm_area_struct"))

    required_vmf = ("vma", "address", "orig_pte", "page")
    for field in required_vmf:
        if field not in vmf_fields:
            raise RuntimeError(f"Field vm_fault.{field} not found in BTF")

    required_vma = ("vm_start", "vm_end")
    for field in required_vma:
        if field not in vma_fields:
            raise RuntimeError(f"Field vm_area_struct.{field} not found in BTF")

    # real_address was added in Linux 5.10+; fall back to address on older kernels.
    real_addr_off = vmf_fields.get("real_address", vmf_fields["address"])
    vm_flags_off = vma_fields.get("vm_flags", vma_fields.get("__vm_flags"))

    result = {
        "ARG1_REG": arg1_register(),
        "VMF_VMA": hex(vmf_fields["vma"]),
        "VMF_ADDR": hex(vmf_fields["address"]),
        "VMF_REAL_ADDR": hex(real_addr_off),
        "VMF_ORIG_PTE": hex(vmf_fields["orig_pte"]),
        "VMF_PAGE": hex(vmf_fields["page"]),
        "VMA_START": hex(vma_fields["vm_start"]),
        "VMA_END": hex(vma_fields["vm_end"]),
    }
    if "flags" in vmf_fields:
        result["VMF_FLAGS"] = hex(vmf_fields["flags"])
    if vm_flags_off is not None:
        result["VMA_FLAGS"] = hex(vm_flags_off)

    return result


def main():
    parser = argparse.ArgumentParser(
        description="Resolve vm_fault and vm_area_struct offsets from kernel BTF."
    )
    parser.add_argument(
        "--btf",
        default="/sys/kernel/btf/vmlinux",
        help="Path to vmlinux BTF file (default: /sys/kernel/btf/vmlinux)",
    )
    parser.add_argument(
        "--format",
        choices=("shell", "json"),
        default="shell",
        help="Output format (default: shell)",
    )
    args = parser.parse_args()

    try:
        offsets = resolve_offsets(args.btf)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.format == "json":
        print(json.dumps(offsets, indent=2))
    else:
        for k, v in offsets.items():
            print(f"{k}='{v}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
