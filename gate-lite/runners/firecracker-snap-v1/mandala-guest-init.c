/* mandala-guest-init.c — Minimal static PID 1 execvp + stateful workspace agent for Firecracker microVMs.
 *
 * Supports dual control transports concurrently via poll():
 *   A) Native AF_VSOCK (port 5252, binary length-prefixed frames: [u8 op][u32be len][payload])
 *      - Zero 16550 UART bottleneck, zero hex encoding overhead, up to 4 MiB output & 8 MiB workspace streaming.
 *      - Ops:
 *          0x01 EXEC         req=argv0\0argv1\0...             resp=0x81 [i32be rc][stdout+stderr]
 *          0x02 WS_MOUNT_RO  req=empty                         resp=0x80 OK | 0xFF ERR
 *          0x03 WS_MOUNT_RW  req=empty                         resp=0x80 OK | 0xFF ERR
 *          0x04 WS_UMOUNT    req=empty                         resp=0x80 OK | 0xFF ERR
 *          0x05 WS_PUT       req=[u16be rel_len][rel][data]    resp=0x80 OK | 0xFF ERR
 *          0x06 WS_SYNC      req=empty                         resp=0x82* [u16be rel_len][rel][data] + 0x83 DONE
 *          0x07 PING         req=empty                         resp=0x80 "VSOCK_V1"
 *          0x08 SEED_RNG     req=16..256B host CSPRNG entropy  resp=0x80 OK | 0xFF ERR (RNDADDENTROPY + RNDRESEEDCRNG)
 *          0x09 EGRESS_PROXY req=empty | [u16be tcp][u32be vs] resp=0x80 OK | 0xFF ERR (127.0.0.1:8080 -> AF_VSOCK:5253)
 *   B) Console ttyS0 automatic fallback (echo disabled, zero shell interpolation, <2.4 KiB frames under N_TTY 4096B):
 *      - MANDALA_WS_MOUNT_{RO,RW} / MANDALA_WS_UMOUNT / MANDALA_WS_BEGIN / CHUNK / END / SYNC / MANDALA_SEED_RNG / MANDALA_EGRESS_PROXY_ON / MANDALA_EXEC
 *
 * Boot mounts:
 *   - /dev (devtmpfs), /proc (proc), /sys (sysfs), /tmp (tmpfs 64m), /workspace (tmpfs 64m)
 *   - Optional shared read-only toolchain ext4 drive (/dev/vdc -> /usr, MS_RDONLY | MS_NOATIME)
 *   - Emits "MANDALA_FC_READY\n" on stdout (ttyS0) once AF_VSOCK listener is armed.
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/random.h>
#include <linux/seccomp.h>
#include <linux/vm_sockets.h>
#include <net/if.h>
#include <netinet/in.h>
#include <poll.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <termios.h>
#include <unistd.h>

#define MAX_LINE                  65536
#define MAX_ARGS                  256
#define MAX_OUT_SERIAL            (1024 * 1024)
#define MAX_OUT_VSOCK             (4 * 1024 * 1024)
#define MAX_WS_BYTES_SERIAL       (2 * 1024 * 1024)
#define MAX_WS_BYTES_VSOCK        (8 * 1024 * 1024)
#define MAX_WS_FILES_SERIAL       128
#define MAX_WS_FILES_VSOCK        1024
#define MAX_FRAME_IN              (8 * 1024 * 1024 + 1024)
#define WS_ROOT                   "/workspace"
#define MANDALA_VSOCK_PORT        5252
#define MANDALA_EGRESS_VSOCK_PORT 5253
#define MANDALA_EGRESS_HTTP_PORT  8080

#define OP_EXEC              0x01
#define OP_WS_MOUNT_RO       0x02
#define OP_WS_MOUNT_RW       0x03
#define OP_WS_UMOUNT         0x04
#define OP_WS_PUT            0x05
#define OP_WS_SYNC           0x06
#define OP_PING              0x07
#define OP_SEED_RNG          0x08
#define OP_EGRESS_PROXY_ON   0x09
#define OP_SET_TIME          0x0a

#define RESP_OK              0x80
#define RESP_EXEC            0x81
#define RESP_WS_FILE         0x82
#define RESP_WS_DONE         0x83
#define RESP_ERR             0xFF

static int g_ws_fd = -1;
static size_t g_ws_in_bytes = 0;
static pid_t g_proxy_pid = -1;
static uint16_t g_proxy_tcp_port = 0;

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static ssize_t hex_decode(const char *hex, uint8_t *out, size_t max_out) {
    size_t len = strlen(hex);
    while (len > 0 && (hex[len - 1] == '\n' || hex[len - 1] == '\r')) len--;
    if (len % 2 != 0 || (len / 2) > max_out) return -1;
    for (size_t i = 0; i < len; i += 2) {
        int hi = hex_val(hex[i]);
        int lo = hex_val(hex[i + 1]);
        if (hi < 0 || lo < 0) return -1;
        out[i / 2] = (uint8_t)((hi << 4) | lo);
    }
    return (ssize_t)(len / 2);
}

static void print_hex_bytes(const uint8_t *buf, size_t len) {
    static const char HEX[] = "0123456789abcdef";
    for (size_t i = 0; i < len; i++) {
        fputc(HEX[(buf[i] >> 4) & 0xf], stdout);
        fputc(HEX[buf[i] & 0xf], stdout);
    }
}

static void print_hex_line(const char *prefix, const uint8_t *buf, size_t len) {
    fputs(prefix, stdout);
    print_hex_bytes(buf, len);
    fputc('\n', stdout);
    fflush(stdout);
}

static int valid_relpath(const char *rel) {
    if (!rel || rel[0] == '\0' || rel[0] == '/') return 0;
    if (strlen(rel) >= 240) return 0;
    const char *p = rel;
    while (*p) {
        const char *slash = strchr(p, '/');
        size_t clen = slash ? (size_t)(slash - p) : strlen(p);
        if (clen == 0) return 0;
        if (clen == 1 && p[0] == '.') return 0;
        if (clen == 2 && p[0] == '.' && p[1] == '.') return 0;
        if (!slash) break;
        p = slash + 1;
    }
    return 1;
}

static int mkdir_parents(const char *fullpath) {
    char tmp[512];
    size_t len = strlen(fullpath);
    if (len >= sizeof(tmp)) return -1;
    memcpy(tmp, fullpath, len + 1);
    for (char *p = tmp + strlen(WS_ROOT) + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir(tmp, 0755) != 0 && errno != EEXIST) return -1;
            *p = '/';
        }
    }
    return 0;
}

static int do_ws_mount(int rw) {
    (void)umount2(WS_ROOT, 0);
    unsigned long flags = MS_NOATIME | (rw ? 0UL : MS_RDONLY);
    if (mount("/dev/vdb", WS_ROOT, "ext4", flags, NULL) != 0) {
        (void)mount("tmpfs", WS_ROOT, "tmpfs", 0, "size=64m");
        return -1;
    }
    g_ws_in_bytes = 0;
    return 0;
}

static int do_ws_umount(void) {
    sync();
    if (umount2(WS_ROOT, 0) != 0) {
        return -1;
    }
    return 0;
}

static int write_all(int fd, const void *buf, size_t len);

/* X-Synthesis #066: Inject fresh host CSPRNG entropy and force immediate Linux CRNG
 * key rotation after snapshot restore so concurrent clones never share /dev/urandom
 * or getrandom(2) state. */
