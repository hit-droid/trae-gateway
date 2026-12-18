# trae-gateway (`traegw`) v0.2.0

**Trae 官方客户端接口的反代网关**：把 Trae（CN / INTL）的 `POST /api/ide/v1/llm_raw_chat` SSE 流翻译成 **四套标准协议**——

| 协议 | 端点 | 典型客户端 |
| --- | --- | --- |
| OpenAI Chat Completions | `POST /v1/chat/completions` | 任意 OpenAI SDK / ChatBox / Cherry Studio / Cline … |
| OpenAI legacy Completions | `POST /v1/completions` | 旧版 SDK、补全插件 |
| OpenAI Responses | `POST /v1/responses` | Responses API 客户端、Agents SDK |
| Anthropic Messages | `POST /v1/messages` | Claude Code、Anthropic SDK（`x-api-key` 或 `Bearer` 均可） |

外加多账号池（4 种负载均衡策略）、工具调用透传、按 API key 限流、OAuth 刷新令牌自动轮换、模型目录自动发现、聚合统计与 Prometheus 指标。

- 纯 Python 标准库（zero dependencies），Python ≥ 3.11
- `python -m traegw serve --config gateway.toml`；也有 `Dockerfile`

> **免责声明**
> Trae 上游协议为**逆向工程**所得（来自开源社区实测记录，见文末「协议依据」），**不保证**与官方当前版本一致，也**未由本仓库在真实账号上做过端到端验证**（本仓库没有可用的 Trae token，一切均由 fake 上游按社区文档模拟）。
> 本项目仅用于个人学习与技术研究；请遵守 Trae 的服务条款，使用自己的账号，自行承担限流、风控或封号的风险。不要用于商业转售或规模化滥用。

---

## 架构

```
   OpenAI SDK · Claude Code · curl · 任意客户端
        │  Bearer <api_key>  /  x-api-key: <api_key>
        ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ traegw  (ThreadingHTTPServer, 默认 127.0.0.1:8790)                             │
│                                                                                │
│  POST /v1/chat/completions · /v1/completions · /v1/responses · /v1/messages    │
│    ├─ api_keys 鉴权（hmac.compare_digest；/v1/messages 错误体为 Anthropic 形状）  │
│    ├─ 协议解析（adapt.PARSERS）→ 规范 messages/tools/tool_choice/采样参数         │
│    ├─ 限流（每 API key 令牌指纹；RPM + TPM）→ 429 + Retry-After + X-RateLimit-* │
│    ├─ 未知模型 → 目录发现（get_detail_param，best-effort）                       │
│    ├─ AccountPool（round-robin / least-inflight / least-failures / random）    │
│    ├─ 过期前 pre-flight 刷新（ExchangeToken，轮换 refresh_token → state_file）   │
│    ├─ 上游 POST /api/ide/v1/llm_raw_chat （永远 SSE，即使 stream=false）         │
│    ├─ 1001 → 刷新后同账号重试；账号级错误（1001/4008/4015/4019/网络/5xx）→ 换号   │
│    ├─ 请求级错误（4001/1005/4023/4027）→ 不换号，直接映射错误体                  │
│    └─ StreamAdapter：metadata/output/token_usage/done/error                    │
│         ├─ stream=true  → 各协议自己的 SSE 事件序列                              │
│         └─ stream=false → 各协议自己的完整响应对象                                │
│                                                                                │
│  GET  / · /health · /metrics · /v1/models · /v1/models/<id>                    │
│  GET  /admin/stats · /admin/catalog       POST /admin/reload                    │
│  POST /admin/stats/reset · /admin/catalog/refresh · /admin/refresh             │
└──────────────────────────────────────────────────────────────────────────────┘
        │
        ▼
   Trae 上游：CN  https://trae-api-cn.mchost.guru
              INTL https://core-normal.traeapi.us / core-normal.trae.ai / coresg-normal.trae.ai
   OAuth 刷新：CN  https://api.trae.com.cn / api.trae.cn
              INTL https://grow-normal.trae.ai / grow-normal.traeapi.us / growsg-normal.trae.ai
```

## 特性

