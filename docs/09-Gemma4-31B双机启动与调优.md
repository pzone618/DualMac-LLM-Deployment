# Gemma 4 31B IT Q4_0 双机启动与调优

M4 Pro 从 LaCie 盘读取 GGUF 并在本机 8083 提供聊天和 API。M6 使用与 Flint 共用的 RPC worker（192.168.100.2:50052）。以下命令从 M4 的工程根目录执行。客户端模型 ID 为 `gemma-4-31b-it-q4-0`。

## 准备与启动

首次部署请分别运行 M4 的 `scripts/master/master.sh setup` 和 M6 的 `scripts/worker/worker.sh setup`。此次测试使用 llama.cpp `61dbf49228c8a96b72e40c89d93cb7c003411f8c`，两端应使用同一版本。

```bash
ls -lh /Volumes/LaCie/AI/models/ggml-org/gemma-4-31B-it-GGUF/gemma-4-31B-it-Q4_0.gguf
ssh leonyu@192.168.100.2 'cd ~/AI/dual-mac-cluster && scripts/worker/worker.sh start'
```

若 worker 显示 `Already running`，可直接继续。临时从 Flint 切换时，先停止当前 master，再从调优库读取 Gemma 的推荐分配并启动。以下方式保留工程中 Flint 的默认配置；Gemma 在前台运行，保持该终端开启。

```bash
scripts/master/master.sh stop
repo=ggml-org/gemma-4-31B-it-GGUF
file=gemma-4-31B-it-Q4_0.gguf
split=$(python3 scripts/tuning/tuning_db.py env --repo "$repo" --file "$file" | sed -n 's/^TENSOR_SPLIT=//p')
test -n "$split" && GGML_RPC_NO_RDMA=1 ~/AI/llama.cpp/build/bin/llama-server \
  -m "/Volumes/LaCie/AI/models/$repo/$file" --alias gemma-4-31b-it-q4-0 \
  -ngl 99 -c 32768 -np 1 -ts "$split" -fa on -ctk q8_0 -ctv q8_0 \
  --rpc 192.168.100.2:50052 --host 127.0.0.1 --port 8083
```

若当前 8083 由前台启动的 Qwen4 或其他模型占用，先在对应终端按 Ctrl-C。要切回 Flint，在 Gemma 终端按 Ctrl-C，再运行 `scripts/master/master.sh start`。

## 验证并使用

在 M4 的第二个终端检查接口。加载过程中可能出现 HTTP 503。待健康检查返回 `ok` 后，确认模型列表里的 ID，再发一条聊天请求。

```bash
curl -fsS --retry 100 --retry-delay 3 --retry-connrefused http://127.0.0.1:8083/health
curl -fsS http://127.0.0.1:8083/v1/models
curl -fsS http://127.0.0.1:8083/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"gemma-4-31b-it-q4-0","messages":[{"role":"user","content":"Reply only OK."}],"max_tokens":128}'
```

在 M4 可打开 [聊天界面](http://127.0.0.1:8083/)。Claude Code 的用户配置通过 `modelPicker.options` 追加了 **Gemma 4 31B IT · Q4_0**。后端就绪后，在新会话中使用 `/model gemma-4-31b-it-q4-0`，或执行以下命令。模型选择器只更改请求携带的 ID；8083 当前加载的模型由 M4 启动命令决定。[Claude Code 模型选择器设置](https://code.claude.com/docs/en/settings-reference#modelpicker)

```bash
claude --model gemma-4-31b-it-q4-0
```

### 从 M6 访问

如果已有 Flint 的 18083 隧道，直接复用。否则在 M4 另开终端运行并保持连接：

```bash
ssh -NT -o ExitOnForwardFailure=yes -R 127.0.0.1:18083:127.0.0.1:8083 leonyu@192.168.100.2
```

在 M6 打开 [聊天界面](http://127.0.0.1:18083/) 或运行 `curl --noproxy '*' -fsS http://127.0.0.1:18083/v1/models`。M6 上的 OpenAI 兼容客户端使用 `http://127.0.0.1:18083/v1`，Claude Code 使用 `http://127.0.0.1:18083`，模型 ID 均为 `gemma-4-31b-it-q4-0`。

## 调优记录

```bash
python3 scripts/tuning/tuning_db.py show --repo ggml-org/gemma-4-31B-it-GGUF --file gemma-4-31B-it-Q4_0.gguf
```

### 32,768 上下文、单槽实测

以短提示生成速度为指标，本轮五组分配中 **M6:M4 = 1.5,8.5** 最快，已登记为 SQLite **#104**。固定 99 个 GPU 层、Flash Attention 和 Q8 KV 缓存，每组先预热，再交替测 294-token 提示和短提示各三次，每次生成 64 tokens，关闭提示缓存。速度为三次中位数，单位为 tokens/s；加载耗时是当次观测，受文件缓存影响。

| 记录 | M6:M4 | 加载秒数 | 294-token 提示处理 | 该提示生成 | 短提示生成 |
|---|---|---:|---:|---:|---:|
| #104 | 1.5,8.5 | 18.1 | 85.71 | 9.53 | 9.67 |
| #103 | 2,8 | 32.2 | 87.80 | 9.27 | 9.40 |
| #102 | 2.5,7.5 | 28.2 | 90.30 | 9.06 | 9.19 |
| #100 | 3,7 | 78.3 | 91.96 | 8.88 | 8.98 |
| #101 | 4,6 | 38.2 | 97.42 | 8.54 | 8.72 |

Claude Code 的长提示验证使用 **#100（3,7）**。客户端报告输入 13,589 tokens、上下文 32,768，约 126 秒后回复 `OK`。若优先复现这次长提示验证，可在启动命令中改用 `-ts 3,7`。#104 的成绩来自短输入基准。M6 已通过临时隧道查询到 Gemma 的实际 ID 和上下文。

历史 #1–13 使用了多种上下文与启动参数，其中 #12 也采用 32,768 上下文。比较本轮分配比例时使用同一负载的 #100–104。
