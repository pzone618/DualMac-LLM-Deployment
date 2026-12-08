# Qwen4-35B-A3B 双机启动与调优

M4 Pro 读取两片 UD-Q4_K_XL GGUF，监听本机 8083。M6 通过 Thunderbolt Bridge 提供 Metal RPC。M4 上的 Claude Code 使用同一个 API 地址访问当前加载的模型。

## 模型与运行版本

- 模型目录为 `/Volumes/LaCie/AI/models/unsloth/Qwen4-35B-A3B-GGUF/UD-Q4_K_XL`。两片放在同一目录，启动时传入 `00001-of-00002.gguf`。
- Flint 使用的 llama.cpp `61dbf492` 加载该模型时报 `unknown pre-tokenizer type: 'qwen4'`。本次从仓库的 `llama.cpp-master.zip` 独立构建，归档 commit 为 `0c8a9726cb38c1136401241f965f21be0368a6fb`。
- 两台 Mac 的独立构建位于 `~/AI/qwen4-0c8a9726/build/bin`。M4 使用 `llama-server`，M6 使用 `ggml-rpc-server`。此构建关闭内嵌 Web UI，下面使用 API 和 Claude Code。

若需要重建，将仓库自带的 ZIP 放到目标 Mac，在该 ZIP 所在目录执行下面的命令。两端都需要 Xcode Command Line Tools 和 CMake。M4 将最后一行的目标设为 `llama-server`，M6 设为 `ggml-rpc-server`。

```bash
unzip -z llama.cpp-master.zip
mkdir -p ~/AI/qwen4-0c8a9726
unzip -qo llama.cpp-master.zip -d ~/AI/qwen4-0c8a9726
cd ~/AI/qwen4-0c8a9726
cmake -S llama.cpp-master -B build -DGGML_RPC=ON -DLLAMA_BUILD_UI=OFF -DLLAMA_BUILD_TESTS=OFF -DCMAKE_BUILD_TYPE=Release
cmake --build build --target llama-server -j 8
```

## 启动 M6 worker

在 **M6** 执行。若已有 `qwen4-rpc` 会话，可直接检查端口。

```bash
tmux has-session -t '=qwen4-rpc' 2>/dev/null || tmux new-session -d -s qwen4-rpc \
  'exec env GGML_RPC_NO_RDMA=1 ~/AI/qwen4-0c8a9726/build/bin/ggml-rpc-server -H 192.168.100.2 -p 50153 > ~/AI/qwen4-0c8a9726/rpc.log 2>&1'
nc -zv 192.168.100.2 50153
```

首次启动需要编译 Metal 内核。若端口尚未就绪，在 M6 查看 `tail -30 ~/AI/qwen4-0c8a9726/rpc.log`。Flint 的 worker 使用 50052。

## 在 M4 启动 Qwen4

在工程根目录执行。先确认 M6 的 50153 可达，然后停止占用 8083 的 Flint master；当前 Flint 请求会中断。模型文件只需保存在 M4。

```bash
nc -zv 192.168.100.2 50153
scripts/master/master.sh stop
```

在同一终端启动 Qwen4，保持窗口开启。下例从调优数据库读取该模型实测选中的分配；读取得到的格式为 M6,M4。

```bash
repo=unsloth/Qwen4-35B-A3B-GGUF
file=UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf
split=$(python3 scripts/tuning/tuning_db.py env --repo "$repo" --file "$file" | sed -n 's/^TENSOR_SPLIT=//p')
test -n "$split" && GGML_RPC_NO_RDMA=1 ~/AI/qwen4-0c8a9726/build/bin/llama-server \
  -m "/Volumes/LaCie/AI/models/$repo/$file" --alias qwen4-35b-a3b \
  -ngl 99 -c 32768 -np 1 -ts "$split" -fa on -ctk q8_0 -ctv q8_0 \
  --load-mode mmap --lazy-mode on -ot per_layer_token_embd=CPU \
  --rpc 192.168.100.2:50153 --host 127.0.0.1 --port 8083
```

在 M4 的第二个终端检查服务。加载期间可能返回 503，等 `health` 返回 `ok` 后再发送请求。

