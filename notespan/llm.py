"""Minimal LLM API client (OpenAI-compatible chat completions / Anthropic messages).

Advanced feature only: used by the element-graph generator when the user enables
and configures an API in Settings. No network calls happen otherwise.
"""
import json
import urllib.error
import urllib.parse
import urllib.request


class LlmError(Exception):
    pass


def _post_json(url: str, payload: dict, headers: dict, timeout: float):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read(600).decode("utf-8", "replace")
        except Exception:
            pass
        raise LlmError(f"HTTP {e.code}: {detail or e.reason}") from None
    except urllib.error.URLError as e:
        raise LlmError(f"无法连接模型 API：{e.reason}") from None
    except (TimeoutError, OSError) as e:
        raise LlmError(f"模型 API 请求失败：{e}") from None
    try:
        return json.loads(body.decode("utf-8"))
    except Exception as e:
        raise LlmError(f"模型 API 返回非 JSON：{body[:200]!r}") from e


def _openai_url(base_url: str) -> str:
    base = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    path = urllib.parse.urlparse(base).path or ""
    if path.endswith("/chat/completions"):
        return base
    if path in ("", "/"):
        return base + "/v1/chat/completions"
    if path.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/chat/completions"


def _anthropic_url(base_url: str) -> str:
    base = (base_url or "https://api.anthropic.com").strip().rstrip("/")
    path = urllib.parse.urlparse(base).path or ""
    if path.endswith("/messages"):
        return base
    if path.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def chat(provider: str, base_url: str, api_key: str, model: str,
         system: str, user: str, timeout: float = 120.0,
         temperature: float = 0.0, max_tokens: int = None) -> str:
    """Send one chat request and return the assistant text."""
    if not api_key:
        raise LlmError("未配置 API Key")
    if not model:
        raise LlmError("未配置模型名称")
    prov = (provider or "openai").strip().lower()
    if prov in ("anthropic", "claude"):
        url = _anthropic_url(base_url)
        payload = {
            "model": model,
            "max_tokens": int(max_tokens or 4096),
            "temperature": temperature,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        resp = _post_json(url, payload, headers, timeout)
        parts = []
        for block in resp.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        text = "\n".join(parts).strip()
    else:
        url = _openai_url(base_url)
        payload = {
            "model": model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        headers = {"Authorization": f"Bearer {api_key}"}
        resp = _post_json(url, payload, headers, timeout)
        choices = resp.get("choices") or []
        if not choices:
            raise LlmError("模型 API 返回空 choices")
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "").strip()
    if not text:
        raise LlmError("模型返回空内容")
    return text


def extract_json(text: str):
    """Parse a JSON object from a model reply (tolerates ```json fences / prose)."""
    s = (text or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    try:
        return json.loads(s)
    except Exception:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(s[start:end + 1])
        except Exception as e:
            raise LlmError(f"模型返回的 JSON 无法解析：{e}") from None
    raise LlmError("模型返回里没有找到 JSON 对象")