static int do_seed_rng(const uint8_t *seed, size_t len) {
    if (!seed || len < 16 || len > 256) return -1;
    int fd = open("/dev/urandom", O_WRONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    struct {
        int entropy_count;
        int buf_size;
        uint32_t buf[64];
    } pool;
    memset(&pool, 0, sizeof(pool));
    pool.entropy_count = (int)(len * 8);
    pool.buf_size = (int)len;
    memcpy(pool.buf, seed, len);
    int rc = ioctl(fd, RNDADDENTROPY, &pool);
    if (rc == 0) {
#ifdef RNDRESEEDCRNG
        if (ioctl(fd, RNDRESEEDCRNG, NULL) != 0 && errno != ENOTTY && errno != EINVAL) {
            rc = -1;
        }
#endif
    }
    volatile uint8_t *vp = (volatile uint8_t *)&pool;
    for (size_t i = 0; i < sizeof(pool); i++) vp[i] = 0;
    close(fd);
    return rc == 0 ? 0 : -1;
}

/* Sync guest CLOCK_REALTIME to host UTC after snapshot restore so TLS X.509
 * notBefore/notAfter validation never runs against a stale snapshot clock. */
static int do_set_time(const uint8_t *buf, size_t len) {
    if (!buf || len != 12) return -1;
    uint64_t sec = 0;
    for (int i = 0; i < 8; i++) {
        sec = (sec << 8) | (uint64_t)buf[i];
    }
    uint32_t nsec_be = 0;
    memcpy(&nsec_be, buf + 8, 4);
    uint32_t nsec = ntohl(nsec_be);
    if (nsec >= 1000000000U) return -1;
    struct timespec ts;
    ts.tv_sec = (time_t)sec;
    ts.tv_nsec = (long)nsec;
    return clock_settime(CLOCK_REALTIME, &ts) == 0 ? 0 : -1;
}

static int ensure_loopback_up(void) {
    int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;

    struct ifreq ifr;
    memset(&ifr, 0, sizeof(ifr));
    snprintf(ifr.ifr_name, sizeof(ifr.ifr_name), "lo");
    struct sockaddr_in *sin = (struct sockaddr_in *)&ifr.ifr_addr;
    sin->sin_family = AF_INET;
    sin->sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (ioctl(fd, SIOCSIFADDR, &ifr) != 0 && errno != EEXIST) {
        close(fd);
        return -1;
    }

    memset(&ifr, 0, sizeof(ifr));
    snprintf(ifr.ifr_name, sizeof(ifr.ifr_name), "lo");
    sin = (struct sockaddr_in *)&ifr.ifr_netmask;
    sin->sin_family = AF_INET;
    sin->sin_addr.s_addr = htonl(0xFF000000U);
    (void)ioctl(fd, SIOCSIFNETMASK, &ifr);

    memset(&ifr, 0, sizeof(ifr));
    snprintf(ifr.ifr_name, sizeof(ifr.ifr_name), "lo");
    if (ioctl(fd, SIOCGIFFLAGS, &ifr) != 0) {
        close(fd);
        return -1;
    }
    ifr.ifr_flags |= (IFF_UP | IFF_RUNNING);
    if (ioctl(fd, SIOCSIFFLAGS, &ifr) != 0) {
        close(fd);
        return -1;
    }
    close(fd);
    return 0;
}

static void relay_tcp_vsock(int tcp_fd, uint32_t vsock_port) {
    int vfd = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (vfd < 0) {
        close(tcp_fd);
        return;
    }
    struct sockaddr_vm vaddr;
    memset(&vaddr, 0, sizeof(vaddr));
    vaddr.svm_family = AF_VSOCK;
    vaddr.svm_cid = VMADDR_CID_HOST;
    vaddr.svm_port = vsock_port;
    if (connect(vfd, (struct sockaddr *)&vaddr, sizeof(vaddr)) != 0) {
        close(vfd);
        close(tcp_fd);
        return;
    }

    int tcp_eof = 0, vsock_eof = 0;
    uint8_t buf[16384];
    while (!tcp_eof || !vsock_eof) {
        struct pollfd pfds[2];
        pfds[0].fd = tcp_eof ? -1 : tcp_fd;
        pfds[0].events = POLLIN;
        pfds[0].revents = 0;
        pfds[1].fd = vsock_eof ? -1 : vfd;
        pfds[1].events = POLLIN;
        pfds[1].revents = 0;

        int prc = poll(pfds, 2, 60000);
        if (prc < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (prc == 0) break;

        if (!tcp_eof && (pfds[0].revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t r = read(tcp_fd, buf, sizeof(buf));
            if (r > 0) {
                if (write_all(vfd, buf, (size_t)r) != 0) break;
            } else if (r == 0 || (errno != EINTR && errno != EAGAIN)) {
                tcp_eof = 1;
                (void)shutdown(vfd, SHUT_WR);
            }
        }
        if (!vsock_eof && (pfds[1].revents & (POLLIN | POLLHUP | POLLERR))) {
            ssize_t r = read(vfd, buf, sizeof(buf));
            if (r > 0) {
                if (write_all(tcp_fd, buf, (size_t)r) != 0) break;
            } else if (r == 0 || (errno != EINTR && errno != EAGAIN)) {
                vsock_eof = 1;
                (void)shutdown(tcp_fd, SHUT_WR);
            }
        }
    }
    close(vfd);
    close(tcp_fd);
}

static void stop_egress_proxy(void) {
    if (g_proxy_pid > 0) {
        (void)kill(g_proxy_pid, SIGKILL);
        while (waitpid(g_proxy_pid, NULL, 0) < 0 && errno == EINTR) {}
        g_proxy_pid = -1;
    }
    g_proxy_tcp_port = 0;
}

static int start_egress_proxy(uint16_t tcp_port, uint32_t vsock_port) {
    if (tcp_port == 0) tcp_port = MANDALA_EGRESS_HTTP_PORT;
    if (vsock_port == 0) vsock_port = MANDALA_EGRESS_VSOCK_PORT;
    stop_egress_proxy();
    if (ensure_loopback_up() != 0) return -1;

    int lfd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (lfd < 0) return -1;
    int one = 1;
    (void)setsockopt(lfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(tcp_port);
    if (bind(lfd, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(lfd, 32) != 0) {
        close(lfd);
        return -1;
    }

    pid_t pid = fork();
    if (pid < 0) {
        close(lfd);
        return -1;
    }
    if (pid == 0) {
        signal(SIGPIPE, SIG_IGN);
        signal(SIGCHLD, SIG_IGN);
        int devnull = open("/dev/null", O_RDWR);
        if (devnull >= 0) {
            dup2(devnull, STDIN_FILENO);
            dup2(devnull, STDOUT_FILENO);
            dup2(devnull, STDERR_FILENO);
            if (devnull > 2) close(devnull);
        }
        for (;;) {
            int cfd = accept4(lfd, NULL, NULL, SOCK_CLOEXEC);
            if (cfd < 0) {
                if (errno == EINTR) continue;
                break;
            }
            pid_t rpid = fork();
            if (rpid == 0) {
                close(lfd);
                relay_tcp_vsock(cfd, vsock_port);
                _exit(0);
            }
            close(cfd);
        }
        close(lfd);
        _exit(0);
    }

    close(lfd);
    g_proxy_pid = pid;
    g_proxy_tcp_port = tcp_port;
    return 0;
}

static int install_child_seccomp(void) {
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return -1;
    }

    /* AF_PACKET policy choice (zero-NIC Firecracker guest):
     * Firecracker microVMs boot with zero tap/virtio-net NICs (nics_visible == ["lo"]).
     * Because there is no external NIC to sniff or inject L2 frames onto, AF_PACKET
     * is left governed by the guest kernel's loopback-only namespace rather than
     * blocked in this cBPF filter (unlike bwrap-landlock-v1 on the shared host
     * kernel, which denies AF_PACKET at the host user/netns + Landlock boundary).
     *
     * Note: Matches the hashed x86_64 cBPF profile in bwrap-landlock-v1
     * (sha256:a08945a651b03020a43f59d754312458f90900d30a9754e6721608fd00ead060):
     * blocks ptrace(101), mount(165), keyctl(250), unshare(272), bpf(321),
     * userfaultfd(323), io_uring_setup(425) with EPERM.
     */
#ifndef __NR_io_uring_setup
#define __NR_io_uring_setup 425
#endif
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_ptrace, 7, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_mount, 6, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_keyctl, 5, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_unshare, 4, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_bpf, 3, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_userfaultfd, 2, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_io_uring_setup, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & 0x0000ffff)),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };

    if (syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, 0, &prog) != 0) {
        if (errno != ENOSYS || prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog) != 0) {
            return -1;
        }
    }
    return 0;
}

