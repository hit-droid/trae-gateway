# trae-gateway (`traegw`)

OpenAI 兼容的 **Trae 反代网关**：把 Trae（CN / INTL）官方客户端接口 `POST /api/ide/v1/llm_raw_chat` 的 SSE 流，翻译成标准 OpenAI
`/v1/chat/completions`（流式 / 非流式）与 `/v1/models`，并加上多账号池、错误分级换号、冷却退避、Prometheus 指标与 JSONL 访问日志。

- 纯 Python 标准库（zero dependencies），Python ≥ 3.11
- 单文件部署：`python -m traegw serve --config gateway.toml`；也有 `Dockerfile`

> **免责声明**
> Trae 上游协议为**逆向工程**所得（来自开源社区实测记录，见文末「协议依据」），**不保证**与官方当前版本一致，也未由本仓库在真实账号上做过端到端验证。
> 本项目仅用于个人学习与技术研究；请遵守 Trae 的服务条款，使用自己的账号，自行承担限流、风控或封号的风险。不要用于商业转售或规模化滥用。

---

## 架构

```
                 OpenAI 兼容客户端（任意 SDK / ChatBox / Cherry Studio / curl …）
                                      │  Authorization: Bearer <api_key>
                                      ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ traegw  (ThreadingHTTPServer, 默认 127.0.0.1:8790)                        │
│                                                                          │
│  POST /v1/chat/completions                                               │
│    ├─ api_keys 鉴权 (hmac.compare_digest)                                 │
│    ├─ OpenAI messages → Trae parts 数组（字符串会被上游 4001 拒绝）          │
│    ├─ AccountPool.candidates()  账号轮询 / 冷却排序                         │
│    ├─ upstream: POST /api/ide/v1/llm_raw_chat  (永远 SSE, 即使 stream=false) │
│    ├─ 账号级错误 (1001/4008/4015/4019/网络/5xx) → 冷却 + 换下一个账号         │
│    ├─ 请求级错误 (4001/1005/4023) → 不换号，直接映射为 OpenAI error          │
│    └─ StreamTranslator: metadata/output/token_usage/done/error            │
│         ├─ stream=true  → chat.completion.chunk … data: [DONE]             │
│         └─ stream=false → chat.completion（聚合 content/reasoning/usage）   │
│                                                                          │
│  GET /v1/models · GET /health · GET /metrics · POST /admin/reload          │
└──────────────────────────────────────────────────────────────────────────┘
                                      │
                                      ▼
        Trae 上游：CN  https://trae-api-cn.mchost.guru
                   INTL https://core-normal.traeapi.us / core-normal.trae.ai / coresg-normal.trae.ai
```

## 特性

| 能力 | 说明 |
| --- | --- |
| OpenAI 兼容 | `POST /v1/chat/completions`（`stream` true/false、`stream_options.include_usage`）、`GET /v1/models` |
| SSE 翻译 | `metadata` / `output`(`response`、`reasoning_content`、`tool_calls`) / `token_usage` / `done` / `error` → OpenAI chunk 或聚合对象；`reasoning_content` 原样带出；usage 映射 `prompt_tokens_details.cached_tokens` |
| 账号池 | 多账号 round-robin；账号级失败自动换号并指数退避冷却（`cooldown` → ×2 → … 上限 600s）；请求级错误不换号 |
| 协议适配 | `messages[].content` 自动转 parts 数组；CN 用 `Cloud-IDE-JWT` + `x-ide-token`，INTL 用 `Bearer` + 较新 `x-ide-version-code`；`user_id` 派生稳定的 `X-Device-Id`/`X-Machine-Id` |
| 可观测 | `GET /health`（账号池快照）、`GET /metrics`（Prometheus 文本）、JSONL 访问日志、`X-Request-Id` 全链路透传 |
| 运维 | `POST /admin/reload` 热重载 TOML；CLI：`serve` / `doctor` / `chat` / `models` / `bench` / `accounts` |
| 工程质量 | 78 个 unittest（含 fake Trae 上游的端到端测试）、GitHub Actions（3.11/3.12/3.13 + 冒烟 + 打包 + docker build）、`Dockerfile` |

## 快速开始（不需要 Trae 账号：fake 上游演示）