| 能力 | 说明 |
| --- | --- |
| 四协议入口 | `/v1/chat/completions`（流/非流、`stream_options.include_usage`、`reasoning_content`）、`/v1/completions`（`prompt`/`echo`/流式 `text_completion`）、`/v1/responses`（`input`、`instructions`、`function_call`/`function_call_output`、`output_text`、流式 `response.*` 事件）、`/v1/messages`（Anthropic 形状：`content` blocks、`tool_use`/`tool_result`、`stop_reason`、`usage.input_tokens/output_tokens`） |
| 工具调用透传 | `tools` → Trae 原生 DTO（`parameters` 转 **JSON 字符串**、移除 `strict`、接受 Anthropic `input_schema`）；`tool_choice` 仅支持字符串语义（`none` 时不发 tools）；历史里的 `tool_calls` / `role:"tool"` / `tool_result` 全部保留；上游 `tool_calls` 增量 → OpenAI `tool_calls`、Anthropic `tool_use`、Responses `function_call` |
| 账号池与负载均衡 | `round-robin`（默认）/ `least-inflight` / `least-failures` / `random`；账号级失败指数退避冷却（`cooldown` → ×2 … 上限 600s），请求级错误不换号 |
| 限流 | 每个 API key 双维度限流：`rate_limit_rpm`（请求/分钟）+ `rate_limit_tpm`（token/分钟）；429 带 `Retry-After`、`X-RateLimit-Limit-Requests`、`X-RateLimit-Remaining-Requests`、`X-RateLimit-Limit-Tokens`、`X-RateLimit-Remaining-Tokens`；`traegw_rate_limited_total{limit}` |
| OAuth 刷新 | `POST …/oauth/ExchangeToken`（`ClientID ono9krqynydwx5`，轮换式 refresh token）；`auto_refresh` + `expires_at` 过期前 pre-flight 刷新；上游 `1001` → 刷新后**同账号重试**；新凭据持久化到 `state_file`（0600 原子写）；`POST /admin/refresh`、`traegw refresh`、`traegw_token_refreshes_total{outcome}` |
| 模型目录发现 | `POST /api/ide/v1/get_detail_param`（`solo_work_lite` / `chat_v3`）；`model_discovery = true` 后 `/v1/models` 合并目录项（`source: "config" \| "catalog"`）；`/v1/models/<id>` 单查；`/admin/catalog`、`/admin/catalog/refresh`、`traegw models --discover`；请求了未知模型时 best-effort 自动发现（`catalog_ttl` 控制缓存） |
| 统计 | 内存聚合 + 可选 `stats_file` 持久化：`totals` / `by_endpoint` / `by_model` / `by_account` / `by_status` / `errors` / `recent_errors`；`GET /admin/stats`、`POST /admin/stats/reset`、`traegw stats [--reset] [--json]` |
| 可观测 | `GET /health`（账号池、负载均衡器、限流、目录、刷新快照）、`GET /metrics`（Prometheus：请求/时延/TTFT/尝试/换号/token/流数/刷新/限流/目录 + `traegw_gateway_info{version}`）、JSONL 访问日志、`X-Request-Id` 全链路透传 |
| 运维 | `POST /admin/reload` 热重载 TOML（策略/限流/目录/统计/账号全量更新）；访问日志可选；`traegw doctor [--live]` 自检 |
| 工程质量 | **173 个 unittest**（含 fake Trae 上游的端到端测试：四协议流式+非流式+工具、限流、刷新、目录、负载均衡）、GitHub Actions（3.11/3.12/3.13 + 四协议冒烟 + 打包 + docker build）、`Dockerfile` |

## 快速开始（不需要 Trae 账号：fake 上游演示）

