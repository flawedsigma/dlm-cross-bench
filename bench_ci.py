#!/usr/bin/env python3
"""
bench_ci.py -- strict cross-platform download-manager benchmark harness.
Designed for GitHub Actions runners (ubuntu / macos / windows) and local use.

Locked rules (decided BEFORE any measured run):
1. One machine, one loopback network per phase; one neutral std-only Rust
   bench-server (no project code) for ALL apps.
2. Server serves one fixed random payload (default 1024 MiB) with full
   HTTP/1.1 + Range/206 + keep-alive. Separate instances serve the 4 MiB
   startup payload and the throttled scenario.
3. Same URL, same file, same connection count (8) for every segmented app;
   curl single connection is the reference floor.
4. Interleaved round-robin order, ROTATED each round; 2 warmup rounds
   (discarded) then 5 measured rounds.
5. Fresh output directory per run; output deleted after verification.
6. Every completed file is verified by SHA-256 against the payload; a failed
   hash invalidates the run (sha_ok column).
7. Wall time = process spawn -> process exit (startup, probes and
   finalization included: the time a real user waits). For IDM (resident
   GUI): wall = /d spawn -> completed file stable (full size, no .part).
8. 2 s cooldown between runs.
9. Peak RAM of the whole process tree per run:
   - Linux: kernel VmHWM high-water marks (exact per process) + wait4
     rusage ru_maxrss of the root process (exact).
   - macOS: wait4 rusage ru_maxrss of the root process (exact) + psutil
     RSS polling of the tree (sampled).
   - Windows: psutil PeakWorkingSetSize polling of the tree (kernel
     high-water per process, sampled).
10. CPU: wait4 rusage (exact) on Unix; psutil tree polling on Windows.
11. All rows logged to CSV (raw-data deliverable); medians reported per app.
12. Uniform build profile across all Rust apps: release + thin LTO +
    codegen-units=8 (projects' defaults differ: dlm fat+1, mdm fat+1,
    prism thin+4; the uniform override is fairer and matches the earlier
    sandbox run's methodology).

Payloads are generated fresh (os.urandom) and hashed at start; no fixed
expected hash is baked in.

Modes:
  score     1024 MiB, -c8, 2 warmup + 5 measured, all available apps
  diag      connection sweep -c1,2,16,32 (dlm/prism/mdm) + dlm --http2
            + optional dlm-bench engine harness log (if BENCH_BIN_DLMBENCH set)
  throttle  1024 MiB behind 12 MiB/s-per-connection server
  startup   4 MiB payload, 1 warmup + 5 measured (spawn -> exit), 5 ms sampling
  io        Linux-only: /proc/<pid>/io write profiling + server request counts
  idm       Windows-only: IDM via IDMan.exe /d (cold warmup, warm-resident x3,
            cold x2)
  all       score + diag + throttle + startup (+ io on Linux)

Usage:
  python3 bench_ci.py all|score|diag|throttle|startup|io|idm
      [--out DIR] [--payload-mib N] [--startup-mib N] [--quick]

Environment:
  BENCH_SERVER      path to bench-server binary (required)
  BENCH_BIN_DLM     path to seaway/dlm CLI (dlm-cli)         (optional -> skipped)
  BENCH_BIN_DLMBENCH path to dlm-bench engine harness          (optional)
  BENCH_BIN_PRISM   path to prism-get                          (optional)
  BENCH_BIN_MDM     path to misterdownloadmanager-cli          (optional)
  BENCH_BIN_IDM     path to IDMan.exe                          (idm mode)
  SEAWAY_SHA / MDM_SHA / PRISM_SHA  recorded into tools.json
  MDM_DATA_DIR      honored if preset, else pointed at a scratch dir
"""
import argparse
import csv
import hashlib
import json
import os
import platform
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = not IS_WIN and not IS_MAC
MIB = 1024 * 1024

FIELDS = [
    "mode", "phase", "round", "app", "tag", "conns", "extra",
    "wall_s", "mib_per_s", "bytes", "rc", "sha_ok",
    "cpu_user_s", "cpu_sys_s", "cpu_sampler_s",
    "peak_rss_mib", "peak_rss_root_mib", "peak_rss_tree_mib", "tree_procs",
    "reqs", "write_syscalls", "write_bytes", "read_syscalls", "read_bytes",
    "note",
]

