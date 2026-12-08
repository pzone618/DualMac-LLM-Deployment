# TranslateGemma 27B Q4_K_M 双机启动与调优

M4 Pro 从 LaCie 盘读取 GGUF 并在本机 8083 提供聊天和 API。M6 使用与 Flint 共用的 RPC worker（192.168.100.2:50052）。以下命令从 M4 的工程根目录执行。客户端模型 ID 为 `translategemma-27b-q4-k-m`。

## 准备与启动

首次部署请分别运行 M4 的 `scripts/master/master.sh setup` 和 M6 的 `scripts/worker/worker.sh setup`。此次测试使用 llama.cpp `61dbf49228c8a96b72e40c89d93cb7c003411f8c`，两端应使用同一版本。

```bash
ls -lh /Volumes/LaCie/AI/models/42ailab/TranslateGemma-27B-GGUF/translategemma-27b-it-Q4_K_M.gguf
ssh leonyu@192.168.100.2 'cd ~/AI/dual-mac-cluster && scripts/worker/worker.sh start'
```

若 worker 显示 `Already running`，可直接继续。临时从 Flint 切换时，先停止当前 master，再从调优库读取 TranslateGemma 的推荐分配并启动。以下方式保留工程中 Flint 的默认配置。TranslateGemma 在前台运行，保持该终端开启。

```bash
scripts/master/master.sh stop
repo=42ailab/TranslateGemma-27B-GGUF
file=translategemma-27b-it-Q4_K_M.gguf
split=$(python3 scripts/tuning/tuning_db.py env --repo "$repo" --file "$file" | sed -n 's/^TENSOR_SPLIT=//p')
test -n "$split" && GGML_RPC_NO_RDMA=1 ~/AI/llama.cpp/build/bin/llama-server \
  -m "/Volumes/LaCie/AI/models/$repo/$file" --alias translategemma-27b-q4-k-m \
  -ngl 99 -c 32768 -np 1 -ts "$split" -fa on -ctk q8_0 -ctv q8_0 \
  --rpc 192.168.100.2:50052 --host 127.0.0.1 --port 8083
```

若当前 8083 由前台启动的 Qwen4 或其他模型占用，先在对应终端按 Ctrl-C。要切回 Flint，在 TranslateGemma 终端按 Ctrl-C，再运行 `scripts/master/master.sh start`。

## 翻译 API 与 Claude Code

这个 GGUF 内嵌的聊天模板读取消息文本。调用时在文本里写明源语言和目标语言，并附上原文。下面示范英语译简体中文。

在 M4 的第二个终端检查接口。加载过程中可能出现 HTTP 503。待健康检查返回 `ok` 后，确认模型列表里的 ID，再发一条聊天请求。

```bash
curl -fsS --retry 100 --retry-delay 3 --retry-connrefused http://127.0.0.1:8083/health
curl -fsS http://127.0.0.1:8083/v1/models
curl -fsS http://127.0.0.1:8083/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"translategemma-27b-q4-k-m","messages":[{"role":"user","content":"Translate the following text from English into Simplified Chinese. Return only the translation: The library opens at nine."}],"max_tokens":128}'
```

在 M4 可打开 [聊天界面](http://127.0.0.1:8083/)。Claude Code 的用户配置通过 `modelPicker.options` 追加了 **TranslateGemma 27B · Q4_K_M**。后端就绪后，在新会话中使用 `/model translategemma-27b-q4-k-m`，或执行以下命令。模型选择器只更改请求携带的 ID；8083 当前加载的模型由 M4 启动命令决定。[Claude Code 模型选择器设置](https://code.claude.com/docs/en/settings-reference#modelpicker)

```bash
claude --model translategemma-27b-q4-k-m
```

Claude Code 默认工具会话的测试带入 6,594 个输入 tokens，返回了英文原句。要在 CLI 中做单次翻译，可禁用工具并设置专用系统提示。以下调用经过验证，返回“这家图书馆在九点开放。”：

```bash
claude -p --model translategemma-27b-q4-k-m --tools '' \
  --system-prompt 'You translate English into Simplified Chinese. Return only the Chinese translation.' \
  'Translate the following text from English into Simplified Chinese. Return only the translation.

The library opens at nine.'
```

### 从 M6 访问

如果已有 Flint 的 18083 隧道，直接复用。否则在 M4 另开终端运行并保持连接：

```bash
ssh -NT -o ExitOnForwardFailure=yes -R 127.0.0.1:18083:127.0.0.1:8083 leonyu@192.168.100.2
```

在 M6 打开 [聊天界面](http://127.0.0.1:18083/) 或运行 `curl --noproxy '*' -fsS http://127.0.0.1:18083/v1/models`。M6 上的 OpenAI 兼容客户端使用 `http://127.0.0.1:18083/v1`，Claude Code 使用 `http://127.0.0.1:18083`，模型 ID 均为 `translategemma-27b-q4-k-m`。

## 调优记录

```bash
python3 scripts/tuning/tuning_db.py show --repo 42ailab/TranslateGemma-27B-GGUF --file translategemma-27b-it-Q4_K_M.gguf
```


### 32,768 上下文的英译中实测

本轮四组分配中，按短句译文的生成速度，推荐 **M6:M4 = 0.5,9.5**（SQLite **#114**）。该参数给 M6 和 M4 的 GPU 层分配权重为 5:95，实际分配以完整层为单位。固定单槽、99 个 GPU 层参数、Flash Attention、Q8 KV 缓存。每组先预热，再测三组配对输入：会议短句和图书馆通知，各变换星期。使用相同英语原文、温度 0、关闭提示缓存，最多生成 200 tokens，要求自然结束并返回中文。速度为三次中位数，单位为 tokens/s。短句和通知均很短，此表衡量生成吞吐，未评估长文译文质量。

| SQLite 记录 | M6:M4 | 加载秒数 | 通知提示处理 | 通知译文生成 | 短句译文生成 |
|---|---|---:|---:|---:|---:|
| #114 | 0.5,9.5 | 8.0 | 49.80 | 8.76 | 11.25 |
| #112 | 2,8 | 18.1 | 67.63 | 10.18 | 10.11 |
| #113 | 1,9 | 12.0 | 65.35 | 10.30 | 10.11 |
| #111 | 3,7 | 60.2 | 70.47 | 9.73 | 9.85 |

M6 经临时 SSH 隧道验证了模型 ID 和 32,768 上下文。此前 #18–22 的负载和上下文设置可在 SQLite 查看；本表只对比同一翻译负载。