```bash
# 终端 1：假上游，监听 8799（模拟 chat SSE + 目录 + ExchangeToken 三个端点）
python examples/fake_upstream.py --port 8799

# 终端 2：网关，读取 examples/gateway.demo.toml
#   - 两个账号（demo-a 正常；demo-b 的 access token 被吊销 → 首次调用触发刷新+重试）
#   - model_discovery = true：/v1/models 会合并 fake 目录（catalog-alpha 等）
#   - stats_file / state_file 落在当前目录（traegw-demo-*.json）
python -m traegw serve --config examples/gateway.demo.toml
# traegw 0.2.0 listening on http://127.0.0.1:8790
#   accounts: demo-a(cn), demo-b(cn)
#   auth: api key required (1 key(s))

# 终端 3：按 OpenAI 的方式调用
curl -H "Authorization: Bearer sk-demo" http://127.0.0.1:8790/v1/models
curl -H "Authorization: Bearer sk-demo" http://127.0.0.1:8790/v1/models/catalog-alpha

curl -H "Authorization: Bearer sk-demo" -H "Content-Type: application/json" \
  -d '{"model":"demo-model","messages":[{"role":"user","content":"你好"}]}' \
  http://127.0.0.1:8790/v1/chat/completions

curl -N -H "Authorization: Bearer sk-demo" -H "Content-Type: application/json" \
  -d '{"model":"demo-model","messages":[{"role":"user","content":"你好"}],"stream":true}' \
  http://127.0.0.1:8790/v1/chat/completions

# 带工具（fake 上游的 tool-model 会回一个 get_weather tool_call）
curl -H "Authorization: Bearer sk-demo" -H "Content-Type: application/json" \
  -d '{"model":"tool-model","messages":[{"role":"user","content":"巴黎天气？"}],"tools":[{"type":"function","function":{"name":"get_weather","description":"查天气","parameters":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}]}' \
  http://127.0.0.1:8790/v1/chat/completions

# Anthropic Messages（Claude Code 风格；x-api-key 或 Bearer 都认）
curl -H "x-api-key: sk-demo" -H "Content-Type: application/json" -H "anthropic-version: 2023-06-01" \
  -d '{"model":"demo-model","max_tokens":128,"messages":[{"role":"user","content":"你好"}]}' \
  http://127.0.0.1:8790/v1/messages

# Responses API
curl -H "Authorization: Bearer sk-demo" -H "Content-Type: application/json" \
  -d '{"model":"demo-model","input":"你好"}' \
  http://127.0.0.1:8790/v1/responses

# legacy completions
curl -H "Authorization: Bearer sk-demo" -H "Content-Type: application/json" \
  -d '{"model":"demo-model","prompt":"你好"}' \
  http://127.0.0.1:8790/v1/completions

# 统计 & 刷新 & 目录
curl -H "Authorization: Bearer sk-demo" http://127.0.0.1:8790/admin/stats
curl -H "Authorization: Bearer sk-demo" -X POST http://127.0.0.1:8790/admin/refresh
curl -H "Authorization: Bearer sk-demo" -X POST -H "Content-Type: application/json" \
  -d '{"function":"chat_v3"}' http://127.0.0.1:8790/admin/catalog/refresh
```

任何 OpenAI SDK 只要把 `base_url` 指到 `http://127.0.0.1:8790/v1`、`api_key` 填 `sk-demo` 即可：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8790/v1", api_key="sk-demo")
resp = client.chat.completions.create(model="demo-model", messages=[{"role": "user", "content": "你好"}])
print(resp.choices[0].message.content)
```

Anthropic SDK：

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://127.0.0.1:8790", api_key="sk-demo")
msg = client.messages.create(model="demo-model", max_tokens=256, messages=[{"role": "user", "content": "你好"}])
print(msg.content[0].text)
```

## 真实使用

1. **准备 Trae access token**：用你自己的 Trae 账号，从官方客户端登录后的请求头里取 `x-ide-token`（CN 同时是 `Authorization: Cloud-IDE-JWT <token>` 的值；INTL 是 `Authorization: Bearer <token>`）。想要自动刷新，再把客户端里 `RefreshToken` 填进 `refresh_token`（可选）。本项目**不提供**登录取 token 的工具。
2. **写配置**：复制 `examples/gateway.toml` 为 `gateway.toml`（已在 `.gitignore` 里），填 `api_keys`、`models`、`[[accounts]]`。
3. **自检**：

   ```bash
   traegw doctor --config gateway.toml                       # 配置检查
   traegw doctor --config gateway.toml --live --model <id>   # 每个账号发一条 1-token 的 ping
   traegw refresh --config gateway.toml                      # 手动用 refresh_token 换新 token（写回 state_file）
   ```

