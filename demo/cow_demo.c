#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <libgen.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

/* Page-aligned global buffer in .data so parent & child share a dedicated COW page. */
__attribute__((aligned(4096)))
static volatile unsigned char g_parent_global_buf[8192] = { 'G' };

static volatile unsigned char g_sink = 0;

static void write_str(const char *s) {
    ssize_t unused = write(STDOUT_FILENO, s, strlen(s));
    (void)unused;
}

__attribute__((noinline))
static unsigned char child_read_only_parent_mem(const volatile unsigned char *readonly_buf) {
    /* Reading a COW page must NOT trigger do_wp_page / wp_page_copy. */
    volatile unsigned char val = (unsigned char)(readonly_buf[0] + readonly_buf[128]);
    return val;
}

__attribute__((noinline))
static void child_modify_global(void) {
    /* Modifies parent-inherited .data page at offset +0x80. */
    g_parent_global_buf[0x80] = 'X';
}

__attribute__((noinline))
static void child_modify_heap(volatile unsigned char *heap_buf) {
    /* Modifies parent-inherited heap page at offset +0x100. */
    heap_buf[0x100] = 'Y';
}

__attribute__((noinline))
static void child_modify_mmap(volatile unsigned char *mmap_buf) {
    /* Modifies parent-inherited private anonymous mmap page at offset +0x200. */
    mmap_buf[0x200] = 'Z';
}

__attribute__((noinline))
static void child_modify_zero_page(volatile unsigned char *zero_buf) {
    /* Writes to a page previously mapped to the shared zero page (vmf->page == NULL). */
    zero_buf[0x40] = '0';
}

__attribute__((noinline))
static void child_run_workload(
    const volatile unsigned char *readonly_buf,
    volatile unsigned char *heap_buf,
    volatile unsigned char *mmap_buf,
    volatile unsigned char *zero_buf
) {
    child_read_only_parent_mem(readonly_buf);
    child_modify_global();
    child_modify_heap(heap_buf);
    child_modify_mmap(mmap_buf);
    child_modify_zero_page(zero_buf);
}

static int wait_for_ready_file(const char *ready_file, pid_t tracer_pid, int timeout_ms) {
    int elapsed = 0;
    while (elapsed < timeout_ms) {
        if (access(ready_file, F_OK) == 0) {
            return 0;
        }
        if (tracer_pid > 0) {
            int st = 0;
            pid_t w = waitpid(tracer_pid, &st, WNOHANG);
            if (w == tracer_pid) {
                return -2;
            }
        }
        usleep(20000);
        elapsed += 20;
    }
    return -1;
}

static pid_t spawn_tracer_from_child(
    const char *script_path,
    pid_t child_pid,
    const char *ready_file,
    const char *out_dir,
    int extra_argc,
    char **extra_argv
) {
    char pid_str[32];
    snprintf(pid_str, sizeof(pid_str), "%d", (int)child_pid);

    int use_sudo = (geteuid() != 0);
    int max_args = 16 + extra_argc;
    char **argv = calloc((size_t)max_args, sizeof(char *));
    if (!argv) {
        return -1;
    }

    int idx = 0;
    if (use_sudo) {
        argv[idx++] = "sudo";
        argv[idx++] = "-n";
    }
    argv[idx++] = (char *)script_path;
    argv[idx++] = "-p";
    argv[idx++] = pid_str;
    argv[idx++] = "--ready-file";
    argv[idx++] = (char *)ready_file;
    argv[idx++] = "--out-dir";
    argv[idx++] = (char *)out_dir;
    for (int i = 0; i < extra_argc; i++) {
        argv[idx++] = extra_argv[i];
    }
    argv[idx] = NULL;

    pid_t tracer_pid = -1;
    int rc = posix_spawnp(&tracer_pid, argv[0], NULL, NULL, argv, environ);
    free(argv);
    if (rc != 0) {
        errno = rc;
        return -1;
    }
    return tracer_pid;
}

static int canonicalize_executable(const char *candidate, char *out, size_t out_sz) {
    char resolved[PATH_MAX];
    if (!realpath(candidate, resolved)) {
        return -1;
    }
    if (access(resolved, X_OK) != 0) {
        return -1;
    }
    int n = snprintf(out, out_sz, "%s", resolved);
    return (n > 0 && (size_t)n < out_sz) ? 0 : -1;
}

