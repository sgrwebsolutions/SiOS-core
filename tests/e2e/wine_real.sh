#!/usr/bin/env bash
# Real Wine proof through SiOS open-anything (ADR 0044).
# Skips cleanly (exit 0) when Wine, mingw or bubblewrap is unavailable.
set -u
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT/src"

skip() { echo "SKIP: $*"; exit 0; }
command -v wine >/dev/null || skip "wine is not installed"
command -v x86_64-w64-mingw32-gcc >/dev/null || skip "mingw-w64 x86_64 is not installed"
command -v i686-w64-mingw32-gcc >/dev/null || skip "mingw-w64 i686 is not installed"
command -v bwrap >/dev/null || skip "bubblewrap is not installed"

WORK="$(mktemp -d /tmp/sios-wine-real.XXXXXX)"
export SIOS_HOME="$WORK/sios_home"
mkdir -p "$WORK/src" "$WORK/allowed" "$WORK/seven" "$WORK/installer" "$WORK/case"
trap 'rm -rf "$WORK"' EXIT

cat > "$WORK/src/hello.c" <<'EOF'
#include <stdio.h>
int main(int argc, char **argv) {
    const char *out = argc > 1 ? argv[1] : "hello_out.txt";
    printf("SIOS_HELLO_TOKEN_%s\n",
#if defined(__i386__)
           "X86"
#else
           "X64"
#endif
    );
    FILE *f = fopen(out, "w");
    if (!f) { printf("WRITE_FAILED\n"); return 3; }
    fprintf(f, "written-by-wine\n");
    fclose(f);
    return 0;
}
EOF
cat > "$WORK/src/gui.c" <<'EOF'
#include <windows.h>
int WINAPI WinMain(HINSTANCE h, HINSTANCE p, LPSTR cmd, int show) {
    MessageBoxA(NULL, "SiOS GUI proof window", "SiOSWineGuiProof", MB_OK);
    return 0;
}
EOF
cat > "$WORK/src/probe.c" <<'EOF'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <winsock2.h>
int main(int argc, char **argv) {
    if (argc > 1) {
        FILE *f = fopen(argv[1], "r");
        if (!f) printf("SECRET_BLOCKED\n");
        else { char buf[128]={0}; fgets(buf,sizeof buf,f); printf("SECRET_LEAKED %s\n", buf); fclose(f); }
    }
    if (argc > 3) {
        WSADATA w; WSAStartup(MAKEWORD(2,2), &w);
        SOCKET s = socket(AF_INET, SOCK_STREAM, 0);
        struct sockaddr_in a; memset(&a, 0, sizeof a);
        a.sin_family = AF_INET; a.sin_port = htons((unsigned short)atoi(argv[3]));
        a.sin_addr.s_addr = inet_addr(argv[2]);
        int rc = connect(s, (struct sockaddr*)&a, sizeof a);
        printf(rc == 0 ? "NET_CONNECTED\n" : "NET_BLOCKED\n");
        closesocket(s);
    }
    return 0;
}
EOF
cat > "$WORK/src/hog.c" <<'EOF'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
int main(int argc, char **argv) {
    size_t mb = argc > 1 ? (size_t)atoi(argv[1]) : 256;
    size_t chunk = 16*1024*1024, total = 0;
    while (total < mb*1024*1024) {
        char *p = (char*)malloc(chunk);
        if (!p) { printf("ALLOC_FAILED\n"); return 4; }
        memset(p, 1, chunk);
        total += chunk;
    }
    printf("ALLOCATED %zu MB\n", total/1048576);
    return 0;
}
EOF
cat > "$WORK/src/crash.c" <<'EOF'
int main(void) { volatile int *p = (volatile int*)0; *p = 42; return 0; }
EOF

x86_64-w64-mingw32-gcc -O2 -o "$WORK/allowed/hello64.exe" "$WORK/src/hello.c" || exit 1
i686-w64-mingw32-gcc -O2 -o "$WORK/allowed/hello32.exe" "$WORK/src/hello.c" || exit 1
x86_64-w64-mingw32-gcc -O2 -mwindows -o "$WORK/allowed/gui64.exe" "$WORK/src/gui.c" -luser32 || exit 1
x86_64-w64-mingw32-gcc -O2 -o "$WORK/case/probe64.exe" "$WORK/src/probe.c" -lws2_32 || exit 1
x86_64-w64-mingw32-gcc -O2 -o "$WORK/case/hog64.exe" "$WORK/src/hog.c" || exit 1
x86_64-w64-mingw32-gcc -O2 -o "$WORK/case/crash64.exe" "$WORK/src/crash.c" || exit 1