4. **启动**：

   ```bash
   traegw serve --config gateway.toml
   ```

   或者纯环境变量模式（单个账号）：

   ```bash
   TRAEGW_TOKEN=... TRAEGW_REALM=cn TRAEGW_API_KEYS=sk-xxx TRAEGW_MODELS=deepseek-V3 \
   TRAEGW_MODEL_DISCOVERY=true TRAEGW_STATE_FILE=traegw-state.json traegw serve
   ```

   其它环境变量：`TRAEGW_REFRESH_TOKEN`、`TRAEGW_USER_ID`、`TRAEGW_DEVICE_ID`、`TRAEGW_LOAD_BALANCER`、`TRAEGW_RATE_LIMIT_RPM`、`TRAEGW_RATE_LIMIT_TPM`、`TRAEGW_CATALOG_FUNCTION`、`TRAEGW_STATS_FILE`、`TRAEGW_ACCESS_LOG`、`TRAEGW_AUTH_HOSTS`。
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
| | `api_keys` | `[]` | 客户端 `Authorization: Bearer`/`x-api-key` 白名单；**为空则完全开放**（启动时会提示） |
| | `models` | `[]` | `GET /v1/models` 返回的模型 id（不限制请求里能用的模型） |
| | `request_timeout` | `300` | 单次上游请求超时（秒） |
| | `max_attempts` | `4` | 每个请求最多尝试几个账号 |
| | `cooldown` | `60` | 账号级失败后的基础冷却秒数（指数退避，上限 600s） |
| | `access_log` | `""` | JSONL 访问日志路径；空则不写 |
| | `load_balancer` | `round-robin` | `round-robin` / `least-inflight` / `least-failures` / `random`（别名 `rr`、`least-connections`、`least-errors` 等） |
| | `rate_limit_rpm` | `0` | 每 API key 每分钟请求数上限（0 = 关）；也支持 `[server.rate_limit] rpm = …` |
| | `rate_limit_tpm` | `0` | 每 API key 每分钟 token 上限（0 = 关）；也支持 `[server.rate_limit] tpm = …` |
| | `model_discovery` | `false` | 把 Trae 模型目录合并进 `/v1/models`；也支持 `[server.catalog] enabled = true` |
| | `catalog_function` | `solo_work_lite` | 目录函数：`solo_work_lite` 或 `chat_v3`；也支持 `[server.catalog] function = …` |
| | `catalog_ttl` | `300` | 目录缓存秒数；也支持 `[server.catalog] ttl = …` |
| | `stats_file` | `""` | `/admin/stats` 的落盘 JSON（重启后保留） |
| | `state_file` | `""` | 刷新后的 token 持久化（0600 原子写）；重启后自动覆盖 config 里的旧 token |
| | `auto_refresh` | `true` | `refresh_token` 存在且 `expires_at` 临近时自动刷新 |
| | `refresh_skew` | `120` | 距过期多少秒内触发 pre-flight 刷新 |
| `[upstream]` | `hosts` | 按 `realm` 默认 | 覆盖所有账号的聊天 host（必须提供 `/api/ide/v1/llm_raw_chat`）；演示/测试用 |
| | `auth_hosts` | 按 `realm` 默认 | 覆盖所有账号的 OAuth ExchangeToken host；演示/测试/代理用 |
| `[[accounts]]` | `name` | `accountN` | 唯一名字（出现在日志/指标/健康检查里） |
| | `token` | 必填* | access token（有 `refresh_token` 时可留空，首次请求前刷新） |
| | `realm` | `cn` | `cn` 或 `intl`（决定 host 与鉴权头） |
| | `refresh_token` | `""` | 刷新令牌（轮换式）；启用自动刷新与 `/admin/refresh` |
| | `expires_at` | `0` | access token 过期时间（unix 秒）；驱动 pre-flight 刷新 |
| | `refresh_expires_at` | `0` | refresh token 过期时间（unix 秒，仅记录） |
| | `user_id` | `""` | 可选；发送 `x-uid`，并作为设备 id 的派生种子 |
| | `device_id` / `machine_id` | 由名字派生 | 可选；`X-Device-Id` / `X-Machine-Id` |

