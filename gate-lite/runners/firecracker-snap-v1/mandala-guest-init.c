/* mandala-guest-init.c — Minimal static PID 1 execvp agent for Firecracker microVMs.
 *
 * Protocol over console ttyS0 (echo disabled, zero shell interpolation):
 *   1. Guest mounts /proc and /sys, prints "MANDALA_FC_READY\n", and blocks on stdin.
 *      (Host pauses the microVM here and captures vmstate.snap + mem.snap.)
 *   2. After LoadSnapshot resume, host writes:
 *        MANDALA_EXEC <hex(argv0\0argv1\0...)>\n
 *   3. Guest decodes argv, runs fork()+execvp(argv[0], argv) directly (no shell),
 *      captures stdout+stderr up to 1 MiB, and emits:
 *        MANDALA_OUT <hex(output)>\n
 *        MANDALA_EXIT <exit_code>\n
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <termios.h>
#include <unistd.h>

#define MAX_LINE 65536
#define MAX_ARGS 256
#define MAX_OUT  (1024 * 1024)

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

static void print_hex_line(const char *prefix, const uint8_t *buf, size_t len) {
    static const char HEX[] = "0123456789abcdef";
    fputs(prefix, stdout);
    for (size_t i = 0; i < len; i++) {
        fputc(HEX[(buf[i] >> 4) & 0xf], stdout);
        fputc(HEX[buf[i] & 0xf], stdout);
    }
    fputc('\n', stdout);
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
    mount("proc", "/proc", "proc", 0, NULL);
    mount("sysfs", "/sys", "sysfs", 0, NULL);
    mount("tmpfs", "/tmp", "tmpfs", 0, "size=16m");
    mount("tmpfs", "/workspace", "tmpfs", 0, "size=16m");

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
        }
    }
    return 0;
}