APPS_ALL = ["dlm", "prism", "mdm", "curl"]


# --------------------------------------------------------------------------
# environment helpers
# --------------------------------------------------------------------------

def env_path(name):
    v = os.environ.get(name)
    if not v:
        return None
    p = Path(v)
    return p if p.exists() else None


def discover_tools():
    tools = {
        "dlm": env_path("BENCH_BIN_DLM"),
        "prism": env_path("BENCH_BIN_PRISM"),
        "mdm": env_path("BENCH_BIN_MDM"),
        "curl": shutil.which("curl"),
    }
    return {k: v for k, v in tools.items() if v}


def write_env_info(out_dir):
    info = {
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "argv": sys.argv,
    }
    try:
        import psutil
        info["cores_logical"] = psutil.cpu_count(logical=True)
        info["cores_physical"] = psutil.cpu_count(logical=False)
        info["mem_total_gib"] = round(psutil.virtual_memory().total / (1024**3), 2)
    except Exception:
        try:
            info["cores_logical"] = os.cpu_count()
        except Exception:
            pass
    if IS_LINUX:
        try:
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if line.startswith("model name"):
                        info["cpu_model"] = line.split(":", 1)[1].strip()
                        break
        except OSError:
            pass
    if IS_MAC:
        try:
            info["cpu_model"] = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            pass
    for k in ("RUNNER_NAME", "RUNNER_OS", "RUNNER_ARCH", "ImageOS", "ImageVersion",
              "GITHUB_RUN_ID", "GITHUB_SHA"):
        if os.environ.get(k):
            info[k.lower()] = os.environ[k]
    if IS_WIN:
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Processor).Name"],
                capture_output=True, text=True, timeout=15)
            if r.stdout.strip():
                info["cpu_model"] = r.stdout.strip()
        except Exception:
            pass
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-MpPreference).DisableRealtimeScanning"],
                capture_output=True, text=True, timeout=15)
            info["defender_realtime_disabled"] = r.stdout.strip().lower()
        except Exception:
            pass
    (out_dir / "env_info.json").write_text(json.dumps(info, indent=2))


def write_tools_json(out_dir, tools, payloads):
    data = {
        "available": {k: str(v) for k, v in tools.items()},
        "seaway_sha": os.environ.get("SEAWAY_SHA", ""),
        "mdm_sha": os.environ.get("MDM_SHA", ""),
        "prism_sha": os.environ.get("PRISM_SHA", ""),
        "build_profile": "release thin-LTO codegen-units=8 (uniform override)",
        "payloads": payloads,
    }
    (out_dir / "tools.json").write_text(json.dumps(data, indent=2))


# --------------------------------------------------------------------------
# payload generation
# --------------------------------------------------------------------------

def gen_payload(path: Path, mib: int) -> str:
    if path.exists() and path.stat().st_size == mib * MIB:
        return sha256_of(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    chunk_mib = 8
    with open(path, "wb") as f:
        written = 0
        while written < mib:
            n = min(chunk_mib, mib - written)
            blk = os.urandom(n * MIB)
            f.write(blk)
            h.update(blk)
            written += n
    return h.hexdigest()


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(8 * MIB), b""):
            h.update(blk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# neutral server control
# --------------------------------------------------------------------------

class BenchServer:
    def __init__(self, binary: Path, payload: Path, port: int,
                 throttle: int = None, log_path: Path = None):
        self.log_path = log_path
        self.logf = open(log_path, "ab")
        argv = [str(binary), str(payload), str(port)]
        if throttle:
            argv += ["--throttle", str(throttle)]
        self.p = subprocess.Popen(argv, stdout=self.logf, stderr=self.logf)
        self._off = self.logf.tell()
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                s = socket.create_connection(("127.0.0.1", port), 0.25)
                s.close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"bench-server did not come up on port {port}")

    def reqs(self) -> int:
        """Count REQ lines appended to the server log since last call."""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(self._off)
                chunk = f.read()
        except OSError:
            return 0
        self._off += len(chunk)
        n = 0
        for line in chunk.split(b"\n"):
            if line.startswith(b"REQ "):
                n += 1
        return n

    def stop(self):
        try:
            self.p.terminate()
            self.p.wait(timeout=10)
        except Exception:
            try:
                self.p.kill()
                self.p.wait(timeout=10)
            except Exception:
                pass
        self.logf.close()


