/* mandala-guest-init.c — Minimal static PID 1 execvp + stateful workspace agent for Firecracker microVMs.
 *
 * Protocol over console ttyS0 (echo disabled, zero shell interpolation, <2.4 KiB frames under N_TTY 4096B):
 *   1. Guest mounts /proc, /sys, /tmp, /workspace, prints "MANDALA_FC_READY\n", and blocks on stdin.
 *      (Host pauses the microVM here and captures vmstate.snap + mem.snap.)
 *   2. Optional workspace ingress (before MANDALA_EXEC):
 *        MANDALA_WS_BEGIN <hex(relpath)>\n   -> MANDALA_WS_OK\n | MANDALA_WS_ERR\n
 *        MANDALA_WS_CHUNK <hex(bytes<=1024)>\n -> MANDALA_WS_OK\n | MANDALA_WS_ERR\n
 *        MANDALA_WS_END\n                     -> MANDALA_WS_OK\n
 *   3. Command execution (runs with cwd=/workspace, zero shell):
 *        MANDALA_EXEC <hex(argv0\0argv1\0...)>\n
 *      Emits:
 *        MANDALA_OUT <hex(output)>\n
 *        MANDALA_EXIT <exit_code>\n
 *   4. Optional workspace egress (sent by host only when rw=true):
 *        MANDALA_WS_SYNC\n
 *      Emits regular files under /workspace (no symlinks, bounded <= 2 MiB total):
 *        MANDALA_WS_FILE <hex(relpath)> <hex(bytes)>\n
 *        MANDALA_WS_DONE\n
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <termios.h>
#include <unistd.h>

#define MAX_LINE       65536
#define MAX_ARGS       256
#define MAX_OUT        (1024 * 1024)
#define MAX_WS_BYTES   (2 * 1024 * 1024)
#define MAX_WS_FILES   128
#define WS_ROOT        "/workspace"

static int g_ws_fd = -1;
static size_t g_ws_in_bytes = 0;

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

static void handle_ws_begin(const char *hex_rel) {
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
    g_ws_fd = open(full, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW, 0644);
    if (g_ws_fd < 0) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    fputs("MANDALA_WS_OK\n", stdout);
    fflush(stdout);
}

static void handle_ws_chunk(const char *hex_data) {
    if (g_ws_fd < 0) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    static uint8_t buf[MAX_LINE / 2 + 2];
    ssize_t n = hex_decode(hex_data, buf, sizeof(buf));
    if (n < 0 || g_ws_in_bytes + (size_t)n > MAX_WS_BYTES) {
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

static void handle_ws_end(void) {
    if (g_ws_fd >= 0) {
        close(g_ws_fd);
        g_ws_fd = -1;
    }
    fputs("MANDALA_WS_OK\n", stdout);
    fflush(stdout);
}

static void sync_walk(const char *abs_dir, const char *rel_prefix, size_t *files_sent, size_t *bytes_sent) {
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
            sync_walk(child_abs, child_rel, files_sent, bytes_sent);
        } else if (S_ISREG(st.st_mode)) {
            if (*files_sent >= MAX_WS_FILES) continue;
            size_t fsz = (size_t)st.st_size;
            if (*bytes_sent + fsz > MAX_WS_BYTES) continue;
            int fd = open(child_abs, O_RDONLY | O_NOFOLLOW);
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

static void handle_ws_sync(void) {
    size_t files_sent = 0;
    size_t bytes_sent = 0;
    sync_walk(WS_ROOT, "", &files_sent, &bytes_sent);
    fputs("MANDALA_WS_DONE\n", stdout);
    fflush(stdout);
}

static void handle_ws_mount(int rw) {
    (void)umount2(WS_ROOT, 0);
    unsigned long flags = MS_NOATIME | (rw ? 0UL : MS_RDONLY);
    if (mount("/dev/vdb", WS_ROOT, "ext4", flags, NULL) != 0) {
        (void)mount("tmpfs", WS_ROOT, "tmpfs", 0, "size=16m");
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    fputs("MANDALA_WS_OK\n", stdout);
    fflush(stdout);
}

static void handle_ws_umount(void) {
    sync();
    if (umount2(WS_ROOT, 0) != 0) {
        fputs("MANDALA_WS_ERR\n", stdout);
        fflush(stdout);
        return;
    }
    fputs("MANDALA_WS_OK\n", stdout);
    fflush(stdout);
}

static void handle_exec(const char *hex_payload) {
    static uint8_t raw[MAX_LINE / 2 + 2];
    ssize_t n = hex_decode(hex_payload, raw, sizeof(raw) - 2);
    if (n <= 0) {
        fputs("MANDALA_OUT \nMANDALA_EXIT 64\n", stdout);
        fflush(stdout);
        return;
    }
    raw[n] = '\0';

    char *argv[MAX_ARGS + 1];
    int argc = 0;
    size_t pos = 0;
    while (pos < (size_t)n && argc < MAX_ARGS) {
        argv[argc++] = (char *)&raw[pos];
        while (pos < (size_t)n && raw[pos] != '\0') pos++;
        pos++;
    }
    argv[argc] = NULL;
    if (argc == 0 || argv[0][0] == '\0') {
        fputs("MANDALA_OUT \nMANDALA_EXIT 64\n", stdout);
        fflush(stdout);
        return;
    }

    int pfd[2];
    if (pipe(pfd) != 0) {
        fputs("MANDALA_OUT \nMANDALA_EXIT 126\n", stdout);
        fflush(stdout);
        return;
    }

    pid_t pid = fork();
    if (pid < 0) {
        close(pfd[0]);
        close(pfd[1]);
        fputs("MANDALA_OUT \nMANDALA_EXIT 126\n", stdout);
        fflush(stdout);
        return;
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
        setenv("PATH", "/bin:/sbin:/usr/bin:/usr/sbin", 1);
        execvp(argv[0], argv);
        _exit(errno == ENOENT ? 127 : 126);
    }

    close(pfd[1]);
    uint8_t *out_buf = malloc(MAX_OUT);
    size_t total = 0;
    if (out_buf) {
        while (total < MAX_OUT) {
            ssize_t r = read(pfd[0], out_buf + total, MAX_OUT - total);
            if (r <= 0) break;
            total += (size_t)r;
        }
    }
    close(pfd[0]);

    int status = 0;
    waitpid(pid, &status, 0);
    int rc = WIFEXITED(status) ? WEXITSTATUS(status) : (WIFSIGNALED(status) ? (128 + WTERMSIG(status)) : 1);

    print_hex_line("MANDALA_OUT ", out_buf ? out_buf : (const uint8_t *)"", total);
    free(out_buf);
    fprintf(stdout, "MANDALA_EXIT %d\n", rc);
    fflush(stdout);
}

int main(void) {
    mount("devtmpfs", "/dev", "devtmpfs", 0, NULL);
    mount("proc", "/proc", "proc", 0, NULL);
    mount("sysfs", "/sys", "sysfs", 0, NULL);
    mount("tmpfs", "/tmp", "tmpfs", 0, "size=16m");
    mount("tmpfs", WS_ROOT, "tmpfs", 0, "size=16m");

    struct termios tio;
    if (tcgetattr(STDIN_FILENO, &tio) == 0) {
        tio.c_lflag &= (tcflag_t)~(ECHO | ECHOE | ECHOK | ECHONL);
        tcsetattr(STDIN_FILENO, TCSANOW, &tio);
    }

    fputs("MANDALA_FC_READY\n", stdout);
    fflush(stdout);

    static char line[MAX_LINE];
    while (fgets(line, sizeof(line), stdin) != NULL) {
        if (strncmp(line, "MANDALA_EXEC ", 13) == 0) {
            handle_exec(line + 13);
        } else if (strncmp(line, "MANDALA_WS_MOUNT_RW", 19) == 0) {
            handle_ws_mount(1);
        } else if (strncmp(line, "MANDALA_WS_MOUNT_RO", 19) == 0) {
            handle_ws_mount(0);
        } else if (strncmp(line, "MANDALA_WS_UMOUNT", 17) == 0) {
            handle_ws_umount();
        } else if (strncmp(line, "MANDALA_WS_BEGIN ", 17) == 0) {
            handle_ws_begin(line + 17);
        } else if (strncmp(line, "MANDALA_WS_CHUNK ", 17) == 0) {
            handle_ws_chunk(line + 17);
        } else if (strncmp(line, "MANDALA_WS_END", 14) == 0) {
            handle_ws_end();
        } else if (strncmp(line, "MANDALA_WS_SYNC", 15) == 0) {
            handle_ws_sync();
        }
    }
    return 0;
}
