// No shell or filesystem RPC. One host connection uploads indexed byte strings,
// then may request individual entries until it disconnects. All integers are u32 BE.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <linux/vm_sockets.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <sys/reboot.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

#define REQUIRE(x) do { if (!(x)) _exit(111); } while (0)
#define CAPACITY (64u << 20)
#define FILES 10000u

static void transfer(int fd, void *buffer, size_t n, int sending) {
#ifdef BLASTDOOR_TEST
    if (sending) fd = STDOUT_FILENO;
#endif
    char *p = buffer;
    while (n) {
        ssize_t len = sending ? write(fd, p, n) : read(fd, p, n);
        if (len < 0 && errno == EINTR) continue;
        REQUIRE(len > 0);
        p += len;
        n -= len;
    }
}

static uint32_t number(int fd) {
    uint32_t v;
    transfer(fd, &v, sizeof v, 0);
    return ntohl(v);
}

static void serve(int fd, char *data) {
    uint32_t ends[FILES + 1] = {0};
    transfer(fd, "BLASTDOOR1", sizeof("BLASTDOOR1") - 1, 1);
    uint32_t count = number(fd);
    REQUIRE(count && count <= FILES);
    for (uint32_t i = 0; i < count; ++i) {
        uint32_t n = number(fd);
        REQUIRE(n <= CAPACITY - ends[i]);
        transfer(fd, data + ends[i], n, 0);
        ends[i + 1] = ends[i] + n;
    }
    REQUIRE(!mprotect(data, CAPACITY, PROT_READ));
    transfer(fd, "READY", 5, 1);
    for (;;) {
        uint32_t i = number(fd);
        if (i == UINT32_MAX) _exit(0);
        REQUIRE(i < count);
        uint32_t n = ends[i + 1] - ends[i];
        uint32_t be = htonl(n);
        transfer(fd, &be, sizeof be, 1);
        transfer(fd, data + ends[i], n, 1);
    }
}

#define OK(call) BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_##call, 0, 1), BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW)
static void restrict_calls(void) {
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, nr)),
        OK(read), OK(write), OK(exit), OK(exit_group), OK(rt_sigreturn),
        // The only permission change allowed is removing write access.
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, SYS_mprotect, 0, 3),
        BPF_STMT(BPF_LD|BPF_W|BPF_ABS, offsetof(struct seccomp_data, args[2])),
        BPF_JUMP(BPF_JMP|BPF_JEQ|BPF_K, PROT_READ, 0, 1),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_RET|BPF_K, SECCOMP_RET_ERRNO|EPERM)
    };
    struct sock_fprog prog = {sizeof filter / sizeof *filter, filter};
    REQUIRE(!prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0));
    REQUIRE(!prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog));
    REQUIRE(socket(AF_INET, SOCK_STREAM, 0) < 0 && errno == EPERM);
    REQUIRE(openat(AT_FDCWD, "/", O_RDONLY) < 0 && errno == EPERM);
}

int main(void) {
#ifdef BLASTDOOR_TEST
    // Test the real protocol and syscall filter over stdin and stdout.
    int fd = 0;
#else
    REQUIRE(getpid() == 1 && geteuid() == 0);
    REQUIRE(!close_range(0, ~0U, 0));
    pid_t child = fork();
    REQUIRE(child >= 0);
    if (child) {
        int status;
        waitpid(child, &status, 0);
        reboot(RB_AUTOBOOT);
        _exit(1);
    }
    REQUIRE(!setrlimit(RLIMIT_CORE, &(struct rlimit){0, 0}));
    REQUIRE(!setgroups(0, NULL));
    for (int i = 0;; ++i) {
        if (!prctl(PR_CAPBSET_DROP, i, 0, 0, 0)) continue;
        REQUIRE(i > 0 && errno == EINVAL);
        break;
    }
    REQUIRE(!setresgid(65534, 65534, 65534) && !setresuid(65534, 65534, 65534));
    REQUIRE(getuid() == 65534 && getgid() == 65534);
    int listener = socket(AF_VSOCK, SOCK_STREAM, 0);
    REQUIRE(listener >= 0);
    struct sockaddr_vm addr = {.svm_family=AF_VSOCK, .svm_port=4050, .svm_cid=VMADDR_CID_ANY};
    REQUIRE(!bind(listener, (struct sockaddr *)&addr, sizeof addr));
    REQUIRE(!listen(listener, 1));
    socklen_t size = sizeof addr;
    int fd = accept(listener, (struct sockaddr *)&addr, &size);
    REQUIRE(fd >= 0 && addr.svm_cid == VMADDR_CID_HOST);
    REQUIRE(!close(listener));
#endif
    char *data = mmap(NULL, CAPACITY, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    REQUIRE(data != MAP_FAILED);
    restrict_calls();
    serve(fd, data);
}
