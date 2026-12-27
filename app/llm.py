"""OpenAI 兼容大模型客户端（默认对接 DeepSeek，兼容 Qwen Token Plan 等接口）。"""

import json
import re
import time

import httpx

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"


class LLMError(RuntimeError):
    pass


class LLMConnectionError(LLMError):
    pass


def _endpoint(base_url: str) -> str:
    base = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _supports_temperature(model: str) -> bool:
    """部分聚合/配额模型（如 Qwen Token Plan 的 auto）不接受 temperature 参数。"""
    return (model or "").strip().lower() not in ("auto",)


def _supports_json_mode(model: str) -> bool:
    """auto 等聚合模型不一定支持 response_format，默认不发送，靠提示词约束 JSON。"""
    return (model or "").strip().lower() not in ("auto",)


def _headers(cfg: dict) -> dict:
    api_key = (cfg.get("api_key") or "").strip()
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }


def _post(cfg: dict, payload: dict, timeout: float) -> "httpx.Response":
    try:
        return httpx.post(_endpoint(cfg.get("base_url", "")), json=payload, headers=_headers(cfg), timeout=timeout)
    except httpx.TimeoutException as exc:
        raise LLMError("大模型接口请求超时") from exc
    except httpx.HTTPError as exc:
        raise LLMConnectionError(f"无法连接大模型接口: {exc}") from exc


def _param_error(resp: "httpx.Response", name: str) -> bool:
    if resp.status_code < 400:
        return False
    detail = (resp.text or "").lower()
    return name.lower() in detail and any(
        key in detail
        for key in ("does not support", "unsupported", "invalid_parameter", "extra_forbidden", "unknown parameter")
    )


def _temperature_error(resp: "httpx.Response") -> bool:
    return _param_error(resp, "temperature")


def _response_format_error(resp: "httpx.Response") -> bool:
    return _param_error(resp, "response_format")


def _content_from_obj(obj: dict) -> str:
    choices = obj.get("choices") or []
    if not choices:
        return ""
    choice = choices[0] or {}
    message = choice.get("delta") or choice.get("message") or {}
    content = message.get("content")
    return content if isinstance(content, str) else ""


def _stream_chat(cfg: dict, payload: dict, timeout: float) -> str:
    """以流式方式请求，边收边续连，避免长思考模型在网关 60 秒处断开连接。"""
    stream_payload = dict(payload)
    stream_payload["stream"] = True
    parts: list[str] = []
    try:
        with httpx.stream(
            "POST",
            _endpoint(cfg.get("base_url", "")),
            json=stream_payload,
            headers=_headers(cfg),
            timeout=timeout,
        ) as resp:
            if resp.status_code >= 400:
                body = resp.read().decode("utf-8", errors="replace")
                raise LLMError(f"大模型接口返回 {resp.status_code}: {body[:500]}")
            for line in resp.iter_lines():
                if not line:
                    continue
                line = line.strip()
                if line.startswith("data:"):
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("error"):
                        err = obj.get("error")
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        raise LLMError(f"大模型接口返回错误: {msg}")
                    if isinstance(obj, dict):
                        piece = _content_from_obj(obj)
                        if piece:
                            parts.append(piece)
                elif line.startswith("{"):
                    # 少数兼容网关在 stream=true 时仍返回普通 JSON
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        if obj.get("error"):
                            err = obj.get("error")
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            raise LLMError(f"大模型接口返回错误: {msg}")
                        piece = _content_from_obj(obj)
                        if piece:
                            parts.append(piece)
    except httpx.TimeoutException as exc:
        raise LLMError("大模型接口请求超时") from exc
    except httpx.HTTPError as exc:
        raise LLMConnectionError(f"无法连接大模型接口: {exc}") from exc
    return "".join(parts)


def chat(
    cfg: dict,
    messages: list[dict],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    json_mode: bool = False,
    timeout: float = 180.0,
) -> str:
    api_key = (cfg.get("api_key") or "").strip()
    if not api_key:
        raise LLMError("尚未配置大模型 API Key")

    model = (cfg.get("model") or DEFAULT_MODEL).strip()
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    configured_temp = cfg.get("temperature", None)
    if configured_temp is not None:
        effective_temp = float(configured_temp) if temperature is None else temperature
        if _supports_temperature(model) and effective_temp is not None:
            payload["temperature"] = effective_temp
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if json_mode and _supports_json_mode(model):
        payload["response_format"] = {"type": "json_object"}

    # auto 聚合/思考模型：关闭思考模式并走流式，避免长思考超时或 60 秒处被网关断开
    if model.lower() == "auto":
        payload["enable_thinking"] = False
        payload["reasoning_effort"] = "none"
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                content = _stream_chat(cfg, payload, timeout)
                if (content or "").strip():
                    return content
                last_exc = LLMError("大模型接口没有返回内容")
            except LLMConnectionError as exc:
                last_exc = exc
            if attempt < 2:
                time.sleep(1.5)
        raise last_exc or LLMError("无法连接大模型接口")

    resp = None
    connection_retries = 0
    for _ in range(4):
        try:
            resp = _post(cfg, payload, timeout)
        except LLMConnectionError:
            # 某些模型/网关不支持 response_format 或长请求会断开，先去参数重试；仍失败则改用流式
            if "response_format" in payload:
                payload.pop("response_format", None)
                continue
            if connection_retries < 1:
                connection_retries += 1
                time.sleep(1.0)
                continue
            return _stream_chat(cfg, payload, timeout)
        # 部分服务端模型会拒绝 temperature，自动去掉该参数重试
        if _temperature_error(resp) and "temperature" in payload:
            payload.pop("temperature", None)
            continue
        if _response_format_error(resp) and "response_format" in payload:
            payload.pop("response_format", None)
            continue
        break
    if resp is None:
        return _stream_chat(cfg, payload, timeout)

    if resp.status_code >= 400:
        detail = resp.text[:500]
        raise LLMError(f"大模型接口返回 {resp.status_code}: {detail}")
    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise LLMError("大模型返回格式异常") from exc
    return content or ""


def extract_json(text: str) -> dict:
    """从模型输出中解析 JSON（兼容代码块包裹）。"""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(raw[start : end + 1])
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    raise LLMError("大模型返回的内容不是合法 JSON")


def test_llm(cfg: dict) -> dict:
    try:
        reply = chat(cfg, [{"role": "user", "content": "只回复 OK"}], max_tokens=64, timeout=30)
        return {"ok": True, "reply": reply.strip()[:50]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