```bash
# 终端 1：假上游，监听 8799（模拟 Trae 的 SSE 协议）
python examples/fake_upstream.py --port 8799

# 终端 2：网关，读取 examples/gateway.demo.toml（里面 upstream.hosts 指向假上游）
python -m traegw serve --config examples/gateway.demo.toml
# traegw 0.1.0 listening on http://127.0.0.1:8790
#   accounts: demo-a(cn)
#   auth: api key required (1 key(s))

# 终端 3：按 OpenAI 的方式调用
curl -H "Authorization: Bearer sk-demo" http://127.0.0.1:8790/v1/models

curl -H "Authorization: Bearer sk-demo" -H "Content-Type: application/json" \
  -d '{"model":"demo-model","messages":[{"role":"user","content":"你好"}]}' \
  http://127.0.0.1:8790/v1/chat/completions

curl -N -H "Authorization: Bearer sk-demo" -H "Content-Type: application/json" \
  -d '{"model":"demo-model","messages":[{"role":"user","content":"你好"}],"stream":true}' \
  http://127.0.0.1:8790/v1/chat/completions
```

任何 OpenAI SDK 只要把 `base_url` 指到 `http://127.0.0.1:8790/v1`、`api_key` 填 `sk-demo` 即可：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8790/v1", api_key="sk-demo")
resp = client.chat.completions.create(model="demo-model", messages=[{"role": "user", "content": "你好"}])
print(resp.choices[0].message.content)
```

## 真实使用

1. **准备 Trae access token**：用你自己的 Trae 账号，从官方客户端登录后的请求头里取 `x-ide-token`（CN 同时是 `Authorization: Cloud-IDE-JWT <token>` 的值；INTL 是 `Authorization: Bearer <token>`）。本项目**不提供**登录取 token 的工具，也不做自动刷新（配置里的 `refresh_token` 目前只是占位字段）。
2. **写配置**：复制 `examples/gateway.toml` 为 `gateway.toml`（已在 `.gitignore` 里），填 `api_keys`、`models`、`[[accounts]]`。
3. **自检**：

   ```bash
   traegw doctor --config gateway.toml                       # 配置检查
   traegw doctor --config gateway.toml --live --model <id>   # 每个账号发一条 1-token 的 ping
   ```
4. **启动**：

   ```bash
   traegw serve --config gateway.toml
   ```

   或者纯环境变量模式（单个账号）：

   ```bash
   TRAEGW_TOKEN=... TRAEGW_REALM=cn TRAEGW_API_KEYS=sk-xxx TRAEGW_MODELS=deepseek-V3 traegw serve
   ```

5. **热重载**：改完 `gateway.toml` 后 `curl -X POST -H "Authorization: Bearer <api_key>" http://127.0.0.1:8790/admin/reload`。

Docker：

```bash
docker build -t trae-gateway .
docker run --rm -p 8790:8790 -v "$PWD/gateway.toml:/config/gateway.toml" trae-gateway serve --config /config/gateway.toml
```

## 配置参考（TOML）

| 段 | 键 | 默认 | 说明 |
| --- | --- | --- | --- |
| `[server]` | `host` | `127.0.0.1` | 监听地址（默认只开本机） |
| | `port` | `8790` | 监听端口 |
| | `api_keys` | `[]` | 客户端 `Authorization: Bearer` 白名单；**为空则完全开放**（启动时会提示） |
| | `models` | `[]` | `GET /v1/models` 返回的模型 id（不会限制请求里能用的模型） |
| | `request_timeout` | `300` | 单次上游请求超时（秒） |
| | `max_attempts` | `4` | 每个请求最多尝试几个账号 |
| | `cooldown` | `60` | 账号级失败后的基础冷却秒数（指数退避，上限 600s） |
| | `access_log` | `""` | JSONL 访问日志路径；空则不写 |
| `[upstream]` | `hosts` | 按 `realm` 默认 | 覆盖所有账号的上游 host（必须提供 `/api/ide/v1/llm_raw_chat`）；演示/测试用 |
| `[[accounts]]` | `name` | `accountN` | 唯一名字（出现在日志/指标/健康检查里） |
| | `token` | 必填 | access token |
| | `realm` | `cn` | `cn` 或 `intl`（决定 host 与鉴权头） |
| | `user_id` | `""` | 可选；发送 `x-uid`，并作为设备 id 的派生种子 |
| | `device_id` / `machine_id` | 由名字派生 | 可选；`X-Device-Id` / `X-Machine-Id` |
| | `refresh_token` | `""` | 占位，暂未使用 |

## HTTP API

### `POST /v1/chat/completions`

