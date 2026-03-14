# v0 OpenAI-Compatible Gateway

## 安装

1. 安装依赖

```bash
pip install -r requirements.txt
```

## 配置

在项目根目录创建 `.env` 或设置环境变量：

```env
API_BASE=https://api.v0.dev
API_KEY=your_api_key_here
```

可选：

```env
V0_API_KEY=your_api_key_here
HOST=0.0.0.0
PORT=5333
DEBUG=1
DEBUG_LOG=debug.log
DEBUG_STREAM=1
STREAM_STABILITY_BUFFER=64
```

说明：
- `API_KEY` 或 `V0_API_KEY` 二选一。
- `DEBUG=1` 会输出调试日志。
- `DEBUG_STREAM=1` 会实时打印 v0 的 SSE 事件（排查用）。
- `STREAM_STABILITY_BUFFER` 用于增量输出稳定前缀缓冲，值越小越实时但更容易受结构回填影响。

## 启动

```bash
uvicorn main:app --host 0.0.0.0 --port 5333
```

或使用环境变量：

```bash
uvicorn main:app --host "$HOST" --port "$PORT"
```
