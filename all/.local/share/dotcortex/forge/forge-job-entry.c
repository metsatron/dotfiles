/* forge-job-entry: static exec bridge for the sandbox shells.
   Replaces a job shell with "python3 -I /run/forge-job/helper.py" and strips
   loader-hijack variables and the internal invocation argument; it must be
   static and freestanding so it needs no libc or dynamic loader in the job. */
static int starts(const char *s, const char *p) {
    while (*p) if (*s++ != *p++) return 0;
    return 1;
}

static int hostile(const char *s) {
    return (s[0] == 'L' && s[1] == 'D' && s[2] == '_') ||
        starts(s, "GLIBC_TUNABLES=") || starts(s, "GCONV_PATH=") ||
        starts(s, "BASH_ENV=") || starts(s, "ENV=") ||
        starts(s, "__forge_job_invoked=");
}

static long syscall3(long n, long a, long b, long c) {
    long r;
    __asm__ volatile("syscall" : "=a"(r) : "a"(n), "D"(a), "S"(b), "d"(c) : "rcx", "r11", "memory");
    return r;
}

static char tag[420];
static char *nargv[4096];
static char *nenvp[4096];

void entry(long argc, char **argv, char **envp) {
    char *ap = (argc > 0 && argv[0]) ? argv[0] : "";
    char *base = ap;
    for (char *p = ap; *p; p++) if (*p == '/') base = p + 1;
    char *d = tag;
    const char *p = "__forge_job_invoked=";
    while (*p) *d++ = *p++;
    while (*base && d < tag + sizeof(tag) - 1) *d++ = *base++;
    *d = 0;
    nargv[0] = "/usr/bin/python3";
    nargv[1] = "-I";
    nargv[2] = "/run/forge-job/helper.py";
    nargv[3] = tag;
    long na = 4;
    for (long i = 1; i < argc && na < 4095; i++) nargv[na++] = argv[i];
    nargv[na] = 0;
    long ne = 0;
    for (long i = 0; envp && envp[i] && ne < 4095; i++)
        if (!hostile(envp[i])) nenvp[ne++] = envp[i];
    nenvp[ne] = 0;
    if (syscall3(59, (long)"/usr/bin/python3", (long)nargv, (long)nenvp) < 0) {
        static const char msg[] = "forge-job-entry: exec failed\n";
        syscall3(1, 2, (long)msg, sizeof(msg) - 1);
        syscall3(60, 127, 0, 0);
    }
}

__asm__(
".global _start\n"
"_start:\n"
"mov (%rsp),%rdi\n"
"lea 8(%rsp),%rsi\n"
"lea 16(%rsp,%rdi,8),%rdx\n"
"call entry\n"
"ud2\n");