static int run_exec_raw(
    uint8_t *raw,
    size_t n,
    size_t max_out,
    uint8_t **out_buf_ptr,
    size_t *out_len_ptr
) {
    *out_buf_ptr = NULL;
    *out_len_ptr = 0;
    if (n == 0) return 64;

    char *argv[MAX_ARGS + 1];
    int argc = 0;
    size_t pos = 0;
    while (pos < n && argc < MAX_ARGS) {
        argv[argc++] = (char *)&raw[pos];
        while (pos < n && raw[pos] != '\0') pos++;
        pos++;
    }
    argv[argc] = NULL;
    if (argc == 0 || argv[0][0] == '\0') return 64;

    int pfd[2];
    if (pipe2(pfd, O_CLOEXEC) != 0) return 126;

    pid_t pid = fork();
    if (pid < 0) {
        close(pfd[0]);
        close(pfd[1]);
        return 126;
    }
    if (pid == 0) {
        close(pfd[0]);
        int devnull = open("/dev/null", O_RDONLY);
        if (devnull >= 0) {
            dup2(devnull, STDIN_FILENO);
            if (devnull > 2) close(devnull);
        }
        dup2(pfd[1], STDOUT_FILENO);
        dup2(pfd[1], STDERR_FILENO);
        close(pfd[1]);
        (void)chdir(WS_ROOT);
        setenv("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", 1);
        setenv("HOME", "/tmp", 1);
        setenv("TMPDIR", "/tmp", 1);
        setenv("PYTHONDONTWRITEBYTECODE", "1", 1);
        setenv("PYTHONNOUSERSITE", "1", 1);
        setenv("GIT_CONFIG_NOSYSTEM", "1", 1);
        setenv("GIT_TERMINAL_PROMPT", "0", 1);
        setenv("GIT_EXEC_PATH", "/usr/lib/git-core", 1);
        setenv("SSL_CERT_FILE", "/usr/share/ca-certificates/ca-certificates.crt", 1);
        setenv("CURL_CA_BUNDLE", "/usr/share/ca-certificates/ca-certificates.crt", 1);
        setenv("GIT_SSL_CAINFO", "/usr/share/ca-certificates/ca-certificates.crt", 1);
        setenv("LC_ALL", "C", 1);
        if (g_proxy_tcp_port > 0) {
            char proxy_url[64];
            snprintf(proxy_url, sizeof(proxy_url), "http://127.0.0.1:%u", (unsigned)g_proxy_tcp_port);
            setenv("HTTP_PROXY", proxy_url, 1);
            setenv("HTTPS_PROXY", proxy_url, 1);
            setenv("http_proxy", proxy_url, 1);
            setenv("https_proxy", proxy_url, 1);
            unsetenv("NO_PROXY");
            unsetenv("no_proxy");
        }
        if (install_child_seccomp() != 0) {
            _exit(126);
        }
        execvp(argv[0], argv);
        _exit(errno == ENOENT ? 127 : 126);
    }

    close(pfd[1]);
    size_t cap = 4096;
    uint8_t *out_buf = malloc(cap);
    size_t total = 0;
    if (out_buf) {
        while (total < max_out) {
            if (total == cap) {
                size_t next_cap = cap * 2;
                if (next_cap > max_out) next_cap = max_out;
                uint8_t *grown = realloc(out_buf, next_cap);
                if (!grown) break;
                out_buf = grown;
                cap = next_cap;
            }
            ssize_t r = read(pfd[0], out_buf + total, cap - total);
            if (r < 0 && errno == EINTR) continue;
            if (r <= 0) break;
            total += (size_t)r;
        }
    }
    /* Drain any excess beyond max_out so child cannot block on SIGPIPE/pipe full */
    uint8_t discard[4096];
    while (read(pfd[0], discard, sizeof(discard)) > 0) {}
    close(pfd[0]);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {}
    int rc = WIFEXITED(status) ? WEXITSTATUS(status) : (WIFSIGNALED(status) ? (128 + WTERMSIG(status)) : 1);
    *out_buf_ptr = out_buf;
    *out_len_ptr = total;
    return rc;
}

