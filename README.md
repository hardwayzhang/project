# Linux Fork 子进程修改父进程内存（COW）Perf 追踪工具

通过 `perf probe` 挂载内核 `do_wp_page(struct vm_fault *vmf)` 与 `wp_page_copy(struct vm_fault *vmf)` 参数探针，结合 `perf record -g`（Frame Pointer 调用栈展开）追踪 Linux 下 `fork()` 子进程对父进程继承内存的首次写修改（Copy-on-Write）地址、所属 VMA 区域及子进程用户态调用栈。

## 原理解析

1. `fork()` 后，父子进程共享私有可写内存页（全局变量 `.data`/`.bss`、堆 `[heap]`、私有匿名 `mmap` 等），页表项标记为只读（COW）。
2. 子进程首次向共享页写入时触发写保护缺页异常，进入内核 `do_wp_page(struct vm_fault *vmf)`；若该页仍被多进程共享，内核进一步进入 `wp_page_copy(struct vm_fault *vmf)` 执行页复制。
3. **参数提取与无 DWARF 兼容**：
   - `scripts/btf_offset.py` 读取 `/sys/kernel/btf/vmlinux`，自动解析当前运行内核的 `struct vm_fault` 与 `struct vm_area_struct` 成员偏移（`vma`、`address`、`real_address`、`orig_pte`、`page`、`vm_start`、`vm_end`、`vm_flags`），构造 `perf probe` 寄存器偏移参数（如 `real_addr=+0x20(%di):x64`），无需安装内核 DWARF debuginfo。
   - 若机器已安装内核 debuginfo，也可通过 `--symbolic` 使用符号参数语法（如 `vmf->real_address`）。
4. **区分真实共享页 COW 与零页写入**：
   - 在 `wp_page_copy` 入口，`vmf->page != 0` 表示真实的父进程共享页 COW 复制；`vmf->page == 0` 表示对共享零页（`empty_zero_page`）的首次写入。
   - 默认模式（`--probe-mode both`）同时采集 `do_wp_page` 与 `wp_page_copy` 并按 `(tid, addr)` 关联，默认过滤零页写入，只展示真实共享页 COW 复制；也支持 `--probe-mode wp_page_copy` 直接在内核侧 `--filter "page != 0"` 过滤，或 `--probe-mode do_wp_page` 仅采集 `do_wp_page`。
5. **子进程自启动同步**：
   - `scripts/trace_cow.sh` 使用 `perf record -D -1 --control=fifo:...` 进行确定性握手，等待 `perf` 完成目标进程 MMAP/COMM 合成并在内核使能探针后，再原子写入 `--ready-file` 通知子进程开始业务逻辑，避免短生命周期子进程漏采或竞态。
   - 目标程序需使用 `-fno-omit-frame-pointer`（建议搭配 `-g`）编译，以配合 `perf record -g` 准确还原用户态调用栈。

## 目录结构

- `scripts/btf_offset.py`：零依赖解析 `/sys/kernel/btf/vmlinux`，输出 `vm_fault` / `vm_area_struct` 字段字节偏移。
- `scripts/trace_cow.sh`：通用 `perf` 追踪脚本（自动定位可用 `perf`、注册参数探针、`perf record -g` 采集、ready 同步、退出时自动清理探针并生成报告）。
- `scripts/parse_cow_report.py`：解析 `perf script` 输出和 `/proc/<pid>/maps` 快照，区分真实 COW 与零页、映射 VMA 并通过 `addr2line` 还原源码文件与行号。
- `demo/cow_demo.c` & `Makefile`：C 验证程序（`-g -O0 -fno-omit-frame-pointer`），子进程通过 `posix_spawnp` 自启动 `trace_cow.sh` 追踪自身，覆盖全局 `.data`、堆、`mmap` 正向用例及只读访问、零页写入对照组。

## 环境要求

- Linux 内核启用 kprobes 与 BTF（`/sys/kernel/tracing/kprobe_events`、`/sys/kernel/btf/vmlinux`）
- `perf`（Ubuntu 下安装 `linux-tools-generic`；若自定义内核导致 `/usr/bin/perf` 包装脚本版本不匹配，`trace_cow.sh` 会自动回退到 `/usr/lib/linux-tools-*/perf`，也可通过 `PERF_BIN` 显式指定）
- `python3`、`gcc`、`binutils`（提供 `addr2line` / `readelf`）
- `root` 权限或免密 `sudo`（用于注册内核 `perf probe`）

