#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
source "$ROOT/scripts/common/common.sh"
model="$(model_path "$DISTRIBUTED_MODEL_REPO" "$DISTRIBUTED_MODEL_FILE")"
require_file "$model"
require_exec "$BIN/llama-server"
export GGML_RPC_NO_RDMA=1
export GGML_RPC_DEBUG=1
# Optional tuning from cluster.env: TENSOR_SPLIT=M4:M6 ratio (e.g. 6,4), EXTRA_ARGS for other flags.
opts=()
if [[ -n "${TENSOR_SPLIT:-}" ]]; then opts+=(-ts "$TENSOR_SPLIT"); fi
# shellcheck disable=SC2206
if [[ -n "${EXTRA_ARGS:-}" ]]; then opts+=($EXTRA_ARGS); fi
exec "$BIN/llama-server" -m "$model" -ngl 99 -c "$CTX_SIZE" ${opts[@]+"${opts[@]}"} \
  --rpc "$M6_IP:$RPC_PORT" --host 127.0.0.1 --port "$DISTRIBUTED_PORT"