/* ==================== Serial (ttyS0) fallback handlers ==================== */

static void handle_ws_begin_serial(const char *hex_rel) {
    if (g_ws_fd >= 0) {
        close(g_ws_fd);
        g_ws_fd = -1;
    }
    uint8_t rel[256];
    ssize_t n = hex_decode(hex_rel, rel, sizeof(rel) - 1);
    if (n <= 0) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    rel[n] = '\0';
    if (memchr(rel, '\0', (size_t)n) != NULL || !valid_relpath((const char *)rel)) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    char full[512];
    int written = snprintf(full, sizeof(full), "%s/%s", WS_ROOT, (const char *)rel);
    if (written <= 0 || (size_t)written >= sizeof(full) || mkdir_parents(full) != 0) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    g_ws_fd = open(full, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0644);
    if (g_ws_fd < 0) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    fputs("MANDALA_WS_OK\n", stdout);
    fflush(stdout);
}

static void handle_ws_chunk_serial(const char *hex_data) {
    if (g_ws_fd < 0) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    static uint8_t buf[MAX_LINE / 2 + 2];
    ssize_t n = hex_decode(hex_data, buf, sizeof(buf));
    if (n < 0 || g_ws_in_bytes + (size_t)n > MAX_WS_BYTES_SERIAL) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    size_t off = 0;
    while (off < (size_t)n) {
        ssize_t w = write(g_ws_fd, buf + off, (size_t)n - off);
        if (w <= 0) {
            fputs("MANDALA_WS_ERR\n", stdout);
            fflush(stdout);
            return;
        }
        off += (size_t)w;
    }
    g_ws_in_bytes += (size_t)n;
    fputs("MANDALA_WS_OK\n", stdout);
    fflush(stdout);
}

