#!/bin/bash
# Start a tuned text model on the configured API port, after stopping its previous owner.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
source "$ROOT/scripts/common/common.sh"
export ROOT BIN MODELS_DIR M6_IP RPC_PORT DISTRIBUTED_PORT AI_ROOT
exec python3 - "$@" <<'PY'
import argparse
import os
from pathlib import Path
import shlex
import socket
import sqlite3

p = argparse.ArgumentParser(description="Run a tuned chat backend in the foreground. Start its RPC worker first.")
p.add_argument("model", nargs="?", help="unique model file, file stem, provider ID or alias")
p.add_argument("--profile", default="default")
p.add_argument("--dry-run", action="store_true")
args = p.parse_args()
env = os.environ
db = Path(env["ROOT"]) / "data/tuning.sqlite"
with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
    conn.row_factory = sqlite3.Row
    rows = conn.execute("""SELECT r.* FROM sweet_spots s JOIN runs r ON r.id=s.run_id
                           WHERE s.profile=? AND r.status='ok' ORDER BY model_file""", (args.profile,)).fetchall()
matches = []
for row in rows:
    flags = shlex.split(row["extra_args"])
    if "--embedding" in flags:
        continue
    path = Path(env["MODELS_DIR"]) / row["model_repo"] / row["model_file"]
    model = flags[flags.index("--alias") + 1] if "--alias" in flags else str(path)
    if args.model is None:
        print(f"{path.stem}\t{model}")
    elif args.model in (path.stem, row["model_file"], model):
        matches.append((row, flags, path))
if args.model is None:
    raise SystemExit(0)
if len(matches) != 1:
    p.error("no unique successful recommendation for this model and profile")
row, flags, path = matches[0]
binary = Path(env["BIN"]) / "llama-server"
rpc = int(env["RPC_PORT"])
if row["model_repo"] == "unsloth/Qwen4-35B-A3B-GGUF":
    binary = Path(env["AI_ROOT"]) / "qwen4-0c8a9726/build/bin/llama-server"
    rpc = 50153
if "-ngl" not in flags and "--gpu-layers" not in flags:
    flags += ["-ngl", "99"]
command = [str(binary), "-m", str(path), "-c", str(row["ctx"])]
if row["tensor_split"]:
    command += ["-ts", row["tensor_split"]]
command += flags + ["--rpc", f"{env['M6_IP']}:{rpc}", "--host", "127.0.0.1", "--port", env["DISTRIBUTED_PORT"]]
if args.dry_run:
    print(shlex.join(command))
    raise SystemExit(0)
if not path.is_file() or not os.access(binary, os.X_OK):
    p.error(f"check model and executable: {path}, {binary}")
with socket.socket() as probe:
    if probe.connect_ex(("127.0.0.1", int(env["DISTRIBUTED_PORT"]))) == 0:
        p.error("stop the current master before switching models")
with socket.create_connection((env["M6_IP"], rpc), timeout=4):
    pass
os.execve(binary, command, dict(env, GGML_RPC_NO_RDMA="1"))
PY