# --------------------------------------------------------------------------
# RAM / CPU / IO sampler
# --------------------------------------------------------------------------

class Sampler(threading.Thread):
    """Samples the process tree of root_pid.

    - Linux: /proc VmHWM (kernel high-water, exact) + root /proc/<pid>/io.
    - Windows: psutil tree PeakWorkingSetSize + cpu_times (sampled).
      name_filter mode: sample every process whose name contains the filter
      (for IDM, which may not be a child of ours).
    - macOS: psutil tree RSS + cpu_times (sampled); wait4 rusage is the
      exact root cross-check recorded by run_once.
    """

    def __init__(self, root_pid, poll=0.05, name_filter=None):
        super().__init__(daemon=True)
        self.root = root_pid
        self.poll = poll
        self.name_filter = name_filter
        self.peaks = {}          # pid -> bytes peak rss
        self.cpu = {}            # pid -> (user_s, sys_s)
        self.last_io = {}        # root /proc io (linux)
        self._stop_evt = threading.Event()

    def stop(self):
        self._stop_evt.set()

    def results(self):
        peak_tree = sum(self.peaks.values())
        cpu_samp = sum(u + s for u, s in self.cpu.values())
        return peak_tree, len(self.peaks), cpu_samp

    def run(self):
        while not self._stop_evt.is_set():
            try:
                if IS_LINUX:
                    self._sample_linux()
                else:
                    self._sample_psutil()
            except Exception:
                pass
            self._stop_evt.wait(self.poll)

    # --- Linux ------------------------------------------------------------
    def _sample_linux(self):
        ppid_map = {}
        try:
            entries = os.listdir("/proc")
        except OSError:
            return
        for e in entries:
            if not e.isdigit():
                continue
            pid = int(e)
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    data = f.read()
            except OSError:
                continue
            r = data.rfind(b")")
            if r < 0:
                continue
            parts = data[r + 2:].split()
            if len(parts) < 2:
                continue
            try:
                ppid_map[pid] = int(parts[1])
            except ValueError:
                continue
        tree = {self.root}
        grew = True
        while grew:
            grew = False
            for pid, ppid in ppid_map.items():
                if ppid in tree and pid not in tree:
                    tree.add(pid)
                    grew = True
        for pid in tree:
            hwm = None
            try:
                with open(f"/proc/{pid}/status") as f:
                    for line in f:
                        if line.startswith("VmHWM:"):
                            hwm = int(line.split()[1]) * 1024
                            break
            except OSError:
                pass
            if hwm:
                self.peaks[pid] = max(self.peaks.get(pid, 0), hwm)
        if self.root in tree:
            io = {}
            try:
                with open(f"/proc/{self.root}/io") as f:
                    for line in f:
                        k, _, v = line.partition(":")
                        io[k.strip()] = v.strip()
            except OSError:
                pass
            if io:
                self.last_io = io

    # --- Windows / macOS (psutil) -------------------------------------------
    def _sample_psutil(self):
        import psutil
        procs = []
        if self.name_filter:
            for p in psutil.process_iter(["name"]):
                try:
                    if self.name_filter in (p.info["name"] or "").lower():
                        procs.append(p)
                except Exception:
                    pass
        else:
            try:
                root = psutil.Process(self.root)
                procs = [root] + root.children(recursive=True)
            except Exception:
                return
        for p in procs:
            try:
                with p.oneshot():
                    mi = p.memory_info()
                    peak = getattr(mi, "peak_wset", 0) or mi.rss
                    self.peaks[p.pid] = max(self.peaks.get(p.pid, 0), peak)
                    if IS_WIN:
                        ct = p.cpu_times()
                        self.cpu[p.pid] = (ct.user, ct.system)
            except Exception:
                pass


# --------------------------------------------------------------------------
# app invocation
# --------------------------------------------------------------------------