```bash
curl -fsS --retry 120 --retry-delay 3 --retry-connrefused http://127.0.0.1:8083/health
curl -fsS http://127.0.0.1:8083/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-a3b","messages":[{"role":"user","content":"Reply only OK."}],"max_tokens":128}'
```

切回 Flint 时，在 Qwen4 主进程终端按 Ctrl-C，然后在 M4 工程根目录运行 `scripts/master/master.sh start` 并检查健康状态。在 M6 可用 `tmux kill-session -t '=qwen4-rpc'` 关闭空闲的 Qwen4 worker。Flint 使用原先的 worker 和构建。

## 客户端与模型切换

在 M4 的用户设置 `~/.claude/settings.json` 中，`ANTHROPIC_CUSTOM_MODEL_OPTION=qwen4-35b-a3b` 给模型选择器添加了 **Qwen4-35B-A3B**。先将 M4 的 8083 服务切换到 Qwen4，再在新开的 Claude Code 会话里执行 `/model qwen4-35b-a3b`，或从终端运行：

```bash
claude --model qwen4-35b-a3b
```

模型选择器只负责选择请求中发送的 ID。用下面的命令核对 8083 实际加载的模型。M4 的 OpenAI 客户端使用 `http://127.0.0.1:8083/v1`，Claude Code 使用 `http://127.0.0.1:8083`。[Claude Code 自定义模型设置](https://code.claude.com/docs/en/model-config#add-a-custom-model-option)

```bash
curl -fsS http://127.0.0.1:8083/v1/models
```

M6 作为客户端时，可以从 M4 开启与 Flint 相同的转发，已有隧道可复用：

```bash
ssh -NT -o ExitOnForwardFailure=yes -R 127.0.0.1:18083:127.0.0.1:8083 leonyu@192.168.100.2
```

在 M6 查询 `http://127.0.0.1:18083/v1/models`；OpenAI 客户端使用 `http://127.0.0.1:18083/v1`，Claude Code 使用 `http://127.0.0.1:18083`，模型 ID 均为 `qwen4-35b-a3b`。

## 查询调优记录

```bash
python3 scripts/tuning/tuning_db.py show \
  --repo unsloth/Qwen4-35B-A3B-GGUF \
  --file UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf
```

## 32,768 上下文实测结果

在这对 Mac 上，以单请求短提示生成速度为指标，六组分配中推荐 **M6:M4 = 3,7**，对应 SQLite **#96**。固定 32,768 上下文、单槽、Flash Attention、Q8 KV 缓存，按上文参数将 `per_layer_token_embd` 放在 CPU。每组预热后交替测试 293-token 提示与短提示，各跑三次、每次强制生成 64 tokens，关闭提示缓存。下表的速度均为三次中位数，单位为 tokens/s。

| SQLite run | M6:M4 | 加载秒数 | 293-token 提示处理 | 该提示生成 | 短提示生成 |
|---|---|---:|---:|---:|---:|
| **96** | **3,7** | 88.3 | 470.08 | **30.95** | **28.80** |
| 94 | 4,6 | 116.4 | 430.72 | 30.19 | 26.79 |
| 95 | 5,5 | 88.3 | 447.02 | 28.92 | 25.93 |
| 97 | 6,4 | 88.3 | **477.17** | 26.29 | 23.58 |
| 98 | 2,8 | — | — | — | 预热时 Metal 内存不足 |
| 99 | 1,9 | — | — | — | 预热时 Metal 内存不足 |

另用 #94 的配置在工程目录运行启用默认工具的 Claude Code，请求带入 14,003 个输入 tokens，模型返回 `OK`。从 M6 经临时 SSH 隧道也核对了 `/v1/models` 返回的别名和 32,768 上下文。

历史记录 #77–84 在 worker 启动阶段失败，#90–93 在旧运行时加载词表阶段失败；这些记录没有生成速度。若健康检查已通过但聊天返回 HTTP 500，请查看 M4 启动终端的 Metal 错误和两端可用内存，优先恢复 #96 的分配。
