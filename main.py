import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import httpx
import uvicorn
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse


def load_env(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("\"'")
                os.environ.setdefault(key, value)
    except OSError:
        return


load_env()


API_BASE = os.getenv("API_BASE", "https://api.v0.dev").rstrip("/")
API_KEY = os.getenv("API_KEY") or os.getenv("V0_API_KEY")
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "60"))
DEBUG = os.getenv("DEBUG", "").lower() in ("1", "true", "yes")
DEBUG_LOG = os.getenv("DEBUG_LOG", "debug.log")
DEBUG_STREAM = os.getenv("DEBUG_STREAM", "").lower() in ("1", "true", "yes")
STREAM_STABILITY_BUFFER = int(os.getenv("STREAM_STABILITY_BUFFER", "64"))

logger = logging.getLogger("v0gateway")
if DEBUG:
    logger.setLevel(logging.DEBUG)
    _fmt = logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    _sh = logging.StreamHandler()
    _sh.setFormatter(_fmt)
    logger.addHandler(_sh)
    _fh = logging.FileHandler(DEBUG_LOG, encoding="utf-8")
    _fh.setFormatter(_fmt)
    logger.addHandler(_fh)



MODEL_MAP = {
    "v0-mini": "v0-mini",
    "v0-pro": "v0-pro",
    "v0-max": "v0-max",
    "claude-haiku-4.5": "v0-mini",
    "claude-sonnet-4.6": "v0-pro",
    "claude-opus-4.6": "v0-max",
}

MODEL_ALIASES = {
    "v0-mini": ["claude-haiku-4.5"],
    "v0-pro": ["claude-sonnet-4.6"],
    "v0-max": ["claude-opus-4.6"],
}

SERVER_START_TS = int(time.time())


app = FastAPI(title="v0 OpenAI-Compatible Gateway", version="0.1.0")


def extract_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
                continue
            if not isinstance(part, dict):
                parts.append(str(part))
                continue
            part_type = part.get("type")
            if part_type == "text":
                parts.append(part.get("text", ""))
            elif part_type == "image_url":
                image_url = part.get("image_url") or {}
                url = image_url.get("url") if isinstance(image_url, dict) else image_url
                if url:
                    parts.append(f"[image] {url}")
        return "".join(parts)
    return str(content)


def build_prompt(messages: List[Dict[str, Any]]) -> Tuple[str, str]:
    system_parts: List[str] = []
    dialogue_parts: List[str] = []

    for msg in messages:
        role = (msg.get("role") or "").lower()
        content = extract_text(msg.get("content"))
        if not content:
            continue
        if role == "system":
            system_parts.append(content)
            continue
        label = role.capitalize() if role else "Message"
        dialogue_parts.append(f"{label}: {content}")

    system = "\n\n".join(system_parts).strip()
    if not dialogue_parts:
        return system, ""

    if len(dialogue_parts) == 1 and messages and (messages[0].get("role") or "").lower() == "user":
        return system, extract_text(messages[0].get("content")).strip()

    prompt = "\n".join(dialogue_parts).strip()
    return system, prompt


def resolve_model(model: Optional[str]) -> str:
    if not model:
        raise HTTPException(status_code=400, detail="Missing model")
    mapped = MODEL_MAP.get(model)
    if not mapped:
        raise HTTPException(status_code=404, detail=f"Unknown model: {model}")
    return mapped


def model_obj(model_id: str, alias_for: Optional[str] = None) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": model_id,
        "object": "model",
        "created": SERVER_START_TS,
        "owned_by": "v0",
    }
    if alias_for:
        payload["metadata"] = {"alias_for": alias_for}
    else:
        aliases = MODEL_ALIASES.get(model_id)
        if aliases:
            payload["metadata"] = {"aliases": aliases}
    return payload


