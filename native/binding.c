#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#elif !defined(_WIN32)
#define _POSIX_C_SOURCE 200809L
#endif
#include <limits.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <openssl/rand.h>
#ifdef _WIN32
#include <windows.h>
#include <io.h>
#include <fcntl.h>
#include <sys/stat.h>
#else
#include <unistd.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/uio.h>
#include <time.h>
#ifdef __APPLE__
#include <libproc.h>
#endif
#endif

/* The lock file stays in place across switches. Each record is a generation
   followed by a digest of the active profile, or a dash during a switch. */
static int binding = -1;
static char current[100];
static char seen[100];

static int lock_binding(void)
{
#ifdef _WIN32
  OVERLAPPED ov = {0};
  return LockFileEx((HANDLE)_get_osfhandle(binding), LOCKFILE_EXCLUSIVE_LOCK,
                    0, 1, 0, &ov) != 0;
#else
  int r;
  do { r = flock(binding, LOCK_EX); } while (r < 0 && errno == EINTR);
  return r == 0;
#endif
}

static void unlock_binding(void)
{
#ifdef _WIN32
  OVERLAPPED ov = {0};
  UnlockFileEx((HANDLE)_get_osfhandle(binding), 0, 1, 0, &ov);
#else
  flock(binding, LOCK_UN);
#endif
}

static unsigned long long birth(unsigned long pid)
{
#ifdef _WIN32
  HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
  FILETIME b, e, k, u;
  if (!h) return 0;
  BOOL ok = GetProcessTimes(h, &b, &e, &k, &u);
  CloseHandle(h);
  return ok ? ((unsigned long long)b.dwHighDateTime << 32) | b.dwLowDateTime : 0;
#elif defined(__APPLE__)
  struct proc_bsdinfo info;
  if (proc_pidinfo((int)pid, PROC_PIDTBSDINFO, 0, &info, sizeof info) != sizeof info)
    return 0;
  return info.pbi_start_tvsec * 1000000ULL + info.pbi_start_tvusec;
#else
  char path[64], line[4096];
  snprintf(path, sizeof path, "/proc/%lu/stat", pid);
  FILE *f = fopen(path, "r");
  if (!f) return 0;
  int ok = fgets(line, sizeof line, f) != NULL;
  fclose(f);
  char *p = ok ? strrchr(line, ')') : NULL;
  for (int i = 2; p && i < 22; i++) p = strchr(p + 1, ' ');
  return p ? strtoull(p + 1, NULL, 10) : 0;
#endif
}

int zml_bind_open(const char *dir, const char *owner)
{
  if (!*owner || strspn(owner, "0123456789") != strlen(owner)) return 0;
  unsigned long pid = strtoul(owner, NULL, 10);
  if (!pid || pid > 0x7fffffffUL) return 0;
  unsigned long long stamp = birth(pid);
  if (!stamp) return 0;
  size_t size = strlen(dir) + 80;
  char *path = malloc(size);
  if (!path) return 0;
  snprintf(path, size, "%s/%lu-%llu", dir, pid, stamp);
#ifdef _WIN32
  int count = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, NULL, 0);
  wchar_t *wide = count ? malloc((size_t)count * sizeof *wide) : NULL;
  if (wide && MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, count))
    binding = _wopen(wide, _O_CREAT | _O_RDWR | _O_BINARY | _O_NOINHERIT,
                     _S_IREAD | _S_IWRITE);
  free(wide);
#else
  binding = open(path, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
#endif
  free(path);
  return binding >= 0;
}

static int load(void)
{
#ifdef _WIN32
  if (_lseek(binding, 0, SEEK_SET) < 0) return 0;
  int n = _read(binding, current, sizeof current - 1);
#else
  ssize_t n = pread(binding, current, sizeof current - 1, 0);
#endif
  if (n < 0) return 0;
  current[n] = 0;
  return n == 0 || ((n == 97 || n == 34) && current[32] == ' ' &&
    strspn(current, "0123456789abcdef") == 32 &&
    ((n == 34 && current[33] == '-') ||
     (n == 97 && strspn(current + 33, "0123456789abcdef") == 64)));
}