## 快速开始

### 1. 编译并运行验证程序

```bash
make
./demo/cow_demo
```

`cow_demo` 中父进程会提前初始化 5 块独立页内存并打印地址，随后 `fork()` 出子进程；子进程自启动 `scripts/trace_cow.sh -p <child_pid> --ready-file ...`，等待探针就绪后依次执行：

- `child_read_only_parent_mem`：只读访问父进程内存（不触发 COW）
- `child_modify_global`：修改父进程全局变量（`.data`）
- `child_modify_heap`：修改父进程堆内存（`[heap]`）
- `child_modify_mmap`：修改父进程私有匿名 `mmap`
- `child_modify_zero_page`：首次写入映射为零页的 `mmap`（被识别为 `ZERO_PAGE` 并默认过滤）

### 2. 透传参数给 `trace_cow.sh`

```bash
# 查看被识别的零页事件（vmf->page=0x0）
./demo/cow_demo -- --include-zero-page

# 仅挂 wp_page_copy 探针并在内核层通过 --filter "page != 0" 过滤零页
./demo/cow_demo -- --probe-mode wp_page_copy

# 仅挂 do_wp_page 探针
./demo/cow_demo -- --probe-mode do_wp_page

# 同时打印内核调用栈
./demo/cow_demo -- --show-kernel-stack
```

### 3. 在自有 C/C++ 程序中集成

1. 编译目标程序时加上 `-fno-omit-frame-pointer`（建议保留 `-g` 以显示源码行号）。
2. 在 `fork()` 后的子进程中通过 `posix_spawnp`（避免再次常规 `fork` 影响页表）拉起 `scripts/trace_cow.sh -p <child_pid> --ready-file <path> --out-dir <dir>`。
3. 子进程等待 `<ready_file>` 出现后执行业务逻辑；子进程退出后 `perf record` 自动结束、清理探针并在 `<out_dir>/cow_report.txt` 生成报告。

## `trace_cow.sh` 参数说明

| 参数 | 说明 |
| --- | --- |
| `-p, --pid <pid>` | 必填，要追踪的子进程 PID |
| `--ready-file <path>` | 探针注册并启用后原子写入 `READY`，供子进程同步等待 |
| `--out-dir <dir>` | 产物目录（保存 `perf.data`、`perf_script.txt`、`maps.txt`、`cow_report.txt`） |
| `--probe-mode <mode>` | `both`（默认）、`wp_page_copy` 或 `do_wp_page` |
| `--include-zero-page` | 展示零页首次写入事件（默认过滤） |
| `--symbolic` | 使用符号参数探针语法（需安装内核 DWARF debuginfo） |
| `--show-kernel-stack` | 在报告中附加内核态调用栈 |
| `-q, --quiet` | 仅输出最终报告，隐藏状态日志 |

## 实测示例输出

```text
========================================================================
Fork Child COW Memory Modification Trace Report (perf -g)
========================================================================
Probe mode             : both
Raw probe samples      : 8
Classified events      : 4
  REAL_COW_COPY        : 3
  ZERO_PAGE (filtered) : 1
========================================================================

[Event #1] REAL_COW_COPY
  Process    : cow_demo (pid=4455, tid=4455, cpu=001, time=1575.755677)
  Fault Addr : real_addr=0x559598761080  page_addr=0x559598761000
  PTE / Page : orig_pte=0x8400000416094805 (pfn=0x416094)  vmf->page=0xffffea0010582500
  Memory VMA : /workspace/demo/cow_demo (rw-p 0x55959875f000-0x559598763000)
  User Stack :
    #0  0x55959875ce64 child_modify_global+0x4 (/workspace/demo/cow_demo) [/workspace/demo/cow_demo.c:38]
    #1  0x55959875ce06 child_run_workload+0x26 (/workspace/demo/cow_demo) [/workspace/demo/cow_demo.c:68]
    #2  0x55959875c89c main+0x5ac (/workspace/demo/cow_demo) [/workspace/demo/cow_demo.c:248]
    ...
```