\* `token` 与 `refresh_token` 至少填一个。

## HTTP API

### 生成端点（四个协议共用一套账号池 / 限流 / 换号 / 刷新逻辑）

#### `POST /v1/chat/completions`

请求字段：`model`（必填）、`messages`（必填，OpenAI 格式）、`stream`（默认 `false`）、`stream_options.include_usage`、
`tools`、`tool_choice`、可选采样参数 `temperature` / `top_p` / `max_tokens`（或 `max_completion_tokens`）/ `stop` / `presence_penalty` / `frequency_penalty`。
`sessions_id`/`session_id` 可传（透传为上游 `session_id`）。其它未知字段忽略。

- `stream: false` → 标准 `chat.completion` 对象（含 `usage`、`message.tool_calls`、`message.reasoning_content`）。
- `stream: true` → 标准 SSE chunk 序列，末块 `finish_reason` 非空；`include_usage` 时追加 `choices: []` 的 usage 块；以 `data: [DONE]` 结束。
- 错误：`{"error": {"message", "type", "param", "code"}}`；`type` ∈ `invalid_request_error` / `authentication_error` / `rate_limit_error` / `upstream_error` / `server_error`。

#### `POST /v1/completions`

`model`、`prompt`（字符串；单元素数组也接受）、`stream`、`echo`（为真时响应文本带 prompt 前缀）、`max_tokens`、采样参数。
响应 `object: "text_completion"`，`choices[0].text`；流式 `data: {"object":"text_completion","choices":[{"text": …}]}` + `[DONE]`。

#### `POST /v1/responses`

`model`、`input`（字符串或 item 数组；`input_text`/`output_text`/`refusal`、`function_call`、`function_call_output` 均支持）、`instructions`、`stream`、`tools`、`tool_choice`、`max_output_tokens`（映射 `max_tokens`）。
`previous_response_id` 不支持（返回 400：网关无状态）。
非流式返回 `object: "response"`（`output` 数组含 `message` / `function_call` item，`output_text` 便捷字段，`usage` 同 OpenAI）。
流式事件：`response.created` → `response.in_progress` → `response.output_item.added` → `response.content_part.added` → `response.output_text.delta`… → `response.completed`（工具调用时为 `response.function_call_arguments.delta` 等）。

#### `POST /v1/messages`（Anthropic）

`model`、`max_tokens`、`system`（字符串或 blocks）、`messages`（`content` 可为字符串或 blocks 数组：`text`、`image`、`tool_use`、`tool_result`、`thinking`）、`tools`（`input_schema` 形式）、`tool_choice`、`stream`、`temperature`/`top_p`/`top_k`、`stop_sequences`。
鉴权：`x-api-key: <api_key>` 或 `Authorization: Bearer <api_key>`。
非流式返回 `{"type":"message","role":"assistant","content":[…],"stop_reason":"end_turn|tool_use|max_tokens","usage":{"input_tokens","output_tokens","cache_read_input_tokens"}}`。
流式事件：`message_start` → `content_block_start` → `content_block_delta`（`text_delta` / `input_json_delta`）→ `content_block_stop` → `message_delta` → `message_stop`。
错误体为 Anthropic 形状：`{"type":"error","error":{"type":"…","message":"…"}}`。

### 错误映射与换号策略

| Trae code | 含义 | 网关 HTTP | 是否换号 / 冷却 |
| --- | --- | --- | --- |
| 1001 | 鉴权失败 | 502 | 有 `refresh_token` 时先刷新并**同账号重试**；失败则换号 |
| 1005 | 套餐权益拒绝（模型级） | 403 | 否 |
| 3003 | pipeline 错误 | 502 | 否 |
| 4001 | 参数无效 | 400 | 否 |
| 4008 | 配额耗尽（账号级） | 429 | 是 |
| 4015 | 被上游拒绝 | 502 | 是 |
| 4019 | 风控 | 502 | 是 |
| 4023 | 模型未知 | 404 | 否 |
| 4027 | 工具 schema 校验失败 | 400 | 否 |
| — | 网络错误 / 超时 / HTTP 5xx | 502 | 是 |
| — | HTTP 408/429 或没有业务码的 401/403 | 对应状态 | 是 |

