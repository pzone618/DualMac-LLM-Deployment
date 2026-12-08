#!/usr/bin/env python3
"""Tune every GGUF model on the M4(master)+M6(worker) pair and record the sweet spot in SQLite.

Run on the master. Stops the production master, restarts the worker over SSH before each run.
Per model:  stage 1 grid of --tensor-split (M6:M4) at ctx 8192,  stage 2 context ladder on the winner.
Results go to data/tuning.sqlite via tuning_db.py (every run, plus one sweet spot per model).

  sweep.py [--only SUBSTR ...] [--force] [--dry-run]
"""
import argparse, glob, json, os, re, signal, socket, subprocess, sys, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DBCLI = [sys.executable, "-I", str(ROOT / "scripts/tuning/tuning_db.py")]
FA_Q8 = "-fa on -ctk q8_0 -ctv q8_0"
SKIP_PREFIX = ("mmproj", "dflash", "eagle3", "._")


def sh(cmd, timeout=120):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout).stdout.strip()


def load_conf():
    keys = "M6_IP M6_USER RPC_PORT DISTRIBUTED_PORT MODELS_DIR AI_ROOT"
    out = sh(f'cd "{ROOT}" && source scripts/common/common.sh && for k in {keys}; do echo "$k=${{!k}}"; done; echo "COMMIT=$(llama_commit)"; echo "BIN=$BIN"', 30)
    return dict(l.split("=", 1) for l in out.splitlines() if "=" in l)


C = load_conf()
PORT = int(C["DISTRIBUTED_PORT"]); RPC = int(C["RPC_PORT"])
LOGDIR = Path(C["AI_ROOT"]) / "logs" / "tuning"; LOGDIR.mkdir(parents=True, exist_ok=True)


def ssh(cmd, timeout=90):
    return sh(f"ssh -o BatchMode=yes -o ConnectTimeout=8 {C['M6_USER']}@{C['M6_IP']} '{cmd}'", timeout)


def port_open(host, port):
    try:
        socket.create_connection((host, port), 1.5).close(); return True
    except OSError:
        return False


def restart_worker():
    ssh("cd ~/AI/dual-mac-cluster && scripts/worker/worker.sh stop; scripts/worker/worker.sh start", 120)
    for _ in range(20):
        if port_open(C["M6_IP"], RPC): return True
        time.sleep(1)
    return False


def stop_master():
    sh("tmux kill-session -t =ai-master 2>/dev/null; pkill -f 'llama-server.*--port %d' 2>/dev/null; true" % PORT)
    for _ in range(20):
        if not port_open("127.0.0.1", PORT): return
        time.sleep(1)


def swapouts(remote):
    cmd = "vm_stat | awk '/Swapouts/ {gsub(\"\\\\.\",\"\",$2); print $2}'"
    out = ssh(cmd) if remote else sh(cmd)
    return int(out) if out.strip().isdigit() else 0


def swap_used_mb(remote):
    out = ssh("sysctl -n vm.swapusage") if remote else sh("sysctl -n vm.swapusage")
    m = re.search(r"used = ([0-9.]+)M", out)
    return float(m.group(1)) if m else None


def post(path, payload, timeout):
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", json.dumps(payload).encode(), {"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def chat(tag, reps, max_tokens):
    filler = " ".join(f"[{tag}] Sentence {i}: the quick brown fox jumps over the lazy dog." for i in range(reps))
    prompt = filler + " Now count from 1 to 30 in words." if reps else "Write a short poem about the sea."
    d = post("/v1/chat/completions", {"messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens,
                                       "temperature": 0, "cache_prompt": False}, 600)
    return d["timings"]


def bench_chat(tag):
    long = chat(tag, 100, 96)
    short = chat(tag + "s", 0, 128)
    return dict(prompt_tokens=long["prompt_n"], pp=long["prompt_per_second"], tg=long["predicted_per_second"], tg_short=short["predicted_per_second"])


def bench_embed(tag):
    text = " ".join(f"[{tag}] Sentence {i}: the quick brown fox jumps over the lazy dog." for i in range(35))
    best, toks = None, 0
    for _ in range(3):
        t0 = time.time(); d = post("/v1/embeddings", {"input": text}, 300); dt = time.time() - t0
        toks = d["usage"]["prompt_tokens"]; best = dt if best is None else min(best, dt)
    return dict(prompt_tokens=toks, pp=toks / best, tg=None, tg_short=None)


