# v0 → OpenAI Compatible Gateway (v0-mini/pro/max)

## 文档结论（v0 Platform API）
- 创建对话：`POST /v1/chats`，请求体包含 `message`，可选 `system`、`attachments`、`modelConfiguration`。`modelConfiguration` 支持 `modelId`（`v0-mini|v0-pro|v0-max`）、`imageGenerations`、`thinking`、`responseMode`（`sync|async|experimental_stream`）。来源：v0 Platform API Create Chat。  
- 发送消息：`POST /v1/chats/{chatId}/messages`，请求体包含 `message`，可选 `attachments`、`system`、`modelConfiguration`（同上）。来源：v0 Platform API Send Message。  
- 平台 API 基础域名为 `https://api.v0.dev`，并要求 API Key 认证（文档以 `V0_API_KEY` 环境变量为例）。来源：v0 Platform API Overview。  

## 实现总结
- 已实现 OpenAI-compatible 接口：
  - `GET /v1/models`
  - `GET /v1/models/{model}`
  - `POST /v1/chat/completions`
- 网关请求 v0 Platform API：
  - 无 `chat_id` 时调用 `POST /v1/chats`
  - 提供 `chat_id` 时调用 `POST /v1/chats/{chatId}/messages`
  - 强制使用 `responseMode=sync`

## 模型映射
- `v0-mini` ↔ `claude-haiku-4.5`
- `v0-pro` ↔ `claude-sonnet-4.6`
- `v0-max` ↔ `claude-opus-4.6`

网关接收 `v0-*` 或 `claude-*`，内部统一映射到 v0 的 `modelId`。

## 测试输入输出（v0-mini）
测试日期：2026-03-13  
脚本：`scripts/test_gateway.py`  
输出保存：`scripts/test_output.json`

### 输入
```json
{
  "model": "v0-mini",
  "messages": [
    {
      "role": "user",
      "content": "hi"
    }
  ]
}
```

### 输出（节选）
```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 1773407403,
  "model": "v0-mini",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "Hey! 👋 I'm v0, Vercel's AI assistant. ..."
      },
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "total_tokens": 0
  },
  "v0_chat_id": "m4nMHse8XSb"
}
```

## 运行方式
1. `.env` 中配置：
   - `API_BASE=https://api.v0.dev`
   - `API_KEY=...`
2. 安装依赖：`pip install -r requirements.txt`
3. 启动服务：`uvicorn main:app --host 0.0.0.0 --port 8000`

## 已知限制 / 备注
- 已支持 `stream=true` 的真正增量输出：基于 `message.experimental_content.chunk` 增量事件，实时拼接并输出 SSE chunk。
- `usage` 计数为 0（v0 API 未返回 token 统计）。
- 仅处理文本内容；图片块会转为占位文本。
- v0 的 `chat.text` 与 `experimental_content` 在空格/换行处偶有差异（例如换行前多空格）。流式输出以 `experimental_content` 渲染结果为准，避免“前缀不匹配导致无法补齐”而截断。

## 流式测试输入输出（stream=true）
测试日期：2026-03-13  
脚本：`scripts/test_gateway_stream.py`  
输出保存：`scripts/test_stream_output.txt`

### 输入
```json
{
  "model": "v0-mini",
  "stream": true,
  "messages": [
    {
      "role": "user",
      "content": "hi"
    }
  ]
}
```

### 输出（节选）
```text
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1773413899,"model":"v0-mini","choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":null}]}
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1773413899,"model":"v0-mini","choices":[{"index":0,"delta":{"content":"Hey! 👋 I'm v0, ..."},"finish_reason":null}]}
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1773413899,"model":"v0-mini","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}
data: [DONE]
```

## 增量流式解析结论
- v0 的 `experimental_stream` 返回的是 SSE 事件序列，既包含完整 `chat` 对象，也包含多次 `message.experimental_content.chunk` 增量事件。
- 初始 `chat` 事件里的 assistant `experimental_content` 为空数组结构（`[[0, []]]`），随后通过 `message.experimental_content.chunk` 逐步构建内容。
- `message.experimental_content.chunk` 的 `delta` 主要有两类：
  - `dict` 结构（带 `_t` 标记）用于追加/更新树状节点（如 `p`、`ul`、`li`、`text`）。
  - `list` 结构的“路径追加”补丁（形如 `[[...path, "text"], 9, 9]`）用于在特定路径的文本节点追加片段。
- 将 assistant 的 `experimental_content` 按节点渲染为文本，可与 `message.content` 基本一致（常见差异是换行前空格），作为“真正增量流式”输出的可靠来源。

## 近期排查与修复（流式输出 / reasoning）
1. **增量内容截断**
   - 原因：`chat.text` 与 `experimental_content` 在空格/换行处偶发差异，导致末尾补齐判断前缀失败。
   - 处理：流式输出改为以 `experimental_content` 的渲染结果为准；结束时补齐基于该渲染结果。
2. **结构回填导致早发分隔符**
   - 引入稳定前缀缓冲：`STREAM_STABILITY_BUFFER`（默认 64），仅输出“稳定前缀 - 缓冲区”，降低回填导致的乱序风险。
3. **reasoning_content 过晚输出**
   - 原因：仅依赖 `apply_delta` 还原后的状态，早期 `thought` 未被及时拼出。
   - 处理：新增 `extract_thinking_from_delta_raw`，直接从 `delta` 中抓取 `thought`，优先实时输出；再回退到 `exp_state`。
4. **调试与验证**
   - 新增 `DEBUG_STREAM=1`：在 `DEBUG=1` 时实时打印每条 v0 SSE 事件（仅用于排查）。
   - `scripts/test_gateway_stream.py` 现在会对比流式输出、最终日志与 v0 最终内容，验证完整性与一致性。

## 参考文档
- Create Chat: https://v0.app/docs/api/platform/reference/chats/create
- Send Message: https://v0.app/docs/api/platform/reference/chats/send-message
- Platform API Overview: https://v0.app/docs/api/platform/overview
