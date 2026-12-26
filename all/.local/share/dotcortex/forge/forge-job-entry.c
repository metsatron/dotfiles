/* forge-job-entry: static exec bridge for the sandbox shells.
   Replaces a job shell with "python3 -I /run/forge-job/helper.py" and strips
   loader-hijack variables and the internal invocation argument; it must be
   static and freestanding so it needs no libc or dynamic loader in the job.
   It refuses before starting anything when the argument, variable or shell
   name limits are exceeded instead of silently cutting the command short. */
static const char prefix[] = "__forge_job_invoked=";
static const char too_many_arguments[] = "forge-job-entry: too many arguments\n";
static const char too_many_variables[] = "forge-job-entry: too many variables\n";
static const char name_too_long[] = "forge-job-entry: shell name too long\n";

static int starts(const char *s, const char *p) {
    while (*p) if (*s++ != *p++) return 0;
    return 1;
}

static int hostile(const char *s) {
    if (s[0] == 'L' && s[1] != 0 && s[1] == 'D' && s[2] != 0 && s[2] == '_')
        return 1;
    return starts(s, "GLIBC_TUNABLES=") || starts(s, "GCONV_PATH=") ||
        starts(s, "BASH_ENV=") || starts(s, "ENV=") || starts(s, prefix);
}

static long syscall3(long n, long a, long b, long c) {
    long r;
    __asm__ volatile("syscall" : "=a"(r) : "a"(n), "D"(a), "S"(b), "d"(c) : "rcx", "r11", "memory");
    return r;
}

static void fail(const char *msg, long len, long code) {
    syscall3(1, 2, (long)msg, len);
    syscall3(60, code, 0, 0);
    for (;;) {}
}

static char tag[420];
static char *nargv[4096];
static char *nenvp[4096];

void entry(long argc, char **argv, char **envp) {
    long user_args = argc > 0 ? argc - 1 : 0;
    if (user_args > 4091)
        fail(too_many_arguments, sizeof(too_many_arguments) - 1, 121);
    long ne = 0;
    for (long i = 0; envp && envp[i]; i++)
        if (!hostile(envp[i])) ne++;
    if (ne > 4095)
        fail(too_many_variables, sizeof(too_many_variables) - 1, 122);
    char *ap = (argc > 0 && argv[0]) ? argv[0] : "";
    char *base = ap;
    for (char *p = ap; *p; p++) if (*p == '/') base = p + 1;
    long prefix_len = 0;
    while (prefix[prefix_len]) prefix_len++;
    long base_len = 0;
    while (base[base_len]) base_len++;
    if (prefix_len + base_len > (long)sizeof(tag) - 1)
        fail(name_too_long, sizeof(name_too_long) - 1, 123);
    char *d = tag;
    const char *p = prefix;
    while (*p) *d++ = *p++;
    while (*base) *d++ = *base++;
    *d = 0;
    nargv[0] = "/usr/bin/python3";
    nargv[1] = "-I";
    nargv[2] = "/run/forge-job/helper.py";
    nargv[3] = tag;
    long na = 4;
    for (long i = 1; i < argc; i++) nargv[na++] = argv[i];
    nargv[na] = 0;
    long ei = 0;
    for (long i = 0; envp && envp[i]; i++)
        if (!hostile(envp[i])) nenvp[ei++] = envp[i];
    nenvp[ei] = 0;
    if (syscall3(59, (long)"/usr/bin/python3", (long)nargv, (long)nenvp) < 0) {
        static const char msg[] = "forge-job-entry: exec failed\n";
        fail(msg, sizeof(msg) - 1, 127);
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
