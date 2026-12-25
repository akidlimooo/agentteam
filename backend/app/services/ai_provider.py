"""AI 提供方：OpenAI 兼容云端 API 与本地模型（Ollama）可配置切换。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx


@dataclass(slots=True)
class ProviderConfig:
    provider: str
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    local_url: str = "http://127.0.0.1:11434"
    local_model: str = "qwen2.5:7b"


class ProviderError(RuntimeError):
    pass


class BaseProvider:
    name = "base"

    def __init__(self, config: ProviderConfig, timeout: float = 120.0) -> None:
        self.config = config
        self.timeout = timeout

    async def chat(self, messages: list[dict[str, str]]) -> str:
        raise NotImplementedError

    async def test(self) -> str:
        reply = await self.chat([{"role": "user", "content": "ping"}])
        return reply[:200]


class OpenAICompatibleProvider(BaseProvider):
    name = "cloud"

    async def chat(self, messages: list[dict[str, str]]) -> str:
        base = self.config.base_url.rstrip("/")
        if not base:
            raise ProviderError("未配置云端 API 地址")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        body = {"model": self.config.model, "messages": messages, "temperature": 0.2}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(url, headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise ProviderError(f"云端 API 请求失败: {exc}") from exc
        if response.status_code >= 400:
            raise ProviderError(f"云端 API 返回 {response.status_code}: {response.text[:300]}")
        data = response.json()
        try:
            return str(data["choices"][0]["message"]["content"])
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"云端 API 响应格式无法识别: {str(data)[:300]}") from exc


class OllamaProvider(BaseProvider):
    name = "local"

    async def chat(self, messages: list[dict[str, str]]) -> str:
        url = f"{self.config.local_url.rstrip('/')}/api/chat"
        body = {"model": self.config.local_model, "messages": messages, "stream": False}
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(url, json=body)
        except httpx.HTTPError as exc:
            raise ProviderError(f"本地模型请求失败（请确认 Ollama 已启动）: {exc}") from exc
        if response.status_code >= 400:
            raise ProviderError(f"本地模型返回 {response.status_code}: {response.text[:300]}")
        data = response.json()
        message = data.get("message") or {}
        content = message.get("content") or data.get("response")
        if not content:
            raise ProviderError(f"本地模型响应格式无法识别: {str(data)[:300]}")
        return str(content)


def build_provider(settings_map: dict[str, Any], timeout: float = 120.0) -> BaseProvider:
    config = ProviderConfig(
        provider=str(settings_map.get("ai_provider") or "none"),
        base_url=str(settings_map.get("ai_base_url") or ""),
        api_key=str(settings_map.get("ai_api_key") or ""),
        model=str(settings_map.get("ai_model") or ""),
        local_url=str(settings_map.get("ai_local_url") or "http://127.0.0.1:11434"),
        local_model=str(settings_map.get("ai_local_model") or "qwen2.5:7b"),
    )
    if config.provider == "cloud":
        return OpenAICompatibleProvider(config, timeout)
    if config.provider == "local":
        return OllamaProvider(config, timeout)
    raise ProviderError("未启用 AI 模型，请在系统设置中配置云端 API 或本地模型")


DIAGNOSIS_SYSTEM_PROMPT = """你是资深数据库性能诊断专家。请根据给定的实例运行数据，输出 JSON：
{
  "conclusion": "一句话结论",
  "severity": "low|medium|high",
  "evidence": [{"ts": "ISO时间", "type": "wait|blocking|metric|session", "detail": "证据说明", "session_id": "可选"}],
  "suggestions": ["可执行建议1", "建议2"]
}
要求：
1. 只输出 JSON，不要输出其它文字；
2. evidence 中的 ts 必须来自输入数据中的真实时间点，不得编造；
3. 结论必须基于输入数据，数据不足时在结论中说明。"""


LOG_ANALYSIS_SYSTEM_PROMPT = """你是资深数据库运维专家。请根据给定的数据库错误/告警日志，输出 JSON：
{
  "conclusion": "一句话结论（故障或风险点）",
  "severity": "low|medium|high",
  "evidence": [{"line_no": 12, "detail": "该行说明的问题", "log_type": "error|warning|info"}],
  "suggestions": ["可执行建议1", "建议2"]
}
要求：
1. 只输出 JSON，不要输出其它文字；
2. evidence 中的 line_no 必须是输入日志中真实存在的行号，不得编造；
3. 优先分析 ORA-/ERROR/FATAL/deadlock 等关键行，日志信息不足时在结论中说明。"""


def build_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    system_prompt = DIAGNOSIS_SYSTEM_PROMPT
    logs = payload.get("logs")
    if isinstance(logs, dict) and not logs.get("error"):
        # 1.3：日志作为参考证据送入模型（已脱敏抽样、不落库）
        system_prompt += (
            "\n\n补充说明：输入 JSON 中的 logs 字段是本次诊断时间窗内实时拉取并脱敏抽样的"
            "数据库日志（错误优先，最多 500 行），仅作为参考证据；可以引用其中的时间、"
            "级别与错误码，禁止编造未出现的行号或错误信息。"
        )
    return [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": "以下是待诊断数据（JSON）：\n" + json.dumps(payload, ensure_ascii=False, default=str),
        },
    ]


def build_log_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": LOG_ANALYSIS_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "以下是待分析的数据库日志（JSON，content_lines 中 no 为行号）：\n"
            + json.dumps(payload, ensure_ascii=False, default=str),
        },
    ]


def parse_report(content: str) -> dict[str, Any]:
    """解析模型输出；非 JSON 时降级为纯文本结论，保证报告仍可用。"""
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    try:
        data = json.loads(text[text.find("{") : text.rfind("}") + 1])
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, json.JSONDecodeError):
        return {
            "conclusion": content.strip()[:2000] or "模型未返回有效内容",
            "severity": "medium",
            "evidence": [],
            "suggestions": [],
            "raw": content,
        }
    data.setdefault("conclusion", "")
    data.setdefault("evidence", [])
    data.setdefault("suggestions", [])
    data.setdefault("severity", "medium")
    return data
