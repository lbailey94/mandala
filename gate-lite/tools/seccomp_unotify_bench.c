/*
 * seccomp_unotify_bench.c - Compiled C seccomp-unotify supervisor & microbench
 *
 * Supports:
 *   1. --mode pre-bwrap   : installs SECCOMP_FILTER_FLAG_NEW_LISTENER before execv(runner)
 *   2. --mode post-bwrap  : passes inherited socketpair fd into bwrap; inner shim installs
 *                           SECCOMP_FILTER_FLAG_NEW_LISTENER before execv(target)
 *   3. --mode micro       : 1000x raw openat() loop in C (no bwrap/Python startup)
 *   4. --inner-shim <fd> <prog> [args...] : in-sandbox shim for post-bwrap mode
 *
 * Build:
 *   gcc -O2 -Wall -Wextra -o /tmp/seccomp_unotify_bench gate-lite/tools/seccomp_unotify_bench.c -lpthread
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <poll.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef SECCOMP_FILTER_FLAG_NEW_LISTENER
#define SECCOMP_FILTER_FLAG_NEW_LISTENER (1UL << 3)
#endif
#ifndef SECCOMP_USER_NOTIF_FLAG_CONTINUE
#define SECCOMP_USER_NOTIF_FLAG_CONTINUE (1UL << 0)
#endif
#ifndef SECCOMP_ADDFD_FLAG_SEND
#define SECCOMP_ADDFD_FLAG_SEND (1UL << 1)
#endif
#ifndef SYS_openat2
#define SYS_openat2 437
#endif

typedef enum {
    MODE_PRE_BWRAP = 0,
    MODE_POST_BWRAP = 1,
    MODE_MICRO = 2
} bench_mode_t;

typedef enum {
    REPLY_NONE = 0,
    REPLY_CONTINUE = 1,
    REPLY_ADDFD = 2
} reply_mode_t;

typedef struct {
    int listener_fd;
    reply_mode_t reply_mode;
    const char *host_workspace;
    const char *mount_prefix;

    uint64_t notif_count;
    uint64_t addfd_count;
    uint64_t continue_count;
    uint64_t id_invalid_count;

    uint64_t vm_readv_ok;
    uint64_t vm_readv_eperm;
    uint64_t vm_readv_other_err;
    uint64_t proc_mem_ok;
    uint64_t proc_mem_eperm;
    uint64_t proc_mem_other_err;

    double *per_notif_us;
    size_t per_notif_cap;
    size_t per_notif_len;

    char **ws_relpaths;
    size_t ws_relpaths_len;
    size_t ws_relpaths_cap;

    int fatal_errno;
    char error_msg[256];
} supervisor_ctx_t;

static inline uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int cmp_double(const void *a, const void *b) {
    double da = *(const double *)a;
    double db = *(const double *)b;
    return (da > db) - (da < db);
}

static double percentile_sorted(const double *sorted, size_t n, double pct) {
    if (n == 0) return 0.0;
    if (n == 1) return sorted[0];
    double idx = (double)(n - 1) * (pct / 100.0);
    size_t lo = (size_t)idx;
    size_t hi = lo + 1 < n ? lo + 1 : n - 1;
    double frac = idx - (double)lo;
    return sorted[lo] + (sorted[hi] - sorted[lo]) * frac;
}

static int install_openat_unotify(void) {
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return -errno;
    }
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_openat, 1, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_openat2, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_USER_NOTIF),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };
    long fd = syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_NEW_LISTENER, &prog);
    if (fd < 0) {
        return -errno;
    }
    return (int)fd;
}

static int send_fd_scm(int sockfd, int fd_to_send) {
    char buf[2] = {'O', 'K'};
    struct iovec iov = {.iov_base = buf, .iov_len = sizeof(buf)};
    union {
        char buf[CMSG_SPACE(sizeof(int))];
        struct cmsghdr align;
    } u;
    memset(&u, 0, sizeof(u));
    struct msghdr msg = {0};
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = u.buf;
    msg.msg_controllen = sizeof(u.buf);

    struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg);
    cmsg->cmsg_level = SOL_SOCKET;
    cmsg->cmsg_type = SCM_RIGHTS;
    cmsg->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(cmsg), &fd_to_send, sizeof(int));

    if (sendmsg(sockfd, &msg, 0) < 0) {
        return -errno;
    }
    return 0;
}

static int recv_fd_scm(int sockfd, int *out_fd) {
    char buf[64];
    struct iovec iov = {.iov_base = buf, .iov_len = sizeof(buf)};
    union {
        char buf[CMSG_SPACE(sizeof(int))];
        struct cmsghdr align;
    } u;
    memset(&u, 0, sizeof(u));
    struct msghdr msg = {0};
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = u.buf;
    msg.msg_controllen = sizeof(u.buf);

    ssize_t n = recvmsg(sockfd, &msg, 0);
    if (n <= 0) {
        return n == 0 ? -EPIPE : -errno;
    }
    for (struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg); cmsg != NULL; cmsg = CMSG_NXTHDR(&msg, cmsg)) {
        if (cmsg->cmsg_level == SOL_SOCKET && cmsg->cmsg_type == SCM_RIGHTS &&
            cmsg->cmsg_len >= CMSG_LEN(sizeof(int))) {
            int fd = -1;
            memcpy(&fd, CMSG_DATA(cmsg), sizeof(int));
            *out_fd = fd;
            return 0;
        }
    }
    return -EPROTO;
}

static void record_relpath(supervisor_ctx_t *ctx, const char *rel) {
    for (size_t i = 0; i < ctx->ws_relpaths_len; i++) {
        if (strcmp(ctx->ws_relpaths[i], rel) == 0) {
            return;
        }
    }
    if (ctx->ws_relpaths_len == ctx->ws_relpaths_cap) {
        size_t new_cap = ctx->ws_relpaths_cap ? ctx->ws_relpaths_cap * 2 : 16;
        char **p = realloc(ctx->ws_relpaths, new_cap * sizeof(char *));
        if (!p) return;
        ctx->ws_relpaths = p;
        ctx->ws_relpaths_cap = new_cap;
    }
    ctx->ws_relpaths[ctx->ws_relpaths_len++] = strdup(rel);
}

static void record_notif_us(supervisor_ctx_t *ctx, double us) {
    if (ctx->per_notif_len == ctx->per_notif_cap) {
        size_t new_cap = ctx->per_notif_cap ? ctx->per_notif_cap * 2 : 256;
        double *p = realloc(ctx->per_notif_us, new_cap * sizeof(double));
        if (!p) return;
        ctx->per_notif_us = p;
        ctx->per_notif_cap = new_cap;
    }
    ctx->per_notif_us[ctx->per_notif_len++] = us;
}

static int read_child_cstr(supervisor_ctx_t *ctx, pid_t pid, uint64_t addr, char *out, size_t out_sz) {
    if (addr == 0 || out_sz == 0) return -EINVAL;
    struct iovec local = {.iov_base = out, .iov_len = out_sz - 1};
    struct iovec remote = {.iov_base = (void *)(uintptr_t)addr, .iov_len = out_sz - 1};
    ssize_t n = process_vm_readv(pid, &local, 1, &remote, 1, 0);
    if (n > 0) {
        out[n] = '\0';
        ctx->vm_readv_ok++;
        return 0;
    }
    int err = errno;
    if (err == EFAULT && out_sz > 256) {
        local.iov_len = 255;
        remote.iov_len = 255;
        n = process_vm_readv(pid, &local, 1, &remote, 1, 0);
        if (n > 0) {
            out[n] = '\0';
            ctx->vm_readv_ok++;
            return 0;
        }
        err = errno;
    }
    if (err == EPERM) {
        ctx->vm_readv_eperm++;
    } else {
        ctx->vm_readv_other_err++;
    }

    char mem_path[64];
    snprintf(mem_path, sizeof(mem_path), "/proc/%d/mem", (int)pid);
    int mfd = open(mem_path, O_RDONLY | O_CLOEXEC);
    if (mfd >= 0) {
        ssize_t pn = pread(mfd, out, out_sz - 1, (off_t)addr);
        int perr = errno;
        close(mfd);
        if (pn > 0) {
            out[pn] = '\0';
            ctx->proc_mem_ok++;
            return 0;
        }
        if (perr == EPERM) ctx->proc_mem_eperm++;
        else ctx->proc_mem_other_err++;
        return -perr;
    }
    if (errno == EPERM) ctx->proc_mem_eperm++;
    else ctx->proc_mem_other_err++;
    return -errno;
}

static int normalize_relpath(const char *rel, char *out, size_t out_sz) {
    while (*rel == '/') rel++;
    if (*rel == '\0' || strcmp(rel, ".") == 0) return -1;
    if (strncmp(rel, "../", 3) == 0 || strcmp(rel, "..") == 0 || strstr(rel, "/../") != NULL) {
        return -1;
    }
    size_t len = strlen(rel);
    if (len >= out_sz) return -1;
    memcpy(out, rel, len + 1);
    return 0;
}

static void *supervisor_thread(void *arg) {
    supervisor_ctx_t *ctx = (supervisor_ctx_t *)arg;
    struct pollfd pfd = {.fd = ctx->listener_fd, .events = POLLIN, .revents = 0};

    char prefix[256];
    snprintf(prefix, sizeof(prefix), "%s/", ctx->mount_prefix ? ctx->mount_prefix : "/workspace");
    size_t prefix_len = strlen(prefix);

    char ws_real[PATH_MAX];
    int has_ws = 0;
    if (ctx->host_workspace && realpath(ctx->host_workspace, ws_real) != NULL) {
        has_ws = 1;
    }
    size_t ws_real_len = has_ws ? strlen(ws_real) : 0;

    struct seccomp_notif req;
    struct seccomp_notif_resp resp;
    struct seccomp_notif_addfd addfd;
    char path_buf[1024];
    char rel_buf[1024];

    for (;;) {
        int prc = poll(&pfd, 1, 50);
        if (prc < 0) {
            if (errno == EINTR) continue;
            ctx->fatal_errno = errno;
            snprintf(ctx->error_msg, sizeof(ctx->error_msg), "poll: %s", strerror(errno));
            break;
        }
        if (prc == 0) continue;
        if ((pfd.revents & POLLHUP) && !(pfd.revents & POLLIN)) {
            break;
        }

        uint64_t t0 = now_ns();
        memset(&req, 0, sizeof(req));
        if (ioctl(ctx->listener_fd, SECCOMP_IOCTL_NOTIF_RECV, &req) < 0) {
            if (errno == ENOENT || errno == EAGAIN || errno == EINTR) continue;
            if (errno == EBADF || errno == ENODEV) break;
            ctx->fatal_errno = errno;
            snprintf(ctx->error_msg, sizeof(ctx->error_msg), "NOTIF_RECV: %s", strerror(errno));
            break;
        }

        uint64_t path_ptr = req.data.args[1];
        uint64_t flags = (req.data.nr == SYS_openat) ? req.data.args[2] : 0;
        int got_path = (read_child_cstr(ctx, (pid_t)req.pid, path_ptr, path_buf, sizeof(path_buf)) == 0);

        uint64_t check_id = req.id;
        if (ioctl(ctx->listener_fd, SECCOMP_IOCTL_NOTIF_ID_VALID, &check_id) < 0) {
            if (errno == ENOENT) {
                ctx->id_invalid_count++;
                continue;
            }
        }

        ctx->notif_count++;
        int is_write_only = (flags & O_WRONLY) != 0;
        int injected = 0;

        if (got_path && strncmp(path_buf, prefix, prefix_len) == 0 && !is_write_only) {
            if (normalize_relpath(path_buf + prefix_len, rel_buf, sizeof(rel_buf)) == 0) {
                record_relpath(ctx, rel_buf);
                if (ctx->reply_mode == REPLY_ADDFD && has_ws) {
                    char candidate[PATH_MAX];
                    char cand_real[PATH_MAX];
                    if (snprintf(candidate, sizeof(candidate), "%s/%s", ws_real, rel_buf) < (int)sizeof(candidate) &&
                        realpath(candidate, cand_real) != NULL) {
                        if (strncmp(cand_real, ws_real, ws_real_len) == 0 && cand_real[ws_real_len] == '/') {
                            struct stat st;
                            if (stat(cand_real, &st) == 0 && S_ISREG(st.st_mode)) {
                                int srcfd = open(cand_real, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
                                if (srcfd >= 0) {
                                    memset(&addfd, 0, sizeof(addfd));
                                    addfd.id = req.id;
                                    addfd.flags = SECCOMP_ADDFD_FLAG_SEND;
                                    addfd.srcfd = (uint32_t)srcfd;
                                    addfd.newfd = 0;
                                    addfd.newfd_flags = O_CLOEXEC;
                                    if (ioctl(ctx->listener_fd, SECCOMP_IOCTL_NOTIF_ADDFD, &addfd) >= 0) {
                                        injected = 1;
                                        ctx->addfd_count++;
                                    }
                                    close(srcfd);
                                }
                            }
                        }
                    }
                }
            }
        }

        if (!injected) {
            memset(&resp, 0, sizeof(resp));
            resp.id = req.id;
            resp.val = 0;
            resp.error = 0;
            resp.flags = SECCOMP_USER_NOTIF_FLAG_CONTINUE;
            if (ioctl(ctx->listener_fd, SECCOMP_IOCTL_NOTIF_SEND, &resp) < 0) {
                if (errno == ENOENT) {
                    ctx->id_invalid_count++;
                    continue;
                }
                ctx->fatal_errno = errno;
                snprintf(ctx->error_msg, sizeof(ctx->error_msg), "NOTIF_SEND: %s", strerror(errno));
                break;
            }
            ctx->continue_count++;
        }

        record_notif_us(ctx, (double)(now_ns() - t0) / 1000.0);
    }
    return NULL;
}

static int run_inner_shim(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "inner-shim usage: --inner-shim <sockfd> <prog> [args...]\n");
        return 64;
    }
    int sockfd = atoi(argv[2]);
    char **prog_argv = &argv[3];

    int lfd = install_openat_unotify();
    if (lfd < 0) {
        fprintf(stderr, "inner-shim install_openat_unotify failed: %s\n", strerror(-lfd));
        return 126;
    }
    int rc = send_fd_scm(sockfd, lfd);
    close(lfd);
    if (rc < 0) {
        fprintf(stderr, "inner-shim send_fd_scm failed: %s\n", strerror(-rc));
        return 126;
    }
    char go[16];
    ssize_t rn = recv(sockfd, go, sizeof(go), 0);
    close(sockfd);
    if (rn <= 0) {
        return 126;
    }
    execvp(prog_argv[0], prog_argv);
    fprintf(stderr, "inner-shim execvp(%s) failed: %s\n", prog_argv[0], strerror(errno));
    return 127;
}

static char *replace_substr(const char *haystack, const char *needle, const char *repl) {
    const char *pos = strstr(haystack, needle);
    if (!pos) return strdup(haystack);
    size_t hlen = strlen(haystack);
    size_t nlen = strlen(needle);
    size_t rlen = strlen(repl);
    char *out = malloc(hlen - nlen + rlen + 1);
    if (!out) return NULL;
    size_t pre = (size_t)(pos - haystack);
    memcpy(out, haystack, pre);
    memcpy(out + pre, repl, rlen);
    memcpy(out + pre + rlen, pos + nlen, hlen - pre - nlen + 1);
    return out;
}

static int run_single_iter(
    bench_mode_t mode,
    reply_mode_t reply_mode,
    const char *runner,
    const char *exec_json_tmpl,
    const char *workspace,
    const char *micro_file,
    int micro_ops,
    double *out_ms,
    supervisor_ctx_t *out_ctx
) {
    memset(out_ctx, 0, sizeof(*out_ctx));
    out_ctx->reply_mode = reply_mode;
    out_ctx->host_workspace = workspace;
    out_ctx->mount_prefix = "/workspace";

    if (mode == MODE_MICRO && reply_mode == REPLY_NONE) {
        uint64_t t0 = now_ns();
        pid_t pid = fork();
        if (pid < 0) return -errno;
        if (pid == 0) {
            for (int i = 0; i < micro_ops; i++) {
                int fd = (int)syscall(SYS_openat, AT_FDCWD, micro_file, O_RDONLY, 0);
                if (fd >= 0) close(fd);
            }
            _exit(0);
        }
        int status = 0;
        waitpid(pid, &status, 0);
        *out_ms = (double)(now_ns() - t0) / 1000000.0;
        return WIFEXITED(status) && WEXITSTATUS(status) == 0 ? 0 : -ECHILD;
    }

    int sv[2];
    if (socketpair(AF_UNIX, SOCK_SEQPACKET, 0, sv) != 0) {
        return -errno;
    }

    uint64_t t0 = now_ns();
    pid_t pid = fork();
    if (pid < 0) {
        close(sv[0]);
        close(sv[1]);
        return -errno;
    }

    if (pid == 0) {
        close(sv[0]);
        if (mode == MODE_PRE_BWRAP) {
            int lfd = install_openat_unotify();
            if (lfd < 0) _exit(126);
            if (send_fd_scm(sv[1], lfd) < 0) _exit(126);
            close(lfd);
            char go[16];
            if (recv(sv[1], go, sizeof(go), 0) <= 0) _exit(126);
            close(sv[1]);
            int dn = open("/dev/null", O_RDWR);
            if (dn >= 0) {
                dup2(dn, 1);
                dup2(dn, 2);
                close(dn);
            }
            char *const argv_run[] = {(char *)runner, "--exec", (char *)exec_json_tmpl, NULL};
            execv(runner, argv_run);
            _exit(127);
        } else if (mode == MODE_POST_BWRAP) {
            /* Keep sv[1] open across exec into bwrap -> wm-sandbox -> .seccomp_shim */
            int flags = fcntl(sv[1], F_GETFD);
            if (flags >= 0) fcntl(sv[1], F_SETFD, flags & ~FD_CLOEXEC);
            char fd_str[16];
            snprintf(fd_str, sizeof(fd_str), "%d", sv[1]);
            char *exec_json = replace_substr(exec_json_tmpl, "__SHIM_FD__", fd_str);
            int dn = open("/dev/null", O_RDWR);
            if (dn >= 0) {
                dup2(dn, 1);
                dup2(dn, 2);
                close(dn);
            }
            char *const argv_run[] = {(char *)runner, "--exec", exec_json, NULL};
            execv(runner, argv_run);
            _exit(127);
        } else {
            /* MODE_MICRO with seccomp */
            int lfd = install_openat_unotify();
            if (lfd < 0) _exit(126);
            if (send_fd_scm(sv[1], lfd) < 0) _exit(126);
            close(lfd);
            char go[16];
            if (recv(sv[1], go, sizeof(go), 0) <= 0) _exit(126);
            close(sv[1]);
            for (int i = 0; i < micro_ops; i++) {
                int fd = (int)syscall(SYS_openat, AT_FDCWD, micro_file, O_RDONLY, 0);
                if (fd >= 0) close(fd);
            }
            _exit(0);
        }
    }

    close(sv[1]);
    int lfd = -1;
    int rrc = recv_fd_scm(sv[0], &lfd);
    if (rrc < 0 || lfd < 0) {
        close(sv[0]);
        int st = 0;
        waitpid(pid, &st, 0);
        snprintf(out_ctx->error_msg, sizeof(out_ctx->error_msg), "recv_fd_scm failed: %s", strerror(-rrc));
        return rrc < 0 ? rrc : -EPROTO;
    }

    out_ctx->listener_fd = lfd;
    pthread_t th;
    pthread_create(&th, NULL, supervisor_thread, out_ctx);
    if (send(sv[0], "GO", 2, 0) < 0) {
        /* ignore */
    }
    close(sv[0]);

    int status = 0;
    waitpid(pid, &status, 0);
    pthread_join(th, NULL);
    close(lfd);
    *out_ms = (double)(now_ns() - t0) / 1000000.0;

    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        int code = WIFEXITED(status) ? WEXITSTATUS(status) : -1;
        snprintf(out_ctx->error_msg, sizeof(out_ctx->error_msg), "child exited with status=%d", code);
        return -ECHILD;
    }
    return 0;
}

