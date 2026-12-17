#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

typedef struct {
    int cycle;
    int worker_id;
    const char *role;
    const char *tag;
    long work_ms;
} worker_args_t;

typedef struct {
    pthread_t tid;
    worker_args_t args;
} tracked_thread_t;

static volatile sig_atomic_t g_stop = 0;

static void handle_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static void sleep_seconds(double seconds) {
    if (seconds <= 0.0) {
        return;
    }
    struct timespec req;
    req.tv_sec = (time_t)seconds;
    req.tv_nsec = (long)((seconds - (double)req.tv_sec) * 1e9);
    if (req.tv_nsec < 0) {
        req.tv_nsec = 0;
    } else if (req.tv_nsec >= 1000000000L) {
        req.tv_sec += 1;
        req.tv_nsec -= 1000000000L;
    }

    struct timespec rem;
    while (!g_stop && nanosleep(&req, &rem) == -1 && errno == EINTR) {
        req = rem;
    }
}

static void *audio_worker_thread(void *arg) {
    worker_args_t *w = (worker_args_t *)arg;
    printf("[pid=%d][%s] cycle=%d audio_worker#%d started\n",
           (int)getpid(), w->tag, w->cycle, w->worker_id);
    fflush(stdout);
    sleep_seconds((double)w->work_ms / 1000.0);
    return NULL;
}

static void *video_worker_thread(void *arg) {
    worker_args_t *w = (worker_args_t *)arg;
    printf("[pid=%d][%s] cycle=%d video_worker#%d started\n",
           (int)getpid(), w->tag, w->cycle, w->worker_id);
    fflush(stdout);
    sleep_seconds((double)w->work_ms / 1000.0);
    return NULL;
}

/* Keep spawn helpers non-inlined so frame-pointer call stacks stay distinct. */
__attribute__((noinline))
static int spawn_audio_worker(tracked_thread_t *slot, int cycle, int worker_id, const char *tag) {
    slot->args.cycle = cycle;
    slot->args.worker_id = worker_id;
    slot->args.role = "audio";
    slot->args.tag = tag;
    slot->args.work_ms = 120;
    int rc = pthread_create(&slot->tid, NULL, audio_worker_thread, &slot->args);
    if (rc != 0) {
        fprintf(stderr, "spawn_audio_worker: pthread_create failed: %s\n", strerror(rc));
        return -1;
    }
    return 0;
}

__attribute__((noinline))
static int spawn_video_worker(tracked_thread_t *slot, int cycle, int worker_id, const char *tag) {
    slot->args.cycle = cycle;
    slot->args.worker_id = worker_id;
    slot->args.role = "video";
    slot->args.tag = tag;
    slot->args.work_ms = 150;
    int rc = pthread_create(&slot->tid, NULL, video_worker_thread, &slot->args);
    if (rc != 0) {
        fprintf(stderr, "spawn_video_worker: pthread_create failed: %s\n", strerror(rc));
        return -1;
    }
    return 0;
}

__attribute__((noinline))
static int run_room_loop(const char *tag, double duration_sec, double interval_sec) {
    int max_cycles = (int)(duration_sec / interval_sec) + 2;
    if (max_cycles < 2) {
        max_cycles = 2;
    }
    size_t capacity = (size_t)max_cycles * 2;
    tracked_thread_t *threads = calloc(capacity, sizeof(tracked_thread_t));
    if (threads == NULL) {
        perror("calloc");
        return 1;
    }

    struct timespec start_ts;
    clock_gettime(CLOCK_MONOTONIC, &start_ts);

    size_t count = 0;
    int cycle = 0;

    printf("[pid=%d][%s] started (duration=%.2fs, interval=%.2fs)\n",
           (int)getpid(), tag, duration_sec, interval_sec);
    fflush(stdout);

    while (!g_stop) {
        struct timespec now_ts;
        clock_gettime(CLOCK_MONOTONIC, &now_ts);
        double elapsed = (double)(now_ts.tv_sec - start_ts.tv_sec) +
                         (double)(now_ts.tv_nsec - start_ts.tv_nsec) / 1e9;
        if (elapsed >= duration_sec) {
            break;
        }

        if (count + 2 > capacity) {
            size_t new_cap = capacity * 2;
            tracked_thread_t *grown = realloc(threads, new_cap * sizeof(tracked_thread_t));
            if (grown == NULL) {
                perror("realloc");
                break;
            }
            threads = grown;
            capacity = new_cap;
        }

        cycle += 1;
        if (spawn_audio_worker(&threads[count], cycle, (int)count + 1, tag) == 0) {
            count += 1;
        }
        if (spawn_video_worker(&threads[count], cycle, (int)count + 1, tag) == 0) {
            count += 1;
        }

        double remaining = duration_sec - elapsed;
        double sleep_for = interval_sec < remaining ? interval_sec : remaining;
        if (sleep_for > 0.0) {
            sleep_seconds(sleep_for);
        }
    }

    for (size_t i = 0; i < count; i++) {
        int rc = pthread_join(threads[i].tid, NULL);
        if (rc != 0) {
            fprintf(stderr, "pthread_join[%zu] failed: %s\n", i, strerror(rc));
        }
    }

    printf("[pid=%d][%s] joined %zu worker threads, exiting cleanly\n",
           (int)getpid(), tag, count);
    fflush(stdout);

    free(threads);
    return 0;
}

static void print_usage(const char *prog) {
    printf("Usage: %s [--tag NAME] [--duration SECONDS] [--interval SECONDS]\n", prog);
    printf("  --tag NAME         Tag printed in logs and visible in /proc/<pid>/cmdline (default: DIYRoom)\n");
    printf("  --duration SECONDS Total run duration in seconds (default: 6.0)\n");
    printf("  --interval SECONDS Interval between thread-creation cycles in seconds (default: 1.0)\n");
    printf("  -h, --help         Show this help message\n");
}

int main(int argc, char *argv[]) {
    const char *tag = "DIYRoom";
    double duration_sec = 6.0;
    double interval_sec = 1.0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--tag") == 0 && i + 1 < argc) {
            tag = argv[++i];
        } else if (strcmp(argv[i], "--duration") == 0 && i + 1 < argc) {
            duration_sec = strtod(argv[++i], NULL);
        } else if (strcmp(argv[i], "--interval") == 0 && i + 1 < argc) {
            interval_sec = strtod(argv[++i], NULL);
        } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            print_usage(argv[0]);
            return 0;
        } else {
            fprintf(stderr, "Unknown or incomplete argument: %s\n", argv[i]);
            print_usage(argv[0]);
            return 2;
        }
    }

    if (duration_sec <= 0.0 || interval_sec <= 0.0) {
        fprintf(stderr, "duration and interval must be positive numbers\n");
        return 2;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = handle_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);

    return run_room_loop(tag, duration_sec, interval_sec);
}
