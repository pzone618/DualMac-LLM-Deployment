# Flint 双机启动与调优

除标注 M6 的步骤外，命令均在 M4 Pro 的工程根目录执行。M4 读取模型、提供聊天界面和 API，M6 通过 Thunderbolt Bridge 提供 RPC 算力，也可以作为聊天客户端。

## 选择模型

在 M4 的 `config/cluster.env` 中只启用一组双机模型。先确认外置盘已挂载、文件可读。

```bash
ls -lh /Volumes/LaCie/AI/models/ggml-org/Flint-GGUF/Flint-Q4_K_M.gguf
```

```bash
DISTRIBUTED_MODEL_REPO=ggml-org/Flint-GGUF
DISTRIBUTED_MODEL_FILE=Flint-Q4_K_M.gguf
```

首次部署需分别在 M6 执行 `scripts/worker/worker.sh setup`、在 M4 执行 `scripts/master/master.sh setup`，两端使用相同的 llama.cpp commit。

## 启动并检查

1. 从 M4 通过 SSH 启动 M6 worker。返回 `Already running: ai-worker-rpc` 即可继续。若提示 M6_IP 不是本机地址，检查是否误在 M4 本地执行了 worker 脚本。

   ```bash
   ssh leonyu@192.168.100.2 'cd ~/AI/dual-mac-cluster && scripts/worker/worker.sh start'
   ```

2. 在 M4 启动 master。如果刚更换模型或参数且 master 已在运行，先执行 `scripts/master/master.sh stop`，这会中断当前请求。

   ```bash
   scripts/master/master.sh start
   scripts/master/master.sh status
   ```

3. 等待模型加载。加载期间健康检查可能返回 HTTP 503，以下命令会重试。返回 `{"status":"ok"}` 后再核对模型 ID。

   ```bash
   curl -fsS --retry 90 --retry-delay 3 --retry-connrefused http://127.0.0.1:8083/health
   curl -fsS http://127.0.0.1:8083/v1/models
   ```

   在 M4 打开 [Flint 聊天界面](http://127.0.0.1:8083/)。如果持续未就绪，检查两端日志。

   ```bash
   scripts/master/master.sh logs
   ssh leonyu@192.168.100.2 'cd ~/AI/dual-mac-cluster && scripts/worker/worker.sh logs'
   ```

## 从 M6 使用 Flint

启动两端服务后，在 **M4 的另一个终端**执行下面的命令并保持终端开启。它使用启动 worker 时相同的 SSH 登录，将 M6 本机的 18083 转发到 M4 的 Flint 服务。M6 无需复制模型。隧道建立后终端通常没有输出。

```bash
ssh -NT -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -R 127.0.0.1:18083:127.0.0.1:8083 leonyu@192.168.100.2
```

在 **M6** 打开 [Flint 聊天界面](http://127.0.0.1:18083/)，或在 M6 终端执行以下命令检查并调用 API。

```bash
curl --noproxy '*' -fsS http://127.0.0.1:18083/health
curl --noproxy '*' -fsS http://127.0.0.1:18083/v1/models
curl --noproxy '*' -fsS http://127.0.0.1:18083/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"/Volumes/LaCie/AI/models/ggml-org/Flint-GGUF/Flint-Q4_K_M.gguf","messages":[{"role":"user","content":"Reply only OK."}],"max_tokens":128}'
```

已从 M6 实测健康检查返回 `ok`，聊天响应的 `choices[0].message.content` 返回 `OK`。若提示远程端口转发失败，可将命令中的 18083 换成 M6 的空闲端口，客户端地址同步修改。用完在 M4 的隧道终端按 Ctrl-C。如需从 M6 主动建立隧道，可按 [README 的 M6 转发步骤](../README.md#在-m6-通过-ssh-隧道调用-m4-的-api) 登录 M4；本次测试中该方向的非交互 SSH 认证未通过。

## Claude Code 和其他客户端

| 客户端设置 | M4 | M6（使用上面的隧道） |
|---|---|---|
| Claude Code 的 `ANTHROPIC_BASE_URL` | `http://127.0.0.1:8083` | `http://127.0.0.1:18083` |
| OpenAI 兼容客户端的 Base URL | `http://127.0.0.1:8083/v1` | `http://127.0.0.1:18083/v1` |

在运行 Claude Code 的那台 Mac 上编辑 `~/.claude/settings.json` 的 `env`。将 `ANTHROPIC_BASE_URL` 设为上表地址，`ANTHROPIC_AUTH_TOKEN` 填本地占位值 `local`，`ANTHROPIC_MODEL` 填模型列表的 `data[0].id`（上例中的完整 GGUF 路径）。若已配置 Sonnet、Opus 或 Haiku 的 `ANTHROPIC_DEFAULT_*_MODEL`，也将其指向相同 ID。使用代理时在已有 `NO_PROXY` 中保留或加入 `127.0.0.1,localhost`。新开 Claude Code 会话即可使用。

Claude Code 的系统提示和工具定义也会占用上下文。一次 VS Code 会话仅输入 `hi` 就产生了 15,150 tokens 的请求。M4 当前采用以下设置，重启 master 后日志确认单槽为 32,768 tokens，启用默认工具的 Claude Code 已成功处理 12,984 tokens 的提示。

```bash
CTX_SIZE=32768
TENSOR_SPLIT=3,7
EXTRA_ARGS="-fa on -ctk q8_0 -ctv q8_0 -np 1"
```

## 查看调优记录

```bash
python3 scripts/tuning/tuning_db.py show --repo ggml-org/Flint-GGUF --file Flint-Q4_K_M.gguf
```

Flint 的默认推荐记录为 **#89**。在上述 32,768 上下文、单槽、M6:M4 分配为 `3,7` 的配置下，短提示生成速度的三次中位数为 **34.12 tokens/s**。其他分配比例在相同上下文下的排名仍待实测。