SEVEN_SHA="9b697f65ecc2d9b0152f5ee96d72dde522a7827690349d9307935dacf40f42ec"
SEVENR_SHA="e80db2dad715a6c5adabe292d31ed54e11f4e9b99ca349827b50573b175891bc"
CACHE="${SIOS_WINE_CACHE:-/workspace/wineproof/dl}"
fetch() {
  local name="$1" sha="$2" dest="$3"
  if [ -f "$CACHE/$name" ] && echo "$sha  $CACHE/$name" | sha256sum -c --quiet; then
    cp "$CACHE/$name" "$dest"; return 0
  fi
  curl -fsSL -o "$dest" "https://github.com/ip7z/7zip/releases/download/26.06/$name" || return 1
  echo "$sha  $dest" | sha256sum -c --quiet
}
HAVE_7Z=0
if fetch 7zr.exe "$SEVENR_SHA" "$WORK/seven/7zr.exe" && fetch 7z2606-x64.exe "$SEVEN_SHA" "$WORK/installer/7z2606-x64.exe"; then
  HAVE_7Z=1
else
  echo "NOTE: 7-Zip download unavailable or hash mismatch; skipping real 7-Zip steps"
fi

python3 - "$WORK" "$HAVE_7Z" <<'PY'
import json, os, socket, subprocess, sys, threading, time
from pathlib import Path

work = Path(sys.argv[1])
have_7z = sys.argv[2] == "1"
from sios.opener.ladder import hardened_open, undo_hardened_open, _wine_env
from sios.opener.security import sandbox_limit_backend, build_sandbox_command

results = {}
fails = []

def check(name, cond, detail=""):
    results[name] = {"ok": bool(cond), "detail": detail}
    print(("PASS" if cond else "FAIL"), name, detail)
    if not cond:
        fails.append(name)

print("wine", subprocess.run(["wine", "--version"], capture_output=True, text=True).stdout.strip())
print("limit_backend", sandbox_limit_backend())

t = time.time()
r = hardened_open(str(work/"allowed/hello64.exe"), program_args=["hello_out.txt"], timeout_s=180)
cold = time.time() - t
check("hello64", r.ok and "SIOS_HELLO_TOKEN_X64" in (r.details.get("output") or "") and (work/"allowed/hello_out.txt").is_file(),
      f"cold_first_launch_s={cold:.2f} out={(r.details.get('output') or '').strip()}")
t = time.time()
r2 = hardened_open(str(work/"allowed/hello64.exe"), program_args=["hello_out2.txt"], timeout_s=180)
second = time.time() - t
check("hello64_second", r2.ok and "SIOS_HELLO_TOKEN_X64" in (r2.details.get("output") or ""), f"second_launch_s={second:.2f}")

t = time.time()
r32 = hardened_open(str(work/"allowed/hello32.exe"), program_args=["hello32_out.txt"], timeout_s=180)
cold32 = time.time() - t
check("hello32", r32.ok and "SIOS_HELLO_TOKEN_X86" in (r32.details.get("output") or "") and (work/"allowed/hello32_out.txt").is_file(),
      f"cold_first_launch_s={cold32:.2f} out={(r32.details.get('output') or '').strip()}")

pfx = work/"pfx_init"
pfx.mkdir()
cmd = build_sandbox_command(["wine", "wineboot", "-i"], allowed_dir=work/"allowed", prefix_dir=pfx)
t = time.time()
p = subprocess.run(cmd, env=_wine_env(pfx, ""), capture_output=True, text=True, timeout=180)
init_s = time.time() - t
check("cold_prefix_init", p.returncode == 0 and (pfx/"drive_c/windows/system32/kernel32.dll").exists(), f"cold_prefix_init_s={init_s:.2f} rc={p.returncode}")

