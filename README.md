# download-manager cross-platform benchmark harness

Strict, rules-locked benchmark harness that compares three open-source
download managers against a `curl` reference floor on GitHub-hosted runners
for **Windows, macOS and Linux**, measuring:

- wall-clock throughput (spawn -> exit, exactly what a user waits),
- **peak RAM** of the whole process tree,
- CPU time,
- HTTP request counts, write syscall counts (Linux),
- connection-count sweep behavior (1/2/16/32 connections),
- throttled and small-file (startup) scenarios,
- SHA-256 verification of every completed file (a bad hash invalidates the run).

Apps compared (pinned by git ref in the workflow inputs):

| App | Repo | Role |
| --- | --- | --- |
| **Seaway** (formerly DLM) | `librewolfsigma/dlm` | `dlm-cli get` headless engine + `dlm-bench` engine harness |
| **MDM** | `anefzaoui/misterdownloadmanager` | `misterdownloadmanager-cli` launcher -> app `--cli` |
| **Prism** | `FortoGraphy/prism-download-manager` | `prism-get` engine example |
| curl | system | single-connection reference floor |

Fairness rules (decided before any measured run):

1. One machine, one loopback network per phase; one neutral std-only Rust
   `bench-server` (contains **no code from any benchmarked project**) serves
   the same payload over HTTP/1.1 with Range/206 and keep-alive for every app.
2. Same URL, same payload, same connection count (8) for all segmented apps.
3. Interleaved round-robin order, rotated each round; 2 discarded warmup
   rounds then 5 measured rounds; medians are reported.
4. Wall time = process spawn -> process exit (startup, probes, finalization
   included). Fresh output dir per run; output deleted after verification.
5. Uniform release profile for every Rust app: thin LTO + 8 codegen units
   (projects' own defaults differ; the override is applied via env to all).
6. Peak RAM of the process tree: Linux uses kernel `VmHWM` high-water marks
   (exact), macOS uses `wait4` `ru_maxrss` (exact) plus psutil sampling,
   Windows uses psutil `PeakWorkingSetSize` sampling.
7. CPU time from `wait4` rusage (exact) on Unix, psutil sampling on Windows.

## Layout

- `bench_ci.py` - the benchmark harness (score / diag / io / throttle /
  startup / idm modes; `--quick` smoke mode)
- `bench_server/` - neutral std-only Rust HTTP server (`--throttle BPS`)

## Run

The workflow `.github/workflows/bench.yml` runs on
`ubuntu-latest`, `windows-latest`, `macos-latest`:

- manual dispatch (default: 1024 MiB payload, latest pinned app refs),
- or push this "quick" flag for a 64 MiB smoke run.

Results land in artifacts `bench-results-<os>`:
`score.csv`, `diag.csv`, `io.csv` (Linux), `throttle.csv`, `startup.csv`,
`env_info.json` (runner hardware), `tools.json` (app SHAs), per-run logs,
server REQ logs, and `dlm_bench_scenarios.txt`.

## Notes

- GitHub runners differ per OS (x86-64 vs ARM, different disks): absolute
  numbers are only comparable **within** one runner OS; rankings are compared
  across OSes.
- Windows runs with the runner's stock Defender state (recorded in
  `env_info.json`), which is what a real Windows user experiences; it applies
  to every app equally.
- MDM is built with `--no-default-features` (its `browser-connection`
  feature builds BoringSSL from C sources for TLS fingerprint mimicry; its own
  cross-compile CI uses the same no-default configuration and it has no effect
  on plain loopback throughput).

## macOS note (plan entitlement)

On the GitHub Free plan used for these results, **macOS ARM runners could not
be acquired** (queue gave up after multiple attempts: "The job was not
acquired by Runner of type hosted even after multiple attempts ... jobs
targeting macOS arm64 runners may experience longer queue times"; the
`macos-14-arm64-us-default` configuration is reported outright as "not
supported"). The Intel pool (`macos-13`) is used instead. To benchmark on
Apple Silicon, run the same workflow from a paid plan or a self-hosted runner
(change `runs-on`).