static void handle_ws_end_serial(void) {
    if (g_ws_fd >= 0) {
        close(g_ws_fd);
        g_ws_fd = -1;
    }
    fputs("MANDALA_WS_OK\n", stdout);
    fflush(stdout);
}

static void sync_walk_serial(const char *abs_dir, const char *rel_prefix, size_t *files_sent, size_t *bytes_sent) {
    DIR *d = opendir(abs_dir);
    if (!d) return;
    struct dirent *ent;
    while ((ent = readdir(d)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
        char child_abs[512];
        char child_rel[256];
        int na = snprintf(child_abs, sizeof(child_abs), "%s/%s", abs_dir, ent->d_name);
        int nr = rel_prefix[0]
            ? snprintf(child_rel, sizeof(child_rel), "%s/%s", rel_prefix, ent->d_name)
            : snprintf(child_rel, sizeof(child_rel), "%s", ent->d_name);
        if (na <= 0 || (size_t)na >= sizeof(child_abs) || nr <= 0 || (size_t)nr >= sizeof(child_rel)) continue;

        struct stat st;
        if (lstat(child_abs, &st) != 0) continue;
        if (S_ISDIR(st.st_mode)) {
            sync_walk_serial(child_abs, child_rel, files_sent, bytes_sent);
        } else if (S_ISREG(st.st_mode)) {
            if (*files_sent >= MAX_WS_FILES_SERIAL) continue;
            size_t fsz = (size_t)st.st_size;
            if (*bytes_sent + fsz > MAX_WS_BYTES_SERIAL) continue;
            int fd = open(child_abs, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
            if (fd < 0) continue;
            uint8_t *fbuf = fsz > 0 ? malloc(fsz) : NULL;
            size_t got = 0;
            if (fbuf) {
                while (got < fsz) {
                    ssize_t r = read(fd, fbuf + got, fsz - got);
                    if (r <= 0) break;
                    got += (size_t)r;
                }
            }
            close(fd);
            fputs("MANDALA_WS_FILE ", stdout);
            print_hex_bytes((const uint8_t *)child_rel, strlen(child_rel));
            fputc(' ', stdout);
            if (fbuf && got > 0) print_hex_bytes(fbuf, got);
            fputc('\n', stdout);
            fflush(stdout);
            free(fbuf);
            (*files_sent)++;
            *bytes_sent += got;
        }
    }
    closedir(d);
}

static void handle_ws_sync_serial(void) {
    size_t files_sent = 0;
    size_t bytes_sent = 0;
    sync_walk_serial(WS_ROOT, "", &files_sent, &bytes_sent);
    fputs("MANDALA_WS_DONE\n", stdout);
    fflush(stdout);
}

static void handle_exec_serial(const char *hex_payload) {
    static uint8_t raw[MAX_LINE / 2 + 2];
    ssize_t n = hex_decode(hex_payload, raw, sizeof(raw) - 2);
    if (n <= 0) {
        fputs("MANDALA_OUT \nMANDALA_EXIT 64\n", stdout);
        fflush(stdout);
        return;
    }
    raw[n] = '\0';
    uint8_t *out_buf = NULL;
    size_t total = 0;
    int rc = run_exec_raw(raw, (size_t)n, MAX_OUT_SERIAL, &out_buf, &total);
    print_hex_line("MANDALA_OUT ", out_buf ? out_buf : (const uint8_t *)"", total);
    free(out_buf);
    fprintf(stdout, "MANDALA_EXIT %d\n", rc);
    fflush(stdout);
}

static void handle_serial_line(const char *line) {
    if (strncmp(line, "MANDALA_EXEC ", 13) == 0) {
        handle_exec_serial(line + 13);
    } else if (strncmp(line, "MANDALA_WS_MOUNT_RW", 19) == 0) {
        fputs(do_ws_mount(1) == 0 ? "MANDALA_WS_OK\n" : "MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
    } else if (strncmp(line, "MANDALA_WS_MOUNT_RO", 19) == 0) {
        fputs(do_ws_mount(0) == 0 ? "MANDALA_WS_OK\n" : "MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
    } else if (strncmp(line, "MANDALA_WS_UMOUNT", 17) == 0) {
        fputs(do_ws_umount() == 0 ? "MANDALA_WS_OK\n" : "MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
    } else if (strncmp(line, "MANDALA_WS_BEGIN ", 17) == 0) {
        handle_ws_begin_serial(line + 17);
    } else if (strncmp(line, "MANDALA_WS_CHUNK ", 17) == 0) {
        handle_ws_chunk_serial(line + 17);
    } else if (strncmp(line, "MANDALA_WS_END", 14) == 0) {
        handle_ws_end_serial();
    } else if (strncmp(line, "MANDALA_WS_SYNC", 15) == 0) {
        handle_ws_sync_serial();
    } else if (strncmp(line, "MANDALA_SEED_RNG ", 17) == 0) {
        uint8_t seed[256];
        ssize_t sn = hex_decode(line + 17, seed, sizeof(seed));
        int ok = (sn > 0) ? do_seed_rng(seed, (size_t)sn) : -1;
        volatile uint8_t *vp = (volatile uint8_t *)seed;
        for (size_t i = 0; i < sizeof(seed); i++) vp[i] = 0;
        fputs(ok == 0 ? "MANDALA_WS_OK\n" : "MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
    } else if (strncmp(line, "MANDALA_EGRESS_PROXY_ON", 23) == 0) {
        unsigned tport = MANDALA_EGRESS_HTTP_PORT;
        unsigned vport = MANDALA_EGRESS_VSOCK_PORT;
        (void)sscanf(line + 23, "%u %u", &tport, &vport);
        int ok = (tport <= 65535 && vport > 0) ? start_egress_proxy((uint16_t)tport, (uint32_t)vport) : -1;
        fputs(ok == 0 ? "MANDALA_WS_OK\n" : "MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
    }
}

/* ==================== AF_VSOCK binary frame handlers ==================== */

static int read_exact(int fd, void *buf, size_t len) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < len) {
        ssize_t r = read(fd, p + got, len - got);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) return -1;
        got += (size_t)r;
    }
    return 0;
}

static int write_all(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < len) {
        ssize_t w = write(fd, p + sent, len - sent);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (w == 0) return -1;
        sent += (size_t)w;
    }
    return 0;
}

static int send_vsock_frame(int fd, uint8_t op, const void *payload, uint32_t len) {
    uint8_t hdr[5];
    hdr[0] = op;
    uint32_t net_len = htonl(len);
    memcpy(hdr + 1, &net_len, 4);
    if (write_all(fd, hdr, 5) != 0) return -1;
    if (len > 0 && payload != NULL) {
        if (write_all(fd, payload, len) != 0) return -1;
    }
    return 0;
}

static int send_vsock_exec_resp(int fd, int32_t rc, const uint8_t *out, size_t out_len) {
    uint8_t hdr[9];
    hdr[0] = RESP_EXEC;
    uint32_t total_len = (uint32_t)(4 + out_len);
    uint32_t net_len = htonl(total_len);
    uint32_t net_rc = htonl((uint32_t)rc);
    memcpy(hdr + 1, &net_len, 4);
    memcpy(hdr + 5, &net_rc, 4);
    if (write_all(fd, hdr, 9) != 0) return -1;
    if (out_len > 0 && out != NULL) {
        if (write_all(fd, out, out_len) != 0) return -1;
    }
    return 0;
}

static int handle_vsock_ws_put(const uint8_t *payload, uint32_t len) {
    if (len < 2) return -1;
    uint16_t net_rlen = 0;
    memcpy(&net_rlen, payload, 2);
    uint16_t rlen = ntohs(net_rlen);
    if (rlen == 0 || rlen >= 240 || (uint32_t)(2 + rlen) > len) return -1;
    char rel[256];
    memcpy(rel, payload + 2, rlen);
    rel[rlen] = '\0';
    if (memchr(rel, '\0', rlen) != NULL || !valid_relpath(rel)) return -1;

    uint32_t data_len = len - 2 - rlen;
    if (g_ws_in_bytes + (size_t)data_len > MAX_WS_BYTES_VSOCK) return -1;

    char full[512];
    int written = snprintf(full, sizeof(full), "%s/%s", WS_ROOT, rel);
    if (written <= 0 || (size_t)written >= sizeof(full) || mkdir_parents(full) != 0) return -1;

    int fd = open(full, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0644);
    if (fd < 0) return -1;
    int rc = 0;
    if (data_len > 0) {
        if (write_all(fd, payload + 2 + rlen, data_len) != 0) rc = -1;
    }
    close(fd);
    if (rc == 0) g_ws_in_bytes += (size_t)data_len;
    return rc;
}

static int sync_walk_vsock(int cfd, const char *abs_dir, const char *rel_prefix, size_t *files_sent, size_t *bytes_sent) {
    DIR *d = opendir(abs_dir);
    if (!d) return 0;
    struct dirent *ent;
    int rc = 0;
    while ((ent = readdir(d)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
        char child_abs[512];
        char child_rel[256];
        int na = snprintf(child_abs, sizeof(child_abs), "%s/%s", abs_dir, ent->d_name);
        int nr = rel_prefix[0]
            ? snprintf(child_rel, sizeof(child_rel), "%s/%s", rel_prefix, ent->d_name)
            : snprintf(child_rel, sizeof(child_rel), "%s", ent->d_name);
        if (na <= 0 || (size_t)na >= sizeof(child_abs) || nr <= 0 || (size_t)nr >= sizeof(child_rel)) continue;

        struct stat st;
        if (lstat(child_abs, &st) != 0) continue;
        if (S_ISDIR(st.st_mode)) {
            if (sync_walk_vsock(cfd, child_abs, child_rel, files_sent, bytes_sent) != 0) {
                rc = -1;
                break;
            }
        } else if (S_ISREG(st.st_mode)) {
            if (*files_sent >= MAX_WS_FILES_VSOCK) continue;
            size_t fsz = (size_t)st.st_size;
            if (*bytes_sent + fsz > MAX_WS_BYTES_VSOCK) continue;
            int fd = open(child_abs, O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
            if (fd < 0) continue;
            uint8_t *fbuf = fsz > 0 ? malloc(fsz) : NULL;
            size_t got = 0;
            if (fbuf) {
                while (got < fsz) {
                    ssize_t r = read(fd, fbuf + got, fsz - got);
                    if (r < 0 && errno == EINTR) continue;
                    if (r <= 0) break;
                    got += (size_t)r;
                }
            }
            close(fd);

            uint16_t rlen = (uint16_t)strlen(child_rel);
            uint32_t frame_len = (uint32_t)(2 + rlen + got);
            uint8_t hdr[7];
            hdr[0] = RESP_WS_FILE;
            uint32_t net_flen = htonl(frame_len);
            uint16_t net_rlen = htons(rlen);
            memcpy(hdr + 1, &net_flen, 4);
            memcpy(hdr + 5, &net_rlen, 2);
            if (write_all(cfd, hdr, 7) != 0 ||
                write_all(cfd, child_rel, rlen) != 0 ||
                (got > 0 && fbuf && write_all(cfd, fbuf, got) != 0)) {
                free(fbuf);
                rc = -1;
                break;
            }
            free(fbuf);
            (*files_sent)++;
            *bytes_sent += got;
        }
    }
    closedir(d);
    return rc;
}

static void handle_vsock_client(int cfd) {
    g_ws_in_bytes = 0;
    for (;;) {
        uint8_t hdr[5];
        if (read_exact(cfd, hdr, 5) != 0) break;
        uint8_t op = hdr[0];
        uint32_t net_len = 0;
        memcpy(&net_len, hdr + 1, 4);
        uint32_t len = ntohl(net_len);
        if (len > MAX_FRAME_IN) {
            (void)send_vsock_frame(cfd, RESP_ERR, NULL, 0);
            break;
        }

        uint8_t *payload = NULL;
        if (len > 0) {
            payload = malloc((size_t)len + 2);
            if (!payload) {
                (void)send_vsock_frame(cfd, RESP_ERR, NULL, 0);
                break;
            }
            if (read_exact(cfd, payload, len) != 0) {
                free(payload);
                break;
            }
            payload[len] = '\0';
        }

        int send_rc = 0;
        if (op == OP_EXEC) {
            uint8_t *out_buf = NULL;
            size_t out_len = 0;
            int rc = payload ? run_exec_raw(payload, len, MAX_OUT_VSOCK, &out_buf, &out_len) : 64;
            send_rc = send_vsock_exec_resp(cfd, rc, out_buf, out_len);
            free(out_buf);
        } else if (op == OP_WS_MOUNT_RO) {
            send_rc = send_vsock_frame(cfd, do_ws_mount(0) == 0 ? RESP_OK : RESP_ERR, NULL, 0);
        } else if (op == OP_WS_MOUNT_RW) {
            send_rc = send_vsock_frame(cfd, do_ws_mount(1) == 0 ? RESP_OK : RESP_ERR, NULL, 0);
        } else if (op == OP_WS_UMOUNT) {
            send_rc = send_vsock_frame(cfd, do_ws_umount() == 0 ? RESP_OK : RESP_ERR, NULL, 0);
        } else if (op == OP_WS_PUT) {
            int put_ok = (payload != NULL) ? handle_vsock_ws_put(payload, len) : -1;
            send_rc = send_vsock_frame(cfd, put_ok == 0 ? RESP_OK : RESP_ERR, NULL, 0);
        } else if (op == OP_WS_SYNC) {
            size_t files_sent = 0, bytes_sent = 0;
            if (sync_walk_vsock(cfd, WS_ROOT, "", &files_sent, &bytes_sent) == 0) {
                send_rc = send_vsock_frame(cfd, RESP_WS_DONE, NULL, 0);
            } else {
                send_rc = -1;
            }
        } else if (op == OP_PING) {
            static const char ver[] = "VSOCK_V1";
            send_rc = send_vsock_frame(cfd, RESP_OK, ver, (uint32_t)(sizeof(ver) - 1));
        } else if (op == OP_SEED_RNG) {
            int ok = (payload != NULL) ? do_seed_rng(payload, len) : -1;
            send_rc = send_vsock_frame(cfd, ok == 0 ? RESP_OK : RESP_ERR, NULL, 0);
        } else if (op == OP_SET_TIME) {
            int ok = (payload != NULL) ? do_set_time(payload, len) : -1;
            send_rc = send_vsock_frame(cfd, ok == 0 ? RESP_OK : RESP_ERR, NULL, 0);
        } else if (op == OP_EGRESS_PROXY_ON) {
            uint16_t tport = MANDALA_EGRESS_HTTP_PORT;
            uint32_t vport = MANDALA_EGRESS_VSOCK_PORT;
            int valid = 1;
            if (len == 6 && payload != NULL) {
                uint16_t nt = 0;
                uint32_t nv = 0;
                memcpy(&nt, payload, 2);
                memcpy(&nv, payload + 2, 4);
                tport = ntohs(nt);
                vport = ntohl(nv);
            } else if (len != 0) {
                valid = 0;
            }
            int ok = valid ? start_egress_proxy(tport, vport) : -1;
            send_rc = send_vsock_frame(cfd, ok == 0 ? RESP_OK : RESP_ERR, NULL, 0);
        } else {
            send_rc = send_vsock_frame(cfd, RESP_ERR, NULL, 0);
        }

        free(payload);
        if (send_rc != 0) break;
    }
    stop_egress_proxy();
}

static int init_vsock_listener(void) {
    int fd = socket(AF_VSOCK, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct sockaddr_vm addr;
    memset(&addr, 0, sizeof(addr));
    addr.svm_family = AF_VSOCK;
    addr.svm_cid = VMADDR_CID_ANY;
    addr.svm_port = MANDALA_VSOCK_PORT;
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0 || listen(fd, 8) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

int main(void) {
    mount("devtmpfs", "/dev", "devtmpfs", 0, NULL);
    mount("proc", "/proc", "proc", 0, NULL);
    mount("sysfs", "/sys", "sysfs", 0, NULL);
    mount("tmpfs", "/tmp", "tmpfs", 0, "size=64m");
    mount("tmpfs", WS_ROOT, "tmpfs", 0, "size=64m");

    /* Mount optional shared read-only toolchain.ext4 drive (/dev/vdc -> /usr) */
    (void)mkdir("/usr", 0755);
    (void)mount("/dev/vdc", "/usr", "ext4", MS_RDONLY | MS_NOATIME, NULL);

    struct termios tio;
    if (tcgetattr(STDIN_FILENO, &tio) == 0) {
        tio.c_lflag &= (tcflag_t)~(ECHO | ECHOE | ECHOK | ECHONL);
        tcsetattr(STDIN_FILENO, TCSANOW, &tio);
    }

    int vsock_fd = init_vsock_listener();

    fputs("MANDALA_FC_READY\n", stdout);
    fflush(stdout);

    static char line[MAX_LINE];
    struct pollfd pfds[2];
    for (;;) {
        int nfds = 0;
        pfds[nfds].fd = STDIN_FILENO;
        pfds[nfds].events = POLLIN;
        pfds[nfds].revents = 0;
        nfds++;
        if (vsock_fd >= 0) {
            pfds[nfds].fd = vsock_fd;
            pfds[nfds].events = POLLIN;
            pfds[nfds].revents = 0;
            nfds++;
        }

        int prc = poll(pfds, (nfds_t)nfds, -1);
        if (prc < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (vsock_fd >= 0 && (pfds[1].revents & POLLIN)) {
            int cfd = accept4(vsock_fd, NULL, NULL, SOCK_CLOEXEC);
            if (cfd >= 0) {
                handle_vsock_client(cfd);
                close(cfd);
            }
        }
        if (pfds[0].revents & (POLLIN | POLLHUP)) {
            if (fgets(line, sizeof(line), stdin) == NULL) break;
            handle_serial_line(line);
        }
    }
    if (vsock_fd >= 0) close(vsock_fd);
    return 0;
}