请求字段：`model`（必填）、`messages`（必填，OpenAI 格式）、`stream`（默认 `false`）、`stream_options.include_usage`、可选采样参数
`temperature` / `top_p` / `max_tokens`（或 `max_completion_tokens`）/ `stop` / `presence_penalty` / `frequency_penalty`。
其它字段（`tools`、`tool_choice`、`n`、`logprobs` 等）会被忽略，不会转发给上游。

响应：

- `stream: false` → 标准 `chat.completion` 对象：

  ```json
  {
    "id": "chatcmpl-…", "object": "chat.completion", "created": 1700000000, "model": "deepseek-V3",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "你好"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 50, "completion_tokens": 21, "total_tokens": 71}
  }
  ```

- `stream: true` → 标准 SSE：首块 `delta: {"role":"assistant","content":…}`，`reasoning_content` 如有也会出现在 delta；
  最后一块 `finish_reason` 非空；`include_usage` 时追加一个 `choices: []` 的 usage 块；以 `data: [DONE]` 结束。
- 错误：`{"error": {"message", "type", "param", "code"}}`，`type` 为 `invalid_request_error` / `authentication_error` / `upstream_error` / `server_error`。

### 错误映射与换号策略

| Trae code | 含义 | 网关 HTTP | 是否换号 / 冷却 |
| --- | --- | --- | --- |
| 1001 | 鉴权失败 | 502 | 是 |
| 1005 | 套餐权益拒绝（模型级） | 403 | 否 |
| 3003 | pipeline 错误 | 502 | 否 |
| 4001 | 参数无效（如模型不在目录） | 400 | 否 |
| 4008 | 配额耗尽（账号级） | 429 | 是 |
| 4015 | 被上游拒绝 | 502 | 是 |
| 4019 | 风控 | 502 | 是 |
| 4023 | 模型未知 | 404 | 否 |
| — | 网络错误 / 超时 / HTTP 5xx | 502 | 是 |
| — | HTTP 408/429 或没有业务码的 401/403 | 对应状态 | 是 |

流式响应一旦已发出 200 头就无法换号：如果上游在流中途发 `error` 帧，网关会写一条 `data: {"error": …}` 再写 `data: [DONE]`，并在访问日志记录 `error`。

### 其它端点

| 端点 | 说明 |
| --- | --- |
| `GET /v1/models` | OpenAI `{"object":"list","data":[…]}`，来自 `server.models`（需要鉴权） |
| `GET /health` | `{"status":"ok","version","uptime_seconds","accounts","available","account_states":[…]}`（无需鉴权，默认只监听本机） |
| `GET /metrics` | Prometheus 文本：`traegw_requests_total{path,status}`、`traegw_request_duration_seconds`(histogram)、`traegw_ttft_seconds`(histogram)、`traegw_upstream_attempts_total{account,outcome}`、`traegw_failovers_total{from,reason}`、`traegw_tokens_total{account,kind}`、`traegw_streams_active`、`traegw_gateway_info{version}` |
| `POST /admin/reload` | 重新读取启动时的 TOML（账号、api_keys、models、上限）；同名同 token 的账号保留冷却/计数状态（需要鉴权） |
| `GET /` | 服务横幅与端点列表 |

访问日志（`server.access_log`）每行一个 JSON：`ts`、`request_id`、`method`、`path`、`status`、`duration_ms`、`model`、`stream`、`account`、`attempts`、`prompt_tokens`、`completion_tokens`、`ttft_ms`、`error`。

## Trae 协议要点（逆向所得，可能过期）

| 项目 | CN | INTL |
| --- | --- | --- |
| 聊天入口 | `POST https://trae-api-cn.mchost.guru/api/ide/v1/llm_raw_chat` | 同路径，host：`core-normal.traeapi.us`、`core-normal.trae.ai`、`coresg-normal.trae.ai`（依次尝试） |
| 鉴权头 | `Authorization: Cloud-IDE-JWT <token>` + `x-ide-token: <token>` | `Authorization: Bearer <token>` + `x-ide-token: <token>` |
| 版本头 | `x-ide-version-code: 20260212`，`User-Agent: Trae CN/3.4.3` | `x-ide-version: 3.6.2`、`x-ide-version-code: 20260924`、`x-app-version(-code): 3.6.2 / 20260924`、`User-Agent: TraeClient/TTNet`、`store-country-code: us` |
| 公共头 | `X-App-Id: 6eefa01c-1036-4c7e-9ca5-d891f63bfcd8`、`x-plugin-channel: icube-ai`、`X-Request-Id`、`X-Device-Id`、`X-Machine-Id`、`x-uid`（可选） | 同左 |