def fail_reason(log):
    pats = re.compile(r"Insufficient Memory|out of memory|failed to allocate|failed to load|error|crash|abort|cannot|unsupported", re.I)
    lines = [l.strip()[:160] for l in Path(log).read_text(errors="replace").splitlines() if pats.search(l)]
    return " | ".join(lines[-2:]) or "exited without error text"


def record(m, ctx, ts, extra, status, note, load=None, b=None, m6=None, m4=None, size=None):
    a = DBCLI + ["add-run", "--repo", m["repo"], "--file", m["file"], "--ctx", str(ctx), "--ts", ts, "--extra", extra,
                 "--status", status, "--commit", C["COMMIT"], "--note", note[:500]]
    def opt(k, v):
        if v is not None: a.extend([k, str(v)])
    opt("--load-s", None if load is None else round(load, 1))
    if b:
        opt("--prompt-tokens", b.get("prompt_tokens")); opt("--pp", None if b["pp"] is None else round(b["pp"], 2))
        opt("--tg", None if b["tg"] is None else round(b["tg"], 2)); opt("--tg-short", None if b["tg_short"] is None else round(b["tg_short"], 2))
    if m6: opt("--m6-rss", m6[0]); opt("--m6-swap", m6[1])
    if m4: opt("--m4-rss", m4[0]); opt("--m4-swap", m4[1])
    return int(sh(" ".join(map(lambda x: "'" + x.replace("'", "'\\''") + "'", a))))