if subprocess.run(["bash", "-lc", "command -v Xvfb && command -v xdotool"], capture_output=True).returncode == 0:
    disp = ":11"
    xvfb = None
    if not Path("/tmp/.X11-unix/X11").exists():
        xvfb = subprocess.Popen(["Xvfb", disp, "-screen", "0", "1280x800x24", "-ac"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
    box = {}
    def worker():
        t0 = time.time()
        box["r"] = hardened_open(str(work/"allowed/gui64.exe"), display=disp, timeout_s=90)
        box["t"] = time.time() - t0
    th = threading.Thread(target=worker); th.start()
    seen = False
    env = {**os.environ, "DISPLAY": disp}
    deadline = time.time() + 70
    while time.time() < deadline and th.is_alive():
        out = subprocess.run(["xdotool", "search", "--name", "SiOSWineGuiProof"], env=env, capture_output=True, text=True)
        ids = out.stdout.split()
        if ids:
            seen = True
            subprocess.run(["xdotool", "windowactivate", "--sync", ids[-1], "key", "Return"], env=env, capture_output=True)
            break
        time.sleep(0.3)
    th.join(100)
    rr = box.get("r")
    check("gui_window", seen and rr is not None and rr.ok, f"elapsed_s={box.get('t', -1):.2f} strategy={getattr(rr, 'strategy', None)}")
    if xvfb:
        xvfb.terminate()
else:
    print("SKIP gui: Xvfb/xdotool missing")

if have_7z:
    (work/"seven/payload.txt").write_text("hello 7zip payload\n")
    rc = hardened_open(str(work/"seven/7zr.exe"), program_args=["a", "payload.7z", "payload.txt"], timeout_s=180)
    rx = hardened_open(str(work/"seven/7zr.exe"), program_args=["x", "-y", "-oextract", "payload.7z"], timeout_s=120)
    extracted = work/"seven/extract/payload.txt"
    check("7zr_compress_extract", rc.ok and rx.ok and extracted.is_file() and extracted.read_text() == "hello 7zip payload\n",
          (rc.details.get("output") or "")[-80:].replace("\n", " "))

    ri = hardened_open(str(work/"installer/7z2606-x64.exe"), program_args=["/S"], timeout_s=240)
    installed = Path(ri.wine_prefix)/"drive_c/Program Files/7-Zip/7z.exe"
    check("7zip_installer", ri.ok and installed.is_file(), f"prefix={ri.wine_prefix}")
    if installed.is_file():
        (installed.parent/"payload.txt").write_text("installed 7zip payload\n")
        rr = hardened_open(str(installed), program_args=["a", "installed.7z", "payload.txt"], timeout_s=120)
        check("installed_7z_runs_in_same_prefix", rr.ok and Path(rr.wine_prefix) == Path(ri.wine_prefix) and (installed.parent/"installed.7z").is_file(),
              f"prefix={rr.wine_prefix}")
    ok_u, msg = undo_hardened_open(ri.undo_id)
    check("undo_removes_prefix", ok_u and not Path(ri.wine_prefix).exists(), msg)

secret = Path.home()/"sios_wine_secret.txt"
created_secret = not secret.exists()
if created_secret:
    secret.write_text("TOP-SECRET-HOME-DATA\n")
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 18766)); srv.listen(5)
def serve():
    while True:
        try:
            c, _ = srv.accept(); c.sendall(b"hi"); c.close()
        except OSError:
            return
threading.Thread(target=serve, daemon=True).start()
host_ok = False
try:
    c = socket.create_connection(("127.0.0.1", 18766), 2); host_ok = c.recv(4) == b"hi"; c.close()
except OSError:
    pass
win_secret = "Z:" + str(secret).replace("/", "\\\\")
rp = hardened_open(str(work/"case/probe64.exe"), program_args=[win_secret, "127.0.0.1", "18766"], timeout_s=180)
out = rp.details.get("output") or ""
check("sandbox_secret_and_network_blocked", host_ok and "SECRET_BLOCKED" in out and "NET_BLOCKED" in out and "SECRET_LEAKED" not in out and not rp.network_allowed, out.strip().replace("\n", " | "))
srv.close()
if created_secret:
    secret.unlink()

small = hardened_open(str(work/"case/hog64.exe"), program_args=["64"], memory_max_mb=512, timeout_s=180)
big = hardened_open(str(work/"case/hog64.exe"), program_args=["1500"], memory_max_mb=256, timeout_s=180)
backend = sandbox_limit_backend()
if backend in ("cgroup-v2", "systemd-run"):
    check("cgroup_memory_limit", small.ok and "ALLOCATED 64 MB" in (small.details.get("output") or "") and not big.ok,
          f"backend={backend} big_strategy={big.strategy} reply={big.reply[:180]}")
else:
    print("NOTE: no cgroup backend; memory limit backend is", backend)

cr = hardened_open(str(work/"case/crash64.exe"), timeout_s=180)
check("crash_fallback", (not cr.ok) and len(cr.tried) >= 2 and "still could not start" in cr.reply, f"tried={cr.tried} reply={cr.reply[:240]}")

print("TIMINGS", json.dumps({
    "cold_prefix_init_s": round(init_s, 2),
    "first_launch_x64_s": round(cold, 2),
    "second_launch_x64_s": round(second, 2),
    "first_launch_x86_s": round(cold32, 2),
}))
print(f"SUMMARY {sum(1 for v in results.values() if v['ok'])}/{len(results)}")
sys.exit(1 if fails else 0)
PY
