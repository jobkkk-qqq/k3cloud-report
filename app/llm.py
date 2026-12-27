"""OpenAI 兼容大模型客户端（默认对接 DeepSeek）。"""

import json
import re

import httpx

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"


class LLMError(RuntimeError):
    pass


def _endpoint(base_url: str) -> str:
    base = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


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

    payload = {
        "model": (cfg.get("model") or DEFAULT_MODEL).strip(),
        "messages": messages,
        "stream": False,
        "temperature": float(cfg.get("temperature", 0.0)) if temperature is None else temperature,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        resp = httpx.post(_endpoint(cfg.get("base_url", "")), json=payload, headers=headers, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise LLMError("大模型接口请求超时") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"无法连接大模型接口: {exc}") from exc

    if resp.status_code >= 400:
        detail = resp.text[:300]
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
        reply = chat(cfg, [{"role": "user", "content": "只回复 OK"}], max_tokens=5, timeout=30)
        return {"ok": True, "reply": reply.strip()[:50]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