async def v0_request(method: str, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    if not API_KEY:
        raise HTTPException(
            status_code=500,
            detail="Missing API key. Set API_KEY or V0_API_KEY in .env or environment.",
        )
    url = f"{API_BASE}{path}"
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        response = await client.request(method, url, headers=headers, json=payload)
        if response.status_code >= 400:
            try:
                detail = response.json()
            except json.JSONDecodeError:
                detail = response.text
            raise HTTPException(status_code=response.status_code, detail=detail)
        data = response.json()
        return data


def extract_assistant_message(chat: Dict[str, Any]) -> str:
    messages = chat.get("messages") or []
    for msg in reversed(messages):
        if msg.get("role") == "assistant" and msg.get("type") == "message":
            content = msg.get("content")
            if content:
                return content
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            content = msg.get("content")
            if content:
                return content
    return ""


def extract_assistant_message_and_finish(
    chat: Dict[str, Any],
) -> Tuple[str, Optional[str]]:
    messages = chat.get("messages") or []
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            content = msg.get("content") or ""
            finish = msg.get("finishReason") or None
            return content, finish
    return "", None


def sse_data(payload: str) -> str:
    return f"data: {payload}\n\n"


def extract_assistant_experimental_content(chat: Dict[str, Any]) -> Optional[Any]:
    messages = chat.get("messages") or []
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            return msg.get("experimental_content")
    return None


def extract_finish_reason_from_delta(delta: Any) -> Optional[str]:
    if isinstance(delta, dict):
        for key, value in delta.items():
            if key == "finishReason" and isinstance(value, list) and value:
                return value[0]
            found = extract_finish_reason_from_delta(value)
            if found:
                return found
    elif isinstance(delta, list):
        for item in delta:
            found = extract_finish_reason_from_delta(item)
            if found:
                return found
    return None


def lcp_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    idx = 0
    while idx < limit and a[idx] == b[idx]:
        idx += 1
    return idx


def render_experimental_content(exp: Any) -> str:
    if not isinstance(exp, list):
        return ""
    nodes: Optional[List[Any]] = None
    for item in exp:
        if isinstance(item, list) and len(item) >= 2 and item[0] == 0 and isinstance(item[1], list):
            nodes = item[1]
            break
    if nodes is None:
        return ""

    def render_inline(node: Any) -> str:
        if not isinstance(node, list) or not node:
            return ""
        node_type = node[0]
        if node_type == "AssistantMessageContentPart":
            return ""
        if node_type == "text":
            if len(node) >= 3 and isinstance(node[2], str):
                return node[2]
            return ""
        if node_type in ("p", "ul", "ol", "li") or (isinstance(node_type, str) and node_type.startswith("h")):
            return render_block(node)
        children_nodes = [child for child in node[2:] if isinstance(child, list)]
        children = "".join(render_inline(child) for child in children_nodes)
        if node_type == "strong":
            return f"**{children}**"
        if node_type in ("em", "i"):
            return f"*{children}*"
        if node_type == "code":
            return f"`{children}`"
        return children

    def render_list(node: Any, ordered: bool) -> str:
        children_nodes = [child for child in node[2:] if isinstance(child, list)]
        items: List[str] = []
        for idx, child in enumerate(children_nodes):
            if not child or child[0] != "li":
                continue
            li_attrs = child[1] if len(child) > 1 and isinstance(child[1], dict) else {}
            li_children = [c for c in child[2:] if isinstance(c, list)]
            li_content = "".join(render_inline(c) for c in li_children)
            if not li_content:
                continue
            if ordered:
                num = li_attrs.get("index", idx + 1)
                prefix = f"{num}. "
            else:
                prefix = "- "
            items.append(f"{prefix}{li_content}")
        return "\n".join(items)

    def render_block(node: Any) -> str:
        if not isinstance(node, list) or not node:
            return ""
        node_type = node[0]
        if node_type == "p":
            children_nodes = [child for child in node[2:] if isinstance(child, list)]
            return "".join(render_inline(child) for child in children_nodes)
        if node_type in ("ul", "ol"):
            return render_list(node, node_type == "ol")
        if isinstance(node_type, str) and node_type.startswith("h"):
            try:
                level = int(node_type[1])
            except (ValueError, IndexError):
                level = 1
            children_nodes = [child for child in node[2:] if isinstance(child, list)]
            children = "".join(render_inline(child) for child in children_nodes)
            return f"{'#' * level} {children}"
        if node_type == "li":
            children_nodes = [child for child in node[2:] if isinstance(child, list)]
            return "".join(render_inline(child) for child in children_nodes)
        return render_inline(node)

    def is_list(node_type: Any) -> bool:
        return node_type in ("ul", "ol")

    def is_block(node_type: Any) -> bool:
        return node_type in ("p", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6")

    def block_sep(curr_type: Any, next_type: Any) -> str:
        return "\n\n"

    parts: List[str] = []
    i = 0
    while i < len(nodes):
        node = nodes[i]
        node_type = node[0] if isinstance(node, list) and node else None
        content = render_block(node)
        if content:
            parts.append(content)
            j = i + 1
            next_type = None
            while j < len(nodes):
                nxt = nodes[j]
                next_type = nxt[0] if isinstance(nxt, list) and nxt else None
                next_content = render_block(nxt)
                if next_content:
                    break
                j += 1
            if next_type is not None and j < len(nodes):
                parts.append(block_sep(node_type, next_type))
        i += 1

    return "".join(parts)


def extract_thinking_from_exp(exp: Any) -> str:
    if not isinstance(exp, list):
        return ""
    nodes = None
    for item in exp:
        if isinstance(item, list) and len(item) >= 2 and item[0] == 0:
            raw = item[1]
            if isinstance(raw, list):
                nodes = raw
            elif isinstance(raw, dict):
                nodes = [raw[k] for k in sorted(raw.keys(), key=lambda x: int(x) if x.isdigit() else 0)]
            break
    if not nodes:
        return ""
    thinking_parts: List[str] = []
    for node in nodes:
        if not isinstance(node, list) or len(node) < 2:
            continue
        if node[0] != "AssistantMessageContentPart":
            continue
        attrs = node[1]
        if not isinstance(attrs, dict):
            continue
        part_obj = attrs.get("part")
        if not isinstance(part_obj, dict):
            continue
        if part_obj.get("type") != "task-thinking-v1":
            continue
        parts = part_obj.get("parts")
        if not parts:
            continue
        if isinstance(parts, dict):
            part_items = [parts[k] for k in sorted(parts.keys(), key=lambda x: int(x) if x.isdigit() else 0)]
        elif isinstance(parts, list):
            part_items = parts
        else:
            continue
        for part in part_items:
            if isinstance(part, dict):
                thought = part.get("thought")
                if thought and isinstance(thought, str):
                    thinking_parts.append(thought)
    return "".join(thinking_parts)


def extract_thinking_from_delta_raw(delta: Any) -> str:
    thoughts: List[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            if "thought" in value:
                thought_val = value.get("thought")
                if isinstance(thought_val, str):
                    thoughts.append(thought_val)
                elif isinstance(thought_val, list):
                    for item in thought_val:
                        if isinstance(item, str):
                            thoughts.append(item)
                        else:
                            collect(item)
                elif isinstance(thought_val, dict):
                    collect(thought_val)
            for v in value.values():
                collect(v)
        elif isinstance(value, list):
            for v in value:
                collect(v)

    collect(delta)
    return thoughts[-1] if thoughts else ""


def debug_dump(label: str, payload: Any) -> None:
    if not DEBUG:
        return
    try:
        dumped = json.dumps(payload, ensure_ascii=False, indent=2)
    except TypeError:
        dumped = str(payload)
    logger.debug("%s:\n%s", label, dumped)


def debug_stream_event(payload: Any) -> None:
    if not (DEBUG and DEBUG_STREAM):
        return
    try:
        dumped = json.dumps(payload, ensure_ascii=False, indent=2)
    except TypeError:
        dumped = str(payload)
    logger.debug("v0 stream event:\n%s", dumped)


def is_path_append_delta(delta: Any) -> bool:
    if not isinstance(delta, list) or len(delta) != 3:
        return False
    if delta[1] != 9 or delta[2] != 9:
        return False
    if not isinstance(delta[0], list) or not delta[0]:
        return False
    path_with_text = delta[0]
    return isinstance(path_with_text[-1], str) and all(isinstance(x, int) for x in path_with_text[:-1])


def apply_path_append(state: Any, path: List[int], text: str) -> bool:
    current = state
    for idx in path[:-1]:
        if isinstance(current, list):
            if idx < 0 or idx >= len(current):
                return False
            current = current[idx]
        elif isinstance(current, dict):
            key = str(idx)
            if key not in current:
                return False
            current = current[key]
        else:
            return False
    last_idx = path[-1]
    if isinstance(current, list):
        if last_idx < 0 or last_idx >= len(current):
            return False
        if isinstance(current[last_idx], str):
            current[last_idx] += text
            return True
    elif isinstance(current, dict):
        key = str(last_idx)
        if key in current and isinstance(current[key], str):
            current[key] += text
            return True
    return False


def apply_delta(state: Any, delta: Any) -> Any:
    if is_path_append_delta(delta):
        path_with_text = delta[0]
        path = path_with_text[:-1]
        text = path_with_text[-1]
        apply_path_append(state, path, text)
        return state

    if isinstance(delta, list):
        if len(delta) == 1:
            return delta[0]
        if len(delta) == 2:
            return delta[1]
        if len(delta) == 3 and delta[2] == 0:
            return None
        return state

    if isinstance(delta, dict):
        if delta.get("_t") == "a":
            if state is None or not isinstance(state, list):
                state = []

            removals: List[int] = []
            moves: List[Tuple[int, int]] = []
            inserts: List[Tuple[int, Any]] = []
            modifications: List[Tuple[int, Any]] = []

            for key, value in delta.items():
                if key == "_t":
                    continue
                if isinstance(key, str) and key.startswith("_"):
                    try:
                        index = int(key[1:])
                    except (ValueError, TypeError):
                        continue
                    if isinstance(value, list) and len(value) >= 3:
                        if value[2] == 0:
                            removals.append(index)
                        elif value[2] == 3:
                            try:
                                new_index = int(value[1])
                            except (ValueError, TypeError):
                                continue
                            moves.append((index, new_index))
                    continue
                try:
                    index = int(key)
                except (ValueError, TypeError):
                    continue
                if isinstance(value, list) and len(value) == 1:
                    inserts.append((index, value[0]))
                elif isinstance(value, list) and len(value) == 2:
                    modifications.append((index, value[1]))
                elif isinstance(value, list) and len(value) == 3 and value[2] == 0:
                    removals.append(index)
                else:
                    modifications.append((index, value))

            for index in sorted(removals, reverse=True):
                if 0 <= index < len(state):
                    state.pop(index)

            for index, new_index in moves:
                if 0 <= index < len(state):
                    item = state.pop(index)
                    if new_index < 0:
                        new_index = 0
                    if new_index > len(state):
                        new_index = len(state)
                    state.insert(new_index, item)

            for index, value in sorted(inserts, key=lambda x: x[0]):
                if index < 0:
                    index = 0
                if index > len(state):
                    state.extend([None] * (index - len(state)))
                state.insert(index, value)

            for index, value in modifications:
                if index < 0:
                    continue
                if index >= len(state):
                    state.extend([None] * (index - len(state) + 1))
                if isinstance(value, (dict, list)):
                    state[index] = apply_delta(state[index], value)
                else:
                    state[index] = value
            return state

        if state is None or not isinstance(state, dict):
            state = {}
        for key, value in delta.items():
            if isinstance(value, list) and len(value) == 3 and value[2] == 0:
                state.pop(key, None)
            else:
                state[key] = apply_delta(state.get(key), value)
        return state

    return state


@app.get("/v1/models")
async def list_models() -> JSONResponse:
    data = [
        model_obj("v0-mini"),
        model_obj("v0-pro"),
        model_obj("v0-max"),
        model_obj("claude-haiku-4.5", alias_for="v0-mini"),
        model_obj("claude-sonnet-4.6", alias_for="v0-pro"),
        model_obj("claude-opus-4.6", alias_for="v0-max"),
    ]
    return JSONResponse({"object": "list", "data": data})


@app.get("/v1/models/{model_id}")
async def get_model(model_id: str) -> JSONResponse:
    if model_id not in MODEL_MAP:
        raise HTTPException(status_code=404, detail=f"Unknown model: {model_id}")
    alias_for = None
    if model_id in MODEL_ALIASES:
        alias_for = None
    else:
        alias_for = MODEL_MAP.get(model_id)
        if alias_for == model_id:
            alias_for = None
    return JSONResponse(model_obj(model_id, alias_for=alias_for))


@app.post("/v1/chat/completions")
async def chat_completions(payload: Dict[str, Any] = Body(...)) -> JSONResponse:
    model = payload.get("model")
    messages = payload.get("messages") or []
    stream = bool(payload.get("stream", False))
    chat_id = payload.get("chat_id") or payload.get("conversation_id")

    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=400, detail="messages must be a non-empty array")

    v0_model = resolve_model(model)
    system, prompt = build_prompt(messages)
    if not prompt:
        raise HTTPException(status_code=400, detail="empty prompt")

    v0_config = payload.get("v0") or {}
    model_config: Dict[str, Any] = {
        "modelId": v0_model,
    }

    requested_response_mode: Optional[str] = None
    if isinstance(v0_config, dict):
        if "imageGenerations" in v0_config:
            model_config["imageGenerations"] = bool(v0_config["imageGenerations"])
        if "thinking" in v0_config:
            model_config["thinking"] = bool(v0_config["thinking"])
        if "responseMode" in v0_config:
            requested_response_mode = v0_config["responseMode"]

    v0_payload: Dict[str, Any] = {
        "message": prompt,
        "modelConfiguration": model_config,
    }
    if system:
        v0_payload["system"] = system
    if "attachments" in payload:
        v0_payload["attachments"] = payload["attachments"]
    if "metadata" in payload and isinstance(payload["metadata"], dict):
        v0_payload["metadata"] = payload["metadata"]

    if chat_id:
        path = f"/v1/chats/{chat_id}/messages"
    else:
        path = "/v1/chats"

    if stream:
        if requested_response_mode and requested_response_mode != "experimental_stream":
            raise HTTPException(
                status_code=400,
                detail="stream=true requires v0.responseMode=experimental_stream (or omit it).",
            )
    else:
        if requested_response_mode and requested_response_mode != "sync":
            raise HTTPException(
                status_code=400,
                detail="Only v0.responseMode=sync is supported when stream=false.",
            )

    if not stream:
        v0_payload["responseMode"] = "sync"
        v0_response = await v0_request("POST", path, v0_payload)
        assistant_content = extract_assistant_message(v0_response)

        msg_obj: Dict[str, Any] = {"role": "assistant", "content": assistant_content}
        exp = extract_assistant_experimental_content(v0_response)
        if exp is not None:
            thinking_text = extract_thinking_from_exp(exp)
            if thinking_text:
                msg_obj["reasoning_content"] = thinking_text

        completion = {
            "id": f"chatcmpl-{uuid.uuid4().hex}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": msg_obj,
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "v0_chat_id": v0_response.get("id"),
        }

        debug_dump("v0 last response", v0_response)
        debug_dump("client final response", completion)

        return JSONResponse(completion)

    async def event_generator():
        if not API_KEY:
            raise HTTPException(
                status_code=500,
                detail="Missing API key. Set API_KEY or V0_API_KEY in .env or environment.",
            )
        url = f"{API_BASE}{path}"
        headers = {
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
        }

        v0_payload["responseMode"] = "experimental_stream"

        chatcmpl_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        stream_timeout = httpx.Timeout(REQUEST_TIMEOUT, read=None)
        async with httpx.AsyncClient(timeout=stream_timeout) as client:
            async with client.stream("POST", url, headers=headers, json=v0_payload) as resp:
                if resp.status_code >= 400:
                    try:
                        detail = resp.json()
                    except Exception:
                        detail = await resp.aread()
                        detail = detail.decode("utf-8", errors="replace")
                    raise HTTPException(status_code=resp.status_code, detail=detail)

                role_chunk = {
                    "id": chatcmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                }
                yield sse_data(json.dumps(role_chunk, ensure_ascii=False))

                data_lines: List[str] = []
                final_finish: Optional[str] = None
                exp_state: Optional[Any] = None
                rendered_text = ""
                emitted_text = ""
                emitted_thinking = ""
                last_rendered_text = ""
                v0_final_content: Optional[str] = None
                last_v0_payload: Optional[Any] = None
                last_chat_text: Optional[str] = None
                stream_out_text = ""
                stream_out_reasoning = ""

                async for line in resp.aiter_lines():
                    if line is None:
                        continue
                    if line == "":
                        if not data_lines:
                            continue
                        data = "\n".join(data_lines)
                        data_lines = []
                        if data.strip() == "[DONE]":
                            break
                        try:
                            payload_obj = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        debug_stream_event(payload_obj)
                        last_v0_payload = payload_obj
                        obj_type = payload_obj.get("object")
                        if obj_type == "message.experimental_content.chunk":
                            delta = payload_obj.get("delta")
                            if exp_state is None:
                                exp_state = [[0, []]]
                            exp_state = apply_delta(exp_state, delta)
                            next_thinking = extract_thinking_from_delta_raw(delta)
                            if not next_thinking:
                                next_thinking = extract_thinking_from_exp(exp_state)
                            if next_thinking.startswith(emitted_thinking):
                                thinking_suffix = next_thinking[len(emitted_thinking):]
                            else:
                                thinking_suffix = ""
                            if thinking_suffix:
                                thinking_chunk = {
                                    "id": chatcmpl_id,
                                    "object": "chat.completion.chunk",
                                    "created": created,
                                    "model": model,
                                    "choices": [
                                        {"index": 0, "delta": {"reasoning_content": thinking_suffix}, "finish_reason": None}
                                    ],
                                }
                                yield sse_data(json.dumps(thinking_chunk, ensure_ascii=False))
                                emitted_thinking = next_thinking
                                stream_out_reasoning += thinking_suffix
                            rendered_text = render_experimental_content(exp_state)
                            if rendered_text:
                                if last_rendered_text:
                                    stable_len = lcp_len(last_rendered_text, rendered_text)
                                else:
                                    stable_len = len(rendered_text)
                                safe_len = max(0, stable_len - STREAM_STABILITY_BUFFER)
                                if safe_len > len(emitted_text):
                                    suffix = rendered_text[len(emitted_text):safe_len]
                                    content_chunk = {
                                        "id": chatcmpl_id,
                                        "object": "chat.completion.chunk",
                                        "created": created,
                                        "model": model,
                                        "choices": [
                                            {"index": 0, "delta": {"content": suffix}, "finish_reason": None}
                                        ],
                                    }
                                    yield sse_data(json.dumps(content_chunk, ensure_ascii=False))
                                    emitted_text += suffix
                                    stream_out_text += suffix
                                last_rendered_text = rendered_text
                            finish = extract_finish_reason_from_delta(delta)
                            if finish:
                                final_finish = finish
                        elif obj_type == "chat":
                            exp = extract_assistant_experimental_content(payload_obj)
                            if exp is not None:
                                exp_state = exp
                                next_thinking = extract_thinking_from_exp(exp_state)
                                if next_thinking.startswith(emitted_thinking):
                                    thinking_suffix = next_thinking[len(emitted_thinking):]
                                else:
                                    thinking_suffix = ""
                                if thinking_suffix:
                                    thinking_chunk = {
                                        "id": chatcmpl_id,
                                        "object": "chat.completion.chunk",
                                        "created": created,
                                        "model": model,
                                        "choices": [
                                            {"index": 0, "delta": {"reasoning_content": thinking_suffix}, "finish_reason": None}
                                        ],
                                    }
                                    yield sse_data(json.dumps(thinking_chunk, ensure_ascii=False))
                                    emitted_thinking = next_thinking
                                    stream_out_reasoning += thinking_suffix

                            if isinstance(payload_obj.get("text"), str):
                                last_chat_text = payload_obj.get("text")
                            if exp_state is not None:
                                rendered_text = render_experimental_content(exp_state)

                            if rendered_text:
                                if last_rendered_text:
                                    stable_len = lcp_len(last_rendered_text, rendered_text)
                                else:
                                    stable_len = len(rendered_text)
                                safe_len = max(0, stable_len - STREAM_STABILITY_BUFFER)
                                if safe_len > len(emitted_text):
                                    suffix = rendered_text[len(emitted_text):safe_len]
                                    content_chunk = {
                                        "id": chatcmpl_id,
                                        "object": "chat.completion.chunk",
                                        "created": created,
                                        "model": model,
                                        "choices": [
                                            {"index": 0, "delta": {"content": suffix}, "finish_reason": None}
                                        ],
                                    }
                                    yield sse_data(json.dumps(content_chunk, ensure_ascii=False))
                                    emitted_text += suffix
                                    stream_out_text += suffix
                                last_rendered_text = rendered_text

                            _, finish = extract_assistant_message_and_finish(payload_obj)
                            if finish:
                                final_finish = finish
                        continue

                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                        continue

                final_text = rendered_text or last_chat_text
                if final_text and final_text.startswith(emitted_text):
                    suffix = final_text[len(emitted_text):]
                    if suffix:
                        content_chunk = {
                            "id": chatcmpl_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [
                                {"index": 0, "delta": {"content": suffix}, "finish_reason": None}
                            ],
                        }
                        yield sse_data(json.dumps(content_chunk, ensure_ascii=False))
                        emitted_text += suffix
                        stream_out_text += suffix

                end_chunk = {
                    "id": chatcmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": final_finish or "stop"}],
                }
                yield sse_data(json.dumps(end_chunk, ensure_ascii=False))
                yield "data: [DONE]\n\n"

                client_payload: Dict[str, Any] = {"content": stream_out_text}
                if stream_out_reasoning:
                    client_payload["reasoning_content"] = stream_out_reasoning

                debug_dump("v0 last response", last_v0_payload)
                debug_dump("client final response", client_payload)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5333"))
    uvicorn.run(app, host=host, port=port)