static void free_ctx(supervisor_ctx_t *ctx) {
    free(ctx->per_notif_us);
    for (size_t i = 0; i < ctx->ws_relpaths_len; i++) {
        free(ctx->ws_relpaths[i]);
    }
    free(ctx->ws_relpaths);
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--inner-shim") == 0) {
        return run_inner_shim(argc, argv);
    }

    bench_mode_t mode = MODE_PRE_BWRAP;
    reply_mode_t reply_mode = REPLY_CONTINUE;
    const char *runner = NULL;
    const char *exec_json = NULL;
    const char *workspace = NULL;
    const char *micro_file = "/etc/hostname";
    int micro_ops = 1000;
    int iters = 15;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            const char *m = argv[++i];
            if (strcmp(m, "pre-bwrap") == 0) mode = MODE_PRE_BWRAP;
            else if (strcmp(m, "post-bwrap") == 0) mode = MODE_POST_BWRAP;
            else if (strcmp(m, "micro") == 0) mode = MODE_MICRO;
            else { fprintf(stderr, "unknown mode: %s\n", m); return 64; }
        } else if (strcmp(argv[i], "--reply") == 0 && i + 1 < argc) {
            const char *r = argv[++i];
            if (strcmp(r, "none") == 0) reply_mode = REPLY_NONE;
            else if (strcmp(r, "continue") == 0) reply_mode = REPLY_CONTINUE;
            else if (strcmp(r, "addfd") == 0) reply_mode = REPLY_ADDFD;
            else { fprintf(stderr, "unknown reply: %s\n", r); return 64; }
        } else if (strcmp(argv[i], "--runner") == 0 && i + 1 < argc) {
            runner = argv[++i];
        } else if (strcmp(argv[i], "--exec-json") == 0 && i + 1 < argc) {
            exec_json = argv[++i];
        } else if (strcmp(argv[i], "--workspace") == 0 && i + 1 < argc) {
            workspace = argv[++i];
        } else if (strcmp(argv[i], "--micro-file") == 0 && i + 1 < argc) {
            micro_file = argv[++i];
        } else if (strcmp(argv[i], "--micro-ops") == 0 && i + 1 < argc) {
            micro_ops = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--iters") == 0 && i + 1 < argc) {
            iters = atoi(argv[++i]);
        }
    }

    if (iters < 1) iters = 1;
    if (mode != MODE_MICRO && (!runner || !exec_json || !workspace)) {
        fprintf(stderr, "missing required --runner, --exec-json, or --workspace\n");
        return 64;
    }

    /* Warmup */
    double warm_ms = 0.0;
    supervisor_ctx_t warm_ctx;
    int wrc = run_single_iter(mode, reply_mode, runner, exec_json, workspace, micro_file, micro_ops, &warm_ms, &warm_ctx);
    if (wrc != 0) {
        printf("{\"ok\":false,\"error\":\"%s\",\"errno\":%d}\n",
               warm_ctx.error_msg[0] ? warm_ctx.error_msg : strerror(-wrc), -wrc);
        free_ctx(&warm_ctx);
        return 1;
    }
    free_ctx(&warm_ctx);

    double *samples = calloc((size_t)iters, sizeof(double));
    double *traps = calloc((size_t)iters, sizeof(double));
    double *all_us = NULL;
    size_t all_us_len = 0, all_us_cap = 0;

    supervisor_ctx_t last_ctx;
    memset(&last_ctx, 0, sizeof(last_ctx));

    for (int i = 0; i < iters; i++) {
        supervisor_ctx_t ctx;
        double ms = 0.0;
        int rc = run_single_iter(mode, reply_mode, runner, exec_json, workspace, micro_file, micro_ops, &ms, &ctx);
        if (rc != 0) {
            printf("{\"ok\":false,\"error\":\"%s\",\"errno\":%d}\n",
                   ctx.error_msg[0] ? ctx.error_msg : strerror(-rc), -rc);
            free_ctx(&ctx);
            free(samples);
            free(traps);
            free(all_us);
            free_ctx(&last_ctx);
            return 1;
        }
        samples[i] = ms;
        traps[i] = (double)ctx.notif_count;
        if (ctx.per_notif_len > 0) {
            if (all_us_len + ctx.per_notif_len > all_us_cap) {
                size_t nc = (all_us_cap ? all_us_cap * 2 : 1024);
                while (nc < all_us_len + ctx.per_notif_len) nc *= 2;
                double *p = realloc(all_us, nc * sizeof(double));
                if (p) {
                    all_us = p;
                    all_us_cap = nc;
                }
            }
            if (all_us && all_us_len + ctx.per_notif_len <= all_us_cap) {
                memcpy(all_us + all_us_len, ctx.per_notif_us, ctx.per_notif_len * sizeof(double));
                all_us_len += ctx.per_notif_len;
            }
        }
        if (i == iters - 1) {
            last_ctx = ctx;
        } else {
            free_ctx(&ctx);
        }
    }

    double *samples_sorted = malloc((size_t)iters * sizeof(double));
    memcpy(samples_sorted, samples, (size_t)iters * sizeof(double));
    qsort(samples_sorted, (size_t)iters, sizeof(double), cmp_double);

    qsort(traps, (size_t)iters, sizeof(double), cmp_double);
    double traps_p50 = percentile_sorted(traps, (size_t)iters, 50.0);

    double per_trap_p50 = 0.0, per_trap_p95 = 0.0;
    if (all_us_len > 0) {
        qsort(all_us, all_us_len, sizeof(double), cmp_double);
        per_trap_p50 = percentile_sorted(all_us, all_us_len, 50.0);
        per_trap_p95 = percentile_sorted(all_us, all_us_len, 95.0);
    }

    printf("{\n");
    printf("  \"ok\": true,\n");
    printf("  \"iters\": %d,\n", iters);
    printf("  \"p50_ms\": %.2f,\n", percentile_sorted(samples_sorted, (size_t)iters, 50.0));
    printf("  \"p95_ms\": %.2f,\n", percentile_sorted(samples_sorted, (size_t)iters, 95.0));
    printf("  \"min_ms\": %.2f,\n", samples_sorted[0]);
    printf("  \"max_ms\": %.2f,\n", samples_sorted[iters - 1]);
    printf("  \"traps_p50\": %.0f,\n", traps_p50);
    printf("  \"per_trap_us_p50\": %.2f,\n", per_trap_p50);
    printf("  \"per_trap_us_p95\": %.2f,\n", per_trap_p95);
    printf("  \"addfd_count\": %llu,\n", (unsigned long long)last_ctx.addfd_count);
    printf("  \"continue_count\": %llu,\n", (unsigned long long)last_ctx.continue_count);
    printf("  \"id_invalid_count\": %llu,\n", (unsigned long long)last_ctx.id_invalid_count);
    printf("  \"yama_proc_mem_status\": {\n");
    printf("    \"process_vm_readv_ok\": %llu,\n", (unsigned long long)last_ctx.vm_readv_ok);
    printf("    \"process_vm_readv_eperm\": %llu,\n", (unsigned long long)last_ctx.vm_readv_eperm);
    printf("    \"process_vm_readv_other_err\": %llu,\n", (unsigned long long)last_ctx.vm_readv_other_err);
    printf("    \"proc_mem_fallback_ok\": %llu,\n", (unsigned long long)last_ctx.proc_mem_ok);
    printf("    \"proc_mem_fallback_eperm\": %llu\n", (unsigned long long)last_ctx.proc_mem_eperm);
    printf("  },\n");
    printf("  \"observed_workspace_relpaths\": [");
    for (size_t i = 0; i < last_ctx.ws_relpaths_len; i++) {
        printf("%s\"%s\"", i == 0 ? "" : ", ", last_ctx.ws_relpaths[i]);
    }
    printf("],\n");
    printf("  \"samples_ms\": [");
    for (int i = 0; i < iters; i++) {
        printf("%s%.2f", i == 0 ? "" : ", ", samples[i]);
    }
    printf("]\n");
    printf("}\n");

    free(samples);
    free(samples_sorted);
    free(traps);
    free(all_us);
    free_ctx(&last_ctx);
    return 0;
}