流式响应一旦已发出 200 头就无法换号：如果上游在流中途发 `error` 帧，网关按当前协议写一条错误事件（OpenAI：`data: {"error": …}` + `[DONE]`；Anthropic/Responses：协议原生 `error` 事件），并在访问日志记录 `error`。

### 其它端点

| 端点 | 鉴权 | 说明 |
| --- | --- | --- |
| `GET /v1/models` | 是 | OpenAI `{"object":"list","data":[…]}`；`source` 为 `config` 或 `catalog`（目录发现开启时合并） |
| `GET /v1/models/<id>` | 是 | 单个模型对象；未知 id → 404 `model_not_found` |
| `GET /health` | 否 | `status`、`version`、`uptime_seconds`、`accounts`、`available`、`account_states`、`load_balancer`、`rate_limit{rpm,tpm}`、`catalog{enabled,count,function,stale}`、`refresh{state_file,auto_refresh,refresh_skew,last_refresh}` |
| `GET /metrics` | 否 | Prometheus 文本（见下） |
| `GET /admin/stats` | 是 | 聚合统计：`totals`、`by_endpoint`、`by_model`、`by_account`、`by_status`、`errors`、`recent_errors`、`rate_limit`、`catalog` |
| `POST /admin/stats/reset` | 是 | 清零统计（不删 `stats_file` 文件本身，原子重写） |
| `GET /admin/catalog` | 是 | 目录快照：`enabled`、`function`、`count`、`fetched_at`、`stale`、`source`、`last_error`、模型列表 |
| `POST /admin/catalog/refresh` | 是 | 刷新目录；body 或 query 可带 `function`（`solo_work_lite`/`chat_v3`）；失败 502 `catalog_failed` |
| `POST /admin/refresh` | 是 | 用 `refresh_token` 换新 token；body `{"account": name}` 可选（缺省=全部有 refresh_token 的账号）；返回 `{ok, results:{name:{ok, error\|expires_at}}}`，未知账号 404 |
| `POST /admin/reload` | 是 | 重新读取启动时的 TOML（账号、api_keys、models、策略、限流、目录、统计、刷新）；同名同 token 账号保留冷却/计数状态 |
| `GET /` | 否 | 服务横幅与端点列表 |

限流响应（429）附带 `Retry-After`（秒）与 `X-RateLimit-Limit-Requests` / `X-RateLimit-Remaining-Requests` / `X-RateLimit-Limit-Tokens` / `X-RateLimit-Remaining-Tokens` 头；成功响应也带剩余量头。`/v1/messages` 的 429 也使用 Anthropic 错误体。

Prometheus 指标：`traegw_requests_total{path,status}`、`traegw_request_duration_seconds`(histogram)、`traegw_ttft_seconds`(histogram)、`traegw_upstream_attempts_total{account,outcome}`、`traegw_failovers_total{from,reason}`、`traegw_tokens_total{account,kind}`、`traegw_streams_active`、`traegw_token_refreshes_total{outcome}`、`traegw_rate_limited_total{limit}`、`traegw_catalog_refreshes_total{outcome}`、`traegw_gateway_info{version}`。

访问日志（`server.access_log`）每行一个 JSON：`ts`、`request_id`、`method`、`path`、`status`、`duration_ms`、`model`、`stream`、`account`、`attempts`、`prompt_tokens`、`completion_tokens`、`ttft_ms`、`error`。

## Trae 协议要点（逆向所得，可能过期）

| 项目 | CN | INTL |
| --- | --- | --- |
| 聊天入口 | `POST https://trae-api-cn.mchost.guru/api/ide/v1/llm_raw_chat` | 同路径，host：`core-normal.traeapi.us`、`core-normal.trae.ai`、`coresg-normal.trae.ai`（依次尝试） |
| 鉴权头 | `Authorization: Cloud-IDE-JWT <token>` + `x-ide-token: <token>` | `Authorization: Bearer <token>` + `x-ide-token: <token>` |
| 版本头 | `x-ide-version-code: 20260212`，`User-Agent: Trae CN/3.4.3` | `x-ide-version: 3.6.2`、`x-ide-version-code: 20260924`、`x-app-version(-code): 3.6.2 / 20260924`、`User-Agent: TraeClient/TTNet`、`store-country-code: us` |
| 公共头 | `X-App-Id: 6eefa01c-1036-4c7e-9ca5-d891f63bfcd8`、`x-plugin-channel: icube-ai`、`X-Request-Id`、`X-Device-Id`、`X-Machine-Id`、`x-uid`（可选） | 同左 |

