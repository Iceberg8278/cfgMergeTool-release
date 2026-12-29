/* Run-Linux 的源码。文件管理器双击只能直接运行二进制程序，脚本会被当文本打开，所以用它转去执行 launcher/start.sh。
 * 编译：gcc -Os -static -nostdlib -ffreestanding -fno-stack-protector -fno-pie -no-pie -s -Wl,--build-id=none -o Run-Linux launcher/start-linux.c */
static long sys(long n, long a, long b, long c) {
    long r;
    __asm__ volatile("syscall" : "=a"(r) : "a"(n), "D"(a), "S"(b), "d"(c) : "rcx", "r11", "memory");
    return r;
}

__attribute__((used)) void start(long *sp) {
    static char path[8192];
    static const char tail[] = "/launcher/start.sh", err[] = "Run-Linux: launcher/start.sh not found\n";
    long argc = sp[0], n = sys(89, (long)"/proc/self/exe", (long)path, 4096);   /* readlink */
    char **argv = (char **)(sp + 1), **envp = argv + argc + 1, **args = (char **)__builtin_alloca((argc + 2) * sizeof *args);
    while (n > 0 && path[n - 1] != '/') n--;
    if (n > 0 && argc > 0) {
        for (unsigned i = 0; i < sizeof tail; i++) path[n - 1 + i] = tail[i];
        args[0] = "sh";
        args[1] = path;
        for (long i = 1; i <= argc; i++) args[i + 1] = argv[i];                   /* 含结尾的空指针 */
        sys(59, (long)"/bin/sh", (long)args, (long)envp);                         /* execve */
    }
    sys(1, 2, (long)err, sizeof err - 1);
    sys(60, 127, 0, 0);
}

__asm__(".globl _start\n_start:\n mov %rsp,%rdi\n and $-16,%rsp\n call start\n");