请求体：`{"model_name": "...", "messages": [{"role": "system|user|assistant", "content": [{"type":"text","text":"..."}]}], "stream": true}`
— **`content` 必须是 parts 数组**，字符串会得到 HTTP 400 / code 4001；未列出的字段不要乱加（参数白名单见 `traegw/protocol.py`）。

响应**永远是 SSE**（即使 `stream:false`），事件：`metadata`（model、session_id、…）、`output`（`response` 增量文本、`reasoning_content`、`tool_calls`）、
`token_usage`（`prompt_tokens`、`completion_tokens`、`total_tokens`、`cache_read_input_tokens`、`reasoning_tokens`…）、`done`（`finish_reason`）、`error`（`code`、`message`）。

### 协议依据

- [wangqi233/trae2api](https://github.com/wangqi233/trae2api) — `docs/PROTOCOL.md`、`src/auth.js`、`src/trae-client.js`
- [shuishuipingan/trae2api-hub](https://github.com/shuishuipingan/trae2api-hub) — `trae_client.py` 及其测试（含真实 SSE 帧样例）
- [autumnsentiment/Trae2api-cn](https://github.com/autumnsentiment/Trae2api-cn)

以上均为第三方开源项目的实测记录；协议属于非官方接口，官方客户端升级后字段/版本号可能变化，必要时请对照 `traegw/protocol.py` 顶部的常量更新。

## CLI

```text
traegw serve    [--config PATH] [--host H] [--port P] [--verbose]
traegw doctor   [--config PATH] [--live --model M]
traegw chat     [--config PATH] --model M "prompt" [--stream] [--max-tokens N]
traegw models   [--config PATH]
traegw bench    [--config PATH] --model M [-n N] [-j C] [--stream]
traegw accounts [--config PATH]
```

- `doctor`：打印配置摘要、账号（token 打码）、host；`--live` 给每个账号发一条 `max_tokens=1` 的 ping 并报告事件序。
- `chat` / `models` / `bench`：通过 HTTP 调用**正在运行的**网关（用配置里的 `host:port` 与第一个 api key）。
- `bench`：并发压测，输出 ok/errors、req/s、mean/p50/p90/p99。

## 测试

```bash
python -m unittest discover -s tests -v
```

- `tests/support.py`：假 Trae 上游（chunked SSE：`metadata → output… → token_usage → done`，以及 1001/1005/4001/4008 错误路径、CN/INTL 鉴权头校验、parts 数组校验）。
- `test_protocol.py`：parts 规范化、消息角色、请求体白名单、CN/INTL 头、SSE 解析。
- `test_translate.py`：流式 chunk / 聚合对象、usage 与 reasoning_content、tool_calls 拼接、错误帧分级、HTTP 错误体解析。
- `test_pool.py`：轮询、realm 过滤、冷却与指数退避、成功后清冷却、热重载保留状态。
- `test_server.py`：端到端 —— 鉴权 401、`/v1/models`、非流式/流式、`include_usage`、reasoning、4001 不换号、4008 换号、1005 不换号、401→1001 换号、全部耗尽 429、网络错误 502、INTL 头、热重载、访问日志。
- `test_cli.py`：`--version`、`doctor`（含退出码 2）、`accounts` 打码、`chat` / `models` / `bench` 走真实网关。

## 限制与注意事项

- **未在真实 Trae 账号上验证**：本仓库没有可用的 Trae token，所有上游行为均由 fake 上游按社区文档模拟；首次接入真实账号时请先跑 `traegw doctor --live`。
- 未实现 token 自动刷新（`refresh_token` 未使用）、未实现 `/v1/completions`、`/v1/responses`（返回 501）。
- 请求里的 `tools` / `tool_choice` 不会发往上游；但上游 `output` 里的 `tool_calls` 会被翻译进响应。
- 图片等非 text parts 原样透传，但未在真实上游验证。
- 账号池是进程内的：单实例、无共享存储；多副本部署请各自独立配置账号。
- `api_keys` 为空即开放访问；默认只监听 `127.0.0.1`，对外暴露前请务必配置 `api_keys` 与防火墙/反代 TLS。
- 本项目与 Trae / 字节跳动无任何关联。

## License

[MIT](LICENSE)