def one_run(m, ctx, ts, extra, label):
    """Start master with the given settings, benchmark, record. Returns dict with metric or None on failure."""
    stop_master()
    if not restart_worker():
        record(m, ctx, ts, extra, "failed", f"{label}: worker did not start"); return None
    log = LOGDIR / f"{int(time.time())}-{label}.log"
    args = [C["BIN"] + "/llama-server", "-m", m["path"], "-ngl", "99", "-c", str(ctx)]
    if ts: args += ["-ts", ts]
    args += extra.split() + ["--rpc", f"{C['M6_IP']}:{RPC}", "--host", "127.0.0.1", "--port", str(PORT)]
    env = dict(os.environ, GGML_RPC_NO_RDMA="1", GGML_RPC_DEBUG="1")
    so4, so6 = swapouts(False), swapouts(True)
    t0 = time.time()
    with open(log, "w") as lf:
        proc = subprocess.Popen(args, stdout=lf, stderr=subprocess.STDOUT, env=env, start_new_session=True)
    timeout = max(300, m["size_gb"] * 15); ok = False
    while time.time() - t0 < timeout and proc.poll() is None:
        try:
            if json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2)).get("status") == "ok": ok = True; break
        except Exception:
            pass
        time.sleep(2)
    load = time.time() - t0
    result = None
    try:
        if not ok:
            record(m, ctx, ts, extra, "failed", f"{label}: {fail_reason(log)}", load=load)
        else:
            b = bench_embed(label) if m["embedding"] else bench_chat(label)
            m6r = ssh(f"ps -axo rss,command | grep ggml-rpc-server | grep -- \"-p {RPC}\" | grep -v grep | awk \"{{s+=\\$1}} END{{print int(s/1024)}}\"")
            m4r = sh(f"ps -o rss= -p {proc.pid}")
            m6 = (int(m6r) if m6r.isdigit() else None, swap_used_mb(True)); m4 = (int(m4r) // 1024 if m4r.isdigit() else None, swap_used_mb(False))
            d4, d6 = swapouts(False) - so4, swapouts(True) - so6
            rid = record(m, ctx, ts, extra, "ok", f"{label}: swapouts M4=+{d4} M6=+{d6} pages", load=load, b=b, m6=m6, m4=m4)
            result = dict(id=rid, ts=ts, ctx=ctx, extra=extra, metric=(b["pp"] if m["embedding"] else b["tg_short"]), b=b, d4=d4)
    except Exception as e:
        record(m, ctx, ts, extra, "failed", f"{label}: benchmark error {type(e).__name__}: {e}"[:300], load=load)
    finally:
        try: os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError: pass
        time.sleep(2)
    return result


def grid_for(size_gb):
    if size_gb <= 13: return ["0,10", "2,8", "4,6", "5,5"]
    if size_gb <= 26: return ["5,5", "4,6", "3,7", "2,8"]
    return ["6,4", "5,5", "4,6", "3,7"]


def pick(runs):
    best = max(r["metric"] for r in runs)
    near = [r for r in runs if r["metric"] >= 0.97 * best]
    return max(near, key=lambda r: float(r["ts"].split(",")[0]))  # prefer lighter M4 share when within 3%


def tune(m):
    name = f"{m['repo']}/{m['file']}"
    print(f"\n=== {name}  ({m['size_gb']:.1f} GB{', embedding' if m['embedding'] else ''})", flush=True)
    configs = [("embed", "--embedding -b 2048 -ub 2048", 8192)] if m["embedding"] else [("fa", FA_Q8, 8192), ("plain", "", 4096)]
    runs = []
    for tag, extra, ctx in configs:
        for ts in grid_for(m["size_gb"]):
            r = one_run(m, ctx, ts, extra, f"{tag}-g{ts}")
            print(f"  grid {tag} ctx={ctx} ts={ts}: " + (f"{r['metric']:.2f}" if r else "FAILED"), flush=True)
            if r: runs.append(r)
        if runs: break
    if not runs:
        print("  -> no working configuration", flush=True); return None
    best = pick(runs)
    if not m["embedding"]:
        for ctx in (32768, 16384):
            if ctx <= best["ctx"]: break
            r = one_run(m, ctx, best["ts"], best["extra"], f"ctx{ctx}")
            print(f"  ctx {ctx} ts={best['ts']}: " + (f"{r['metric']:.2f}" if r else "FAILED"), flush=True)
            if r and r["metric"] >= 0.85 * best["metric"] and r["d4"] < 150000:
                best = r; break
    sh(" ".join(DBCLI) + f" set-sweet --repo '{m['repo']}' --file '{m['file']}' --run-id {best['id']} --notes 'sweep.py auto-pick'")
    print(f"  => SWEET ts={best['ts']} ctx={best['ctx']} extra=[{best['extra']}] metric={best['metric']:.2f} (run #{best['id']})", flush=True)
    return best


def discover():
    root = Path(C["MODELS_DIR"]); out = []
    for p in sorted(root.rglob("*.gguf")):
        rel = p.relative_to(root)
        if p.name.startswith(SKIP_PREFIX) or "MLX" in str(rel): continue
        mm = re.search(r"-(\d{5})-of-(\d{5})\.gguf$", p.name)
        if mm and mm.group(1) != "00001": continue
        stem = p.name[:mm.start()] if mm else None
        files = sorted(p.parent.glob(stem + "-*-of-*.gguf")) if stem else [p]
        out.append(dict(repo="/".join(rel.parts[:2]), file="/".join(rel.parts[2:]), path=str(p),
                        size_gb=sum(f.stat().st_size for f in files) / 1e9, embedding="embedding" in p.name.lower()))
    return out


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--only", nargs="*"); ap.add_argument("--force", action="store_true"); ap.add_argument("--dry-run", action="store_true")
    n = ap.parse_args(); models = discover()
    done = sh(" ".join(DBCLI) + " list-sweet") if not n.force else ""
    models = [m for m in models if (not n.only or any(s.lower() in m["file"].lower() or s.lower() in m["repo"].lower() for s in n.only))
              and f"{m['repo']}\t{m['file']}" not in done]
    for m in models: print(f"{m['size_gb']:6.1f} GB  {'E' if m['embedding'] else ' '}  {m['repo']}/{m['file']}")
    if n.dry_run: return
    summary = []
    for m in models:
        b = tune(m); summary.append((m, b))
    print("\n##### SUMMARY");
    for m, b in summary:
        print(f"{m['repo']}/{m['file']}: " + (f"ts={b['ts']} ctx={b['ctx']} extra=[{b['extra']}] {b['metric']:.2f}" if b else "NO WORKING CONFIG"))


main()