def build_cmd(app, tools, outdir: Path, conns, extra, url, env):
    if app == "dlm":
        argv = [str(tools["dlm"]), "get", url, "-c", str(conns),
                "-o", str(outdir / "out.bin"), "--quiet"]
        if extra == "http2":
            argv.append("--http2")
        return argv
    if app == "prism":
        return [str(tools["prism"]), url, "-c", str(conns), "-o", str(outdir)]
    if app == "mdm":
        if not os.environ.get("MDM_DATA_DIR"):
            env["MDM_DATA_DIR"] = str(outdir / "_mdm_data")
        return [str(tools["mdm"]), "get", url, "-o", str(outdir), "-c", str(conns)]
    if app == "curl":
        return [str(tools["curl"]), "-sS", "-o", str(outdir / "out.bin"), url]
    raise ValueError(app)


def find_output(app, outdir: Path, url: str) -> Path:
    base = url.rsplit("/", 1)[-1] or "payload"
    if app in ("prism", "mdm"):
        cand = outdir / base
        if cand.exists():
            return cand
        return outdir / "out.bin"   # fallback for older CLI semantics
    return outdir / "out.bin"


def reap_unix(p, deadline):
    """wait4 with timeout: returns (exitcode, timed_out, rusage)."""
    while True:
        try:
            wpid, status, ru = os.wait4(p.pid, os.WNOHANG)
        except ChildProcessError:
            return None, False, None
        if wpid == p.pid:
            try:
                return os.waitstatus_to_exitcode(status), False, ru
            except ValueError:
                return None, False, ru
        if time.monotonic() > deadline:
            try:
                p.kill()
            except Exception:
                pass
            try:
                _, status, ru = os.wait4(p.pid, 0)
                return os.waitstatus_to_exitcode(status), True, ru
            except Exception:
                return None, True, None
        time.sleep(0.01)