请求体：`{"model_name": "...", "messages": [{"role": "system|user|assistant|tool", "content": [{"type":"text","text":"..."}]}], "stream": true, "tools": [...], "tool_choice": "auto"}`
— **`content` 必须是 parts 数组**，字符串会得到 HTTP 400 / code 4001。
**`tools` 是 Trae 原生 DTO**：`[{"type":"function","function":{"name","description","parameters":"<JSON 字符串>"}}]`（`parameters` 必须是字符串，不能有 `strict`；`tool_choice` 只能是字符串）。assistant 历史带 `tool_calls`，工具结果用 `{"role":"tool","tool_call_id":…,"content":[…]}`。schema 不合格 → 4027。

响应**永远是 SSE**（即使 `stream:false`），事件：`metadata`（model、session_id、…）、`output`（`response` 增量文本、`reasoning_content`、`tool_calls`）、
`token_usage`（`prompt_tokens`、`completion_tokens`、`total_tokens`、`cache_read_input_tokens`、`reasoning_tokens`…）、`done`（`finish_reason`）、`error`（`code`、`message`）。

### 目录发现

`POST /api/ide/v1/get_detail_param`，body `{"function":"solo_work_lite|chat_v3","config_names":null,"need_prompt":false,"current_config_info":null,"poly_prompt":true,"mode_type":null,"agent_type":null}`；
响应 `{"code":0,"Result":{"config_list":[{config_name, model_name, display_name, multimodal, toolcall_compatible}, …]}}`。目录与账号身份/套餐绑定（CN 与 SG 各约 47 个模型），所以刷新时从账号池取一个可用账号带鉴权头发出。

### OAuth 刷新

`POST {auth_host}/cloudide/api/v3/trae/oauth/ExchangeToken`，body `{"ClientID":"ono9krqynydwx5","RefreshToken":"…","ClientSecret":"-","UserID":"…"}`；
响应 `{"Result":{"Token","RefreshToken","TokenExpireAt"(ms),"RefreshExpireAt"(ms),"TokenExpireDuration"}}` — **refresh token 是轮换式的**（每次刷新都会换新的），所以网关把新凭据写回 `state_file`，并用 `stale_token` 参数避免并发重复刷新。4xx 视为刷新被拒（`refresh_rejected`），不切换 host。

### 协议依据