static int resolve_script_path(const char *explicit_path, char *out, size_t out_sz) {
    if (explicit_path && explicit_path[0] != '\0') {
        return canonicalize_executable(explicit_path, out, out_sz);
    }

    char exe_buf[PATH_MAX];
    ssize_t len = readlink("/proc/self/exe", exe_buf, sizeof(exe_buf) - 1);
    if (len > 0) {
        exe_buf[len] = '\0';
        char *dir = dirname(exe_buf);
        const char *candidates[] = {
            "%s/../scripts/trace_cow.sh",
            "%s/scripts/trace_cow.sh",
        };
        for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); i++) {
            char cand[PATH_MAX];
            int n = snprintf(cand, sizeof(cand), candidates[i], dir);
            if (n > 0 && (size_t)n < sizeof(cand) &&
                canonicalize_executable(cand, out, out_sz) == 0) {
                return 0;
            }
        }
    }

    if (canonicalize_executable("./scripts/trace_cow.sh", out, out_sz) == 0) {
        return 0;
    }

    return -1;
}

int main(int argc, char **argv) {
    const char *explicit_script = NULL;
    const char *out_dir = "/tmp/cow_demo_trace";
    int extra_start = argc;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--script") == 0 && i + 1 < argc) {
            explicit_script = argv[++i];
        } else if (strcmp(argv[i], "--out-dir") == 0 && i + 1 < argc) {
            out_dir = argv[++i];
        } else if (strcmp(argv[i], "--") == 0) {
            extra_start = i + 1;
            break;
        }
    }

    char script_path[PATH_MAX];
    if (resolve_script_path(explicit_script, script_path, sizeof(script_path)) != 0) {
        fprintf(stderr,
                "[parent] ERROR: Cannot find executable trace_cow.sh (checked cwd and relative to binary).\n"
                "         Pass --script /path/to/scripts/trace_cow.sh explicitly.\n");
        return 1;
    }

    if (geteuid() != 0 && system("sudo -n true >/dev/null 2>&1") != 0) {
        fprintf(stderr,
                "[parent] ERROR: Running as uid=%d without cached/passwordless sudo.\n"
                "         Registering do_wp_page kprobes requires root privileges.\n"
                "         Please run: sudo %s   (or run 'sudo -v' first).\n",
                (int)geteuid(), argv[0]);
        return 1;
    }

    int extra_argc = (extra_start < argc) ? (argc - extra_start) : 0;
    char **extra_argv = (extra_argc > 0) ? &argv[extra_start] : NULL;

    /* 1. Parent initializes global buffer (.data). */
    for (size_t i = 0; i < sizeof(g_parent_global_buf); i++) {
        g_parent_global_buf[i] = 'G';
    }

    /* 2. Parent allocates & initializes page-aligned heap buffer ([heap]). */
    void *heap_raw = NULL;
    if (posix_memalign(&heap_raw, 4096, 8192) != 0 || !heap_raw) {
        perror("posix_memalign");
        return 1;
    }
    memset(heap_raw, 'H', 8192);
    volatile unsigned char *heap_buf = (volatile unsigned char *)heap_raw;

    /* 3. Parent allocates & initializes private anonymous mmap buffer. */
    void *mmap_raw = mmap(NULL, 8192, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mmap_raw == MAP_FAILED) {
        perror("mmap");
        return 1;
    }
    memset(mmap_raw, 'M', 8192);
    volatile unsigned char *mmap_buf = (volatile unsigned char *)mmap_raw;

    /* 4. Control buffer: parent writes, child only reads (no COW expected). */
    void *ro_raw = mmap(NULL, 4096, PROT_READ | PROT_WRITE,
                        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (ro_raw == MAP_FAILED) {
        perror("mmap readonly");
        return 1;
    }
    memset(ro_raw, 'R', 4096);
    volatile unsigned char *readonly_buf = (volatile unsigned char *)ro_raw;

    /* 5. Control buffer: parent only reads so PTE points to shared zero page. */
    void *zero_raw = mmap(NULL, 4096, PROT_READ | PROT_WRITE,
                          MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (zero_raw == MAP_FAILED) {
        perror("mmap zero");
        return 1;
    }
    volatile unsigned char *zero_buf = (volatile unsigned char *)zero_raw;
    g_sink = zero_buf[0];

    char ready_file[256];
    snprintf(ready_file, sizeof(ready_file), "%s/ready.%d", out_dir, (int)getpid());
    mkdir(out_dir, 0755);
    unlink(ready_file);

    printf("[parent pid=%d] Prepared memory regions before fork:\n", (int)getpid());
    printf("  global_buf   (expected write @ +0x80) : %p  (target=%p)\n",
           (const void *)g_parent_global_buf, (const void *)&g_parent_global_buf[0x80]);
    printf("  heap_buf     (expected write @ +0x100): %p  (target=%p)\n",
           (const void *)heap_buf, (const void *)&heap_buf[0x100]);
    printf("  mmap_buf     (expected write @ +0x200): %p  (target=%p)\n",
           (const void *)mmap_buf, (const void *)&mmap_buf[0x200]);
    printf("  readonly_buf (child read-only control): %p\n",
           (const void *)readonly_buf);
    printf("  zero_buf     (zero-page write @ +0x40): %p  (target=%p)\n",
           (const void *)zero_buf, (const void *)&zero_buf[0x40]);
    fflush(stdout);

    int pipefd[2];
    if (pipe(pipefd) != 0) {
        perror("pipe");
        return 1;
    }

    pid_t pid = fork();
    if (pid < 0) {
        perror("fork");
        return 1;
    }

    if (pid == 0) {
        close(pipefd[0]);
        pid_t child_pid = getpid();

        /* Child self-launches the perf script targeting its own PID. */
        pid_t tracer_pid = spawn_tracer_from_child(
            script_path, child_pid, ready_file, out_dir, extra_argc, extra_argv
        );
        ssize_t w = write(pipefd[1], &tracer_pid, sizeof(tracer_pid));
        (void)w;
        close(pipefd[1]);

        if (tracer_pid < 0) {
            write_str("[child] Failed to spawn trace_cow.sh\n");
            _exit(2);
        }

        int wait_rc = wait_for_ready_file(ready_file, tracer_pid, 60000);
        if (wait_rc == -2) {
            write_str("[child] Perf tracer exited before signaling ready\n");
            _exit(3);
        } else if (wait_rc != 0) {
            write_str("[child] Timed out waiting for perf tracer ready signal\n");
            _exit(3);
        }

        /* Execute child workload that modifies parent-inherited memory. */
        child_run_workload(readonly_buf, heap_buf, mmap_buf, zero_buf);

        _exit(0);
    }

    close(pipefd[1]);
    pid_t tracer_pid = -1;
    ssize_t r = read(pipefd[0], &tracer_pid, sizeof(tracer_pid));
    (void)r;
    close(pipefd[0]);

    int status = 0;
    if (waitpid(pid, &status, 0) < 0) {
        perror("waitpid");
        return 1;
    }
    printf("[parent] Child pid=%d exited (status=%d); waiting for tracer pid=%d...\n",
           (int)pid, WIFEXITED(status) ? WEXITSTATUS(status) : -1, (int)tracer_pid);
    fflush(stdout);

    /* Wait until the tracer script finishes generating the report. */
    if (tracer_pid > 0) {
        for (int i = 0; i < 300; i++) {
            if (kill(tracer_pid, 0) != 0 && errno == ESRCH) {
                break;
            }
            usleep(50000);
        }
    }

    /* Verify parent's own memory was NOT corrupted by child's COW writes. */
    printf("[parent] Post-child parent memory check: global[0x80]='%c' heap[0x100]='%c' mmap[0x200]='%c'\n",
           g_parent_global_buf[0x80], heap_buf[0x100], mmap_buf[0x200]);

    free(heap_raw);
    munmap(mmap_raw, 8192);
    munmap(ro_raw, 4096);
    munmap(zero_raw, 4096);
    return (WIFEXITED(status) && WEXITSTATUS(status) == 0) ? 0 : 1;
}