def run_once(app, tools, tag, conns, extra, url, exp_size, exp_sha,
             phase, round_no, srv, out_root, mode, poll=0.05,
             capture_io=False):
    outdir = out_root / f"{app}_{tag}"
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir(parents=True)
    env = os.environ.copy()
    try:
        argv = build_cmd(app, tools, outdir, conns, extra, url, env)
    except (KeyError, ValueError) as e:
        return dict(mode=mode, phase=phase, round=round_no, app=app, tag=tag,
                    conns=conns, extra=extra or "-", wall_s="", mib_per_s="",
                    bytes="", rc=f"NO_BIN", sha_ok="", cpu_user_s="",
                    cpu_sys_s="", cpu_sampler_s="", peak_rss_mib="",
                    peak_rss_root_mib="", peak_rss_tree_mib="", tree_procs="",
                    reqs="", write_syscalls="", write_bytes="",
                    read_syscalls="", read_bytes="", note=str(e))
    log_path = out_root / f"log_{app}_{tag}.txt"
    lf = open(log_path, "wb")

    req0 = srv.reqs() if srv else 0
    cpu_user = cpu_sys = ""
    peak_root = 0
    rc, timed_out = None, False
    smp = None

    t0 = time.perf_counter()
    try:
        p = subprocess.Popen(argv, stdout=lf, stderr=lf, env=env)
    except Exception as e:
        lf.close()
        shutil.rmtree(outdir, ignore_errors=True)
        return dict(mode=mode, phase=phase, round=round_no, app=app, tag=tag,
                    conns=conns, extra=extra or "-", wall_s="", mib_per_s="",
                    bytes="", rc=f"SPAWN_ERR", sha_ok="", cpu_user_s="",
                    cpu_sys_s="", cpu_sampler_s="", peak_rss_mib="",
                    peak_rss_root_mib="", peak_rss_tree_mib="", tree_procs="",
                    reqs="", write_syscalls="", write_bytes="",
                    read_syscalls="", read_bytes="", note=str(e)[:120])
    smp = Sampler(p.pid, poll=poll)
    smp.start()
    if IS_WIN:
        try:
            rc = p.wait(timeout=RUN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                p.kill()
                p.wait()
            except Exception:
                pass
    else:
        rc, timed_out, ru = reap_unix(p, time.monotonic() + RUN_TIMEOUT_S)
        try:
            p.returncode = rc if rc is not None else 0
        except Exception:
            pass
        if ru is not None:
            cpu_user = round(ru.ru_utime, 3)
            cpu_sys = round(ru.ru_stime, 3)
            peak_root = ru.ru_maxrss * (1024 if IS_LINUX else 1)
    wall = time.perf_counter() - t0
    if smp is not None:
        smp.stop()
        smp.join(timeout=3)
    lf.close()

    peak_tree, tree_procs, cpu_samp = (0, 0, 0)
    last_io = {}
    if smp is not None:
        peak_tree, tree_procs, cpu_samp = smp.results()
        last_io = smp.last_io
    peak = max(peak_root, peak_tree)
    reqs = (srv.reqs() - req0) if srv else ""

    out = find_output(app, outdir, url)
    size = out.stat().st_size if out.exists() else 0
    sha_ok = ""
    if timed_out:
        rc_disp = "TIMEOUT"
        sha_ok = "FAIL"
    elif rc == 0:
        rc_disp = 0
        if size == exp_size:
            sha_ok = "OK" if sha256_of(out) == exp_sha else "MISMATCH"
        else:
            sha_ok = "BAD_SIZE"
    else:
        rc_disp = rc
        sha_ok = "FAIL"

    row = dict(
        mode=mode, phase=phase, round=round_no, app=app, tag=tag,
        conns=conns, extra=extra or "-",
        wall_s=round(wall, 4),
        mib_per_s=round(size / MIB / wall, 2) if size and wall else 0,
        bytes=size, rc=rc_disp, sha_ok=sha_ok,
        cpu_user_s=cpu_user, cpu_sys_s=cpu_sys,
        cpu_sampler_s=round(cpu_samp, 3) if cpu_samp else "",
        peak_rss_mib=round(peak / MIB, 1) if peak else "",
        peak_rss_root_mib=round(peak_root / MIB, 1) if peak_root else "",
        peak_rss_tree_mib=round(peak_tree / MIB, 1) if peak_tree else "",
        tree_procs=tree_procs,
        reqs=reqs,
        write_syscalls=last_io.get("syscw", ""),
        write_bytes=last_io.get("write_bytes", ""),
        read_syscalls=last_io.get("syscr", ""),
        read_bytes=last_io.get("read_bytes", ""),
        note="",
    )
    shutil.rmtree(outdir, ignore_errors=True)
    time.sleep(COOLDOWN_S)
    return row


# --------------------------------------------------------------------------
# phases
# --------------------------------------------------------------------------

def rotated_order(apps, rnd):
    rot = rnd % len(apps)
    return apps[rot:] + apps[:rot]


def phase_score(ctx, warmups, measured):
    rows = []
    apps = [a for a in APPS_ALL if a in ctx["tools"]]
    for rnd in range(warmups + measured):
        phase = "warmup" if rnd < warmups else "measured"
        order = rotated_order(apps, rnd)
        print(f"--- score round {rnd + 1} ({phase}) order={order}", flush=True)
        for app in order:
            row = run_once(app, ctx["tools"], f"r{rnd + 1}", 8, "",
                           ctx["url"], ctx["exp_size"], ctx["exp_sha"],
                           phase, rnd + 1, ctx["srv"], ctx["out_root"], "score")
            rows.append(row)
            print(f"  {app:6} wall={row['wall_s']:6.2f}s {row['mib_per_s']:8.1f} MiB/s "
                  f"rss={row['peak_rss_mib']}MiB sha={row['sha_ok']}", flush=True)
    return rows


def phase_diag(ctx):
    rows = []
    for app in ("dlm", "prism", "mdm"):
        if app not in ctx["tools"]:
            continue
        for conns in ctx["sweep"]:
            row = run_once(app, ctx["tools"], f"c{conns}", conns, "",
                           ctx["url"], ctx["exp_size"], ctx["exp_sha"],
                           "diag_conns", 0, ctx["srv"], ctx["out_root"], "diag")
            rows.append(row)
            print(f"  {app} -c{conns:2} wall={row['wall_s']:6.2f}s "
                  f"{row['mib_per_s']:8.1f} MiB/s rss={row['peak_rss_mib']}MiB "
                  f"reqs={row['reqs']} sha={row['sha_ok']}", flush=True)
    if "dlm" in ctx["tools"]:
        row = run_once("dlm", ctx["tools"], "h2", 8, "http2",
                       ctx["url"], ctx["exp_size"], ctx["exp_sha"],
                       "diag_http2", 0, ctx["srv"], ctx["out_root"], "diag")
        rows.append(row)
        print(f"  dlm http2 wall={row['wall_s']:6.2f}s {row['mib_per_s']:8.1f} "
              f"MiB/s sha={row['sha_ok']}", flush=True)
    # dlm-bench engine harness (self-contained scenarios): capture its log
    dlmb = env_path("BENCH_BIN_DLMBENCH")
    if dlmb is not None:
        log_path = ctx["out_root"] / "dlm_bench_scenarios.txt"
        with open(log_path, "wb") as lf:
            try:
                cp = subprocess.run([str(dlmb)], stdout=lf, stderr=lf,
                                    timeout=900, cwd=str(ctx["out_root"]))
                rc = cp.returncode
            except Exception as e:
                rc = f"ERR {e}"
        print(f"  dlm-bench harness rc={rc} -> {log_path.name}", flush=True)
        rows.append(dict(mode="diag", phase="engine_harness", round=0,
                         app="dlm-bench", tag="scenarios", conns="",
                         extra="-", wall_s="", mib_per_s="", bytes="",
                         rc=str(rc), sha_ok="", cpu_user_s="", cpu_sys_s="",
                         cpu_sampler_s="", peak_rss_mib="",
                         peak_rss_root_mib="", peak_rss_tree_mib="",
                         tree_procs="", reqs="", write_syscalls="",
                         write_bytes="", read_syscalls="", read_bytes="",
                         note=str(log_path.name)))
    return rows


def phase_io(ctx):
    """Linux-only: /proc/<pid>/io profile of the root process + REQ deltas."""
    if not IS_LINUX:
        print("io mode is Linux-only; skipped", flush=True)
        return []
    rows = []
    for app in APPS_ALL:
        if app not in ctx["tools"]:
            continue
        row = run_once(app, ctx["tools"], "io", 8, "", ctx["url"],
                       ctx["exp_size"], ctx["exp_sha"], "diag_io", 0,
                       ctx["srv"], ctx["out_root"], "io", poll=0.02,
                       capture_io=True)
        rows.append(row)
        gb = ctx["exp_size"] / (1000**3)
        print(f"  {app:6} wall={row['wall_s']:6.2f}s reqs={row['reqs']:4} "
              f"syscw={row['write_syscalls']} writeB={row['write_bytes']}",
              flush=True)
    return rows


def phase_throttle(ctx):
    rows = []
    port = ctx["port"] + 1
    srv = BenchServer(ctx["server"], ctx["payload"], port,
                      throttle=12 * MIB,
                      log_path=ctx["out_root"] / "server_throttle.log")
    url = f"http://127.0.0.1:{port}/{ctx['payload'].name}"
    try:
        for app in APPS_ALL:
            if app not in ctx["tools"]:
                continue
            row = run_once(app, ctx["tools"], "thr", 8, "", url,
                           ctx["exp_size"], ctx["exp_sha"], "diag_throttle", 0,
                           srv, ctx["out_root"], "throttle")
            rows.append(row)
            print(f"  {app:6} thr wall={row['wall_s']:6.2f}s "
                  f"{row['mib_per_s']:7.1f} MiB/s sha={row['sha_ok']}", flush=True)
    finally:
        srv.stop()
    return rows


def phase_startup(ctx):
    rows = []
    mib = ctx["startup_mib"]
    payload = ctx["work"] / f"payload-{mib}m.bin"
    exp_sha = gen_payload(payload, mib)
    exp_size = mib * MIB
    port = ctx["port"] + 2
    srv = BenchServer(ctx["server"], payload, port,
                      log_path=ctx["out_root"] / "server_startup.log")
    url = f"http://127.0.0.1:{port}/payload-{mib}m.bin"
    apps = [a for a in APPS_ALL if a in ctx["tools"]]
    warmups, measured = 1, 5
    try:
        for rnd in range(warmups + measured):
            phase = "warmup" if rnd < warmups else "measured"
            for app in rotated_order(apps, rnd):
                row = run_once(app, ctx["tools"], f"s{rnd + 1}", 8, "", url,
                               exp_size, exp_sha, phase, rnd + 1, srv,
                               ctx["out_root"], "startup", poll=0.005)
                rows.append(row)
                print(f"  {app:6} startup wall={row['wall_s']:7.3f}s "
                      f"rss={row['peak_rss_mib']}MiB sha={row['sha_ok']}",
                      flush=True)
    finally:
        srv.stop()
    return rows


# --------------------------------------------------------------------------
# IDM (Windows only)
# --------------------------------------------------------------------------

def kill_idm():
    subprocess.run(["taskkill", "/F", "/IM", "IDMan.exe"],
                   capture_output=True)


def idm_one_run(ctx, tag, resident, phase):
    outdir = ctx["out_root"] / f"idm_{tag}"
    if outdir.exists():
        shutil.rmtree(outdir)
    outdir.mkdir(parents=True)
    if not resident:
        kill_idm()
        time.sleep(1.0)
    argv = [str(ctx["idm"]), "/d", ctx["url"], "/p", str(outdir),
            "/f", "out.bin", "/n"]
    smp = Sampler(0, poll=0.1, name_filter="idman")
    t0 = time.perf_counter()
    subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    smp.start()
    target = outdir / "out.bin"
    deadline = t0 + 300
    stable = 0
    complete = False
    while time.perf_counter() < deadline:
        try:
            size = target.stat().st_size
        except OSError:
            size = -1
        parts = list(outdir.glob("*.part")) or list(outdir.glob("*.tmp"))
        if size == ctx["exp_size"] and not parts:
            stable += 1
            if stable >= 3:
                complete = True
                break
        else:
            stable = 0
        time.sleep(0.1)
    wall = time.perf_counter() - t0
    smp.stop()
    smp.join(timeout=3)
    peak_tree, tree_procs, cpu_samp = smp.results()
    sha_ok = ""
    if complete:
        sha_ok = "OK" if sha256_of(target) == ctx["exp_sha"] else "MISMATCH"
    else:
        sha_ok = "FAIL"
    if not resident:
        kill_idm()
    row = dict(
        mode="idm", phase=phase, round=0, app="idm", tag=tag, conns="default",
        extra="resident" if resident else "cold",
        wall_s=round(wall, 4),
        mib_per_s=round(ctx["exp_size"] / MIB / wall, 2),
        bytes=ctx["exp_size"] if complete else 0,
        rc=0 if complete else "INCOMPLETE", sha_ok=sha_ok,
        cpu_user_s="", cpu_sys_s="", cpu_sampler_s=round(cpu_samp, 3),
        peak_rss_mib=round(peak_tree / MIB, 1) if peak_tree else "",
        peak_rss_root_mib="", peak_rss_tree_mib=round(peak_tree / MIB, 1) if peak_tree else "",
        tree_procs=tree_procs, reqs="", write_syscalls="", write_bytes="",
        read_syscalls="", read_bytes="",
        note="",
    )
    shutil.rmtree(outdir, ignore_errors=True)
    print(f"  idm {tag} wall={row['wall_s']:7.2f}s rss={row['peak_rss_mib']}MiB "
          f"sha={row['sha_ok']}", flush=True)
    time.sleep(COOLDOWN_S)
    return row


def phase_idm(ctx):
    if not IS_WIN:
        print("idm mode is Windows-only; skipped", flush=True)
        return []
    ctx["idm"] = env_path("BENCH_BIN_IDM")
    if ctx["idm"] is None:
        print("BENCH_BIN_IDM not set; skipping idm phase", flush=True)
        return []
    rows = []
    kill_idm()
    rows.append(idm_one_run(ctx, "cold0", resident=False, phase="cold_warmup"))
    for i in (1, 2, 3):
        rows.append(idm_one_run(ctx, f"warm{i}", resident=True, phase="warm_resident"))
    for i in (1, 2):
        rows.append(idm_one_run(ctx, f"cold{i}", resident=False, phase="cold"))
    kill_idm()
    return rows


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

RUN_TIMEOUT_S = 300
COOLDOWN_S = 2.0


def append_csv(out_dir, mode, rows):
    if not rows:
        return
    csv_path = out_dir / f"{mode}.csv"
    new = not csv_path.exists()
    with open(csv_path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} rows -> {csv_path}", flush=True)


def print_medians(rows, label, key="mib_per_s"):
    groups = {}
    for r in rows:
        if r["phase"] != "measured" or r["sha_ok"] != "OK":
            continue
        groups.setdefault(r["app"], []).append(r)
    if not groups:
        return
    print(f"\n=== medians ({label}) ===")
    for app, rs in groups.items():
        walls = [r["wall_s"] for r in rs]
        speeds = [r[key] for r in rs if r[key] != ""]
        rams = [r["peak_rss_mib"] for r in rs if r["peak_rss_mib"] != ""]
        line = f"{app:6} n={len(rs)} median_wall={statistics.median(walls):.3f}s"
        if speeds:
            line += f" median={statistics.median(speeds):8.1f} MiB/s"
        if rams:
            line += f" median_rss={statistics.median(rams):.1f} MiB"
        print(line, flush=True)
    print("", flush=True)


def main():
    global RUN_TIMEOUT_S
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["all", "score", "diag", "throttle",
                                     "startup", "io", "idm"])
    ap.add_argument("--out", default=None)
    ap.add_argument("--payload-mib", type=int, default=1024)
    ap.add_argument("--startup-mib", type=int, default=4)
    ap.add_argument("--quick", action="store_true",
                    help="smoke test: 64 MiB payload, fewer rounds")
    args = ap.parse_args()

    out_dir = Path(args.out) if args.out else Path("bench_out_ci")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_root = out_dir / "logs"
    out_root.mkdir(parents=True, exist_ok=True)

    tools = discover_tools()
    server = env_path("BENCH_SERVER")
    if server is None:
        sys.exit("BENCH_SERVER not set or binary missing")

    payload_mib = 64 if args.quick else args.payload_mib
    startup_mib = 4 if args.quick else args.startup_mib
    warmups, measured = (1, 2) if args.quick else (2, 5)
    sweep = [1, 32] if args.quick else [1, 2, 16, 32]
    if args.mode in ("throttle", "idm"):
        RUN_TIMEOUT_S = 400

    work = out_dir / "work"
    work.mkdir(exist_ok=True)
    payload = work / f"payload-{payload_mib}m.bin"
    print(f"generating {payload_mib} MiB payload (os.urandom) ...", flush=True)
    exp_sha = gen_payload(payload, payload_mib)
    exp_size = payload.stat().st_size
    print(f"payload sha256={exp_sha}", flush=True)

    port = 8080
    write_env_info(out_dir)
    write_tools_json(out_dir, tools, {
        "main": {"path": str(payload), "mib": payload_mib, "sha256": exp_sha},
        "startup_mib": startup_mib,
    })
    print("available tools:", {k: str(v) for k, v in tools.items()}, flush=True)

    ctx = dict(tools=tools, server=server, payload=payload, port=port,
               url=f"http://127.0.0.1:{port}/{payload.name}",
               exp_sha=exp_sha, exp_size=exp_size,
               out_root=out_root, out_dir=out_dir, work=work,
               startup_mib=startup_mib, sweep=sweep)

    modes = []
    if args.mode == "all":
        modes = ["score", "diag", "io", "throttle", "startup"]
    else:
        modes = [args.mode]

    for mode in modes:
        print(f"\n===== mode {mode} =====", flush=True)
        if mode == "idm":
            rows = phase_idm(ctx)
            append_csv(out_dir, mode, rows)
            continue
        srv = BenchServer(server, payload, port,
                          log_path=out_root / "server_run.log")
        ctx["srv"] = srv
        try:
            if mode == "score":
                rows = phase_score(ctx, warmups, measured)
                print_medians(rows, "score, measured rounds")
            elif mode == "diag":
                rows = phase_diag(ctx)
            elif mode == "io":
                rows = phase_io(ctx)
            elif mode == "throttle":
                rows = phase_throttle(ctx)
            elif mode == "startup":
                rows = phase_startup(ctx)
                print_medians(rows, "startup 4 MiB spawn->exit")
        finally:
            srv.stop()
        append_csv(out_dir, mode, rows)

    print("\nDONE", flush=True)


if __name__ == "__main__":
    main()