- [wangqi233/trae2api](https://github.com/wangqi233/trae2api) — `docs/PROTOCOL.md`、`src/auth.js`、`src/trae-client.js`
- [shuishuipingan/trae2api-hub](https://github.com/shuishuipingan/trae2api-hub) — `trae_client.py` 及其测试（含真实 SSE 帧样例）
- [autumnsentiment/Trae2api-cn](https://github.com/autumnsentiment/Trae2api-cn)

以上均为第三方开源项目的实测记录；协议属于非官方接口，官方客户端升级后字段/版本号可能变化，必要时请对照 `traegw/protocol.py` 顶部的常量更新。

## CLI

```text
traegw serve    [--config PATH] [--host H] [--port P] [--verbose]
traegw doctor   [--config PATH] [--live --model M]
traegw chat     [--config PATH] --model M "prompt" [--protocol chat|completions|responses|messages] [--stream] [--max-tokens N]
traegw models   [--config PATH] [--discover] [--verbose]
traegw stats    [--config PATH] [--reset] [--json]
traegw refresh  [--config PATH] [--account NAME]
traegw accounts [--config PATH]
traegw bench    [--config PATH] --model M [-n N] [-j C] [--stream]
traegw --version
```

- `doctor`：打印配置摘要、负载均衡、限流、目录、刷新、state/stats 文件、账号（token 打码）、host；`--live` 给每个账号发一条 `max_tokens=1` 的 ping 并报告事件序。
- `chat` / `models` / `stats` / `bench`：通过 HTTP 调用**正在运行的**网关（用配置里的 `host:port` 与第一个 api key）。`chat --protocol` 可选四种协议之一。
- `models --discover`：先调用 `/admin/catalog/refresh` 再列模型；`--verbose` 显示 `source` / display name 列。
- `refresh`：直接读配置，用 `refresh_token` 调 ExchangeToken 并写 `state_file`（不要求网关在运行）。
- `bench`：并发压测，输出 ok/errors、req/s、mean/p50/p90/p99。

## 测试

```bash
python -m unittest discover -s tests -v     # 173 tests
```

- `tests/support.py`：假 Trae 上游——chat SSE（`metadata → output… → token_usage → done`）、业务错误 1001/1005/4001/4008/4027、CN/INTL 鉴权头校验、parts 数组校验、tools DTO 校验、`tool-model` 工具调用流、目录端点 `get_detail_param`、`ExchangeToken` 轮换刷新、`TokenStore`/`AccountPool` 测试辅助。
- `test_protocol.py`：parts 规范化、消息角色、请求体白名单、tools/tool_choice 归一化、CN/INTL 头、SSE 解析。
- `test_translate.py`：流式 chunk / 聚合对象、usage 与 reasoning_content、tool_calls 拼接、错误帧分级、HTTP 错误体解析。
- `test_adapt.py`：四种协议的请求解析、响应渲染、流式适配器（Anthropic/Responses 事件序列、completions 文本、tool_calls）。
- `test_pool.py` / `test_ratelimit.py` / `test_stats.py` / `test_oauth.py` / `test_catalog.py`：账号池与负载均衡、限流、统计聚合与持久化、OAuth 刷新与状态文件、目录解析与快照。
- `test_server.py` + `test_server_v2.py`：端到端 —— 鉴权 401、`/v1/models`（含 404）、四协议流式/非流式/工具调用、`include_usage`、reasoning、4001 不换号、4008 换号、1005 不换号、429 限流及头、统计端点与持久化、目录发现与 `/admin/catalog*`、token 刷新（1001→刷新→重试成功、pre-flight 过期刷新、刷新失败换号、`/admin/refresh`）、负载均衡策略、热重载、访问日志。
- `test_cli.py`：`--version`、`doctor`（含退出码 2）、`accounts` 打码、`chat`（四协议）/ `models --discover` / `stats` / `bench` 走真实网关。

## 限制与注意事项

- **未在真实 Trae 账号上验证**：本仓库没有可用的 Trae token，所有上游行为均由 fake 上游按社区文档模拟；首次接入真实账号时请先跑 `traegw doctor --live`。
- **INTL 的 ExchangeToken 可能还需要 `DeviceInfo`/`DeviceProof`**（ECDSA P-256 签名）——本实现**未做**；CN 刷新按社区记录实现。若 INTL 刷新被拒（4xx），网关保留旧 token 继续用，不中断请求。
- **目录请求头未按第三方参考完整复制**（参考另有 `Origin`/`Referer`/`x-app-version: default`/`x-ide-version: 0.1.65` 等 SOLO 专用头，本实现未加）；若真实目录被拒，`/admin/catalog` 会给出 `last_error`。
- **刷新失败退避**（参考建议 30s→1800s 渐进）未做：刷新只在触发点尝试一次（pre-flight / 1001 重试 / `/admin/refresh` / `traegw refresh`）。
- 替代通道 `POST /api/agent/v3/llm_utils_chat` 未实现。
- `role: "tool"` 历史与 `tool_calls` 是否被真实上游接受未验证（已按第三方记录构造）。
- `previous_response_id` 不支持（无状态）；`/v1/completions` 不支持 `n > 1` 或 token 数组 prompt。
- 图片等非 text parts 原样透传，但未在真实上游验证。
- 账号池、限流、统计都是进程内的：单实例、无共享存储；多副本部署请各自独立配置。
- `api_keys` 为空即开放访问；默认只监听 `127.0.0.1`，对外暴露前请务必配置 `api_keys` 与防火墙/反代 TLS。
- 本项目与 Trae / 字节跳动无任何关联。

## License

[MIT](LICENSE)