int zml_bind_set(const char *digest, int start)
{
  if (!lock_binding()) return 0;
  int ok = load();
  if (!ok && !start) goto done;
  const char *id = ok && current[0] ? current + 33 : "";
  if (start ? strcmp(id, digest) == 0 : strcmp(id, digest) != 0) goto done;
  unsigned char random[16];
  ok = RAND_bytes(random, sizeof random) == 1;
  if (!ok) goto done;
  for (unsigned i = 0; i < sizeof random; i++)
    snprintf(current + 2*i, 3, "%02x", random[i]);
  snprintf(current + 32, sizeof current - 32, " %s", start ? digest : "-");
  size_t n = strlen(current);
#ifdef _WIN32
  ok = _lseek(binding, 0, SEEK_SET) == 0 &&
       _write(binding, current, (unsigned)n) == (int)n &&
       _chsize_s(binding, n) == 0;
#else
  ok = pwrite(binding, current, n, 0) == (ssize_t)n && ftruncate(binding, n) == 0;
#endif
done:
  unlock_binding();
  return ok;
}

const char *zml_bind_select(void)
{
  seen[0] = 0;
  if (lock_binding()) {
    if (load()) memcpy(seen, current, sizeof seen);
    unlock_binding();
  }
  return seen[0] && seen[33] != '-' ? seen + 33 : "";
}

int zml_bind_changed(void)
{
  if (binding < 0) return 0;
  if (!lock_binding()) return 1;
  int changed = !load() || strcmp(current, seen) != 0;
  unlock_binding();
  return changed;
}

int zml_binding_stale(const char *name)
{
  char *dash, *end;
  unsigned long pid = strtoul(name, &dash, 10);
  if (!pid || pid > 0x7fffffffUL || *dash != '-') return 0;
  unsigned long long stamp = strtoull(dash + 1, &end, 10);
  if (!stamp || *end) return 0;
  unsigned long long live = birth(pid);
  if (live) return live != stamp;
#ifdef _WIN32
  return GetLastError() == ERROR_INVALID_PARAMETER;
#else
  return errno == ESRCH || errno == ENOENT;
#endif
}

void zml_write_line(int diagnostic, const char *text);

#ifdef _WIN32
int zml_pipe_try_write(const char *line, DWORD size);
#endif

int zml_bind_notice(const char *text)
{
  if (binding < 0) return 0;
  /* Each monitor has one stdout writer. Wait outside the binding lock for
     space for an entire notice so a stalled reader cannot stall a switch. */
  size_t length = strlen(text);
#ifdef _WIN32
  if (length > MAXDWORD - 2) exit(1);
  char *line = malloc(length + 2);
  if (!line) exit(1);
  memcpy(line, text, length);
  memcpy(line + length, "\r\n", 2);
#else
  int flags = fcntl(STDOUT_FILENO, F_GETFL);
  if (flags < 0 || fcntl(STDOUT_FILENO, F_SETFL, flags | O_NONBLOCK) < 0)
    exit(1);
#endif
  for (;;) {
    if (!lock_binding()) break;
    if (!load() || !seen[0] || strcmp(current, seen) != 0) {
      unlock_binding();
      break;
    }
#ifdef _WIN32
    int ready = zml_pipe_try_write(line, (DWORD)length + 2);
#else
    struct iovec line[] = {{(void *)text, length}, {(void *)"\n", 1}};
    ssize_t n;
    do { n = writev(STDOUT_FILENO, line, 2); } while (n < 0 && errno == EINTR);
    if (n < 0 && errno == EPIPE) _exit(0);
    int ready = n == (ssize_t)(length + 1) ? 1 :
      (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK) ? 0 : -1);
#endif
    unlock_binding();
    if (ready < 0) {
      fputs("Zulip mention listener stopped. Cannot write a complete notice.\n", stderr);
      exit(1);
    }
    if (ready != 0) break;
#ifdef _WIN32
    Sleep(20);
#else
    struct timespec delay = {0, 20000000};
    nanosleep(&delay, NULL);
#endif
  }
#ifdef _WIN32
  free(line);
#endif
  return 1;
}

int zml_bound(void) { return binding >= 0; }
