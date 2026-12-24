from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.config import Settings
from app.stability import guarded

ToolExecutor = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]
_http_statuses: ContextVar[list[int] | None] = ContextVar('llm_http_statuses', default=None)


@contextmanager
def capture_http_statuses():
    """Collect only status codes for the current model operation."""
    statuses: list[int] = []
    token = _http_statuses.set(statuses)
    try:
        yield statuses
    finally:
        _http_statuses.reset(token)


def _record_http_status(status):
    statuses = _http_statuses.get()
    if statuses is not None:
        statuses.append(status)


class LLMResponseError(RuntimeError):
    """The provider returned a response that could not supply a generation."""



@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Dict[str, Any]


@dataclass
class LLMGenerationResult:
    raw_text: str
    provider: str
    model: str
    tool_calls_made: List[Dict[str, Any]]
    uninspected_attachments: List[str]


def normalize_chat_completions_url(base_url: str) -> str:
    """Normalize an OpenAI-compatible base URL into the exact /chat/completions endpoint."""
    cleaned = (base_url or "https://api.deepseek.com").strip().rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    if cleaned.endswith("/v1"):
        return f"{cleaned}/chat/completions"
    return f"{cleaned}/v1/chat/completions"


async def _post_json(url: str, headers: Dict[str, str], payload: Dict[str, Any], timeout: float = 90.0) -> Dict[str, Any]:
    """POST JSON using httpx if available, with stdlib urllib fallback for zero-dependency local testing."""
    try:
        import httpx  # type: ignore

        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            _record_http_status(resp.status_code)
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} from {url}: {resp.text[:500]}")
            return resp.json()
    except ImportError:
        def _sync_urllib() -> Dict[str, Any]:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    _record_http_status(resp.status)
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                _record_http_status(err.code)
                detail = err.read().decode("utf-8", errors="ignore")[:500]
                raise RuntimeError(f"HTTP {err.code} from {url}: {detail}") from err

        return await asyncio.to_thread(_sync_urllib)


class BaseLLMProvider:
    provider_name: str = "base"
    supports_images: bool = False
    supports_videos: bool = False

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def generate_with_tools(
        self,
        system_instruction: str,
        user_prompt: str,
        attachments: List[Dict[str, Any]],
        tools: List[ToolSpec],
        tool_executor: ToolExecutor,
        max_tool_rounds: int = 5,
    ) -> LLMGenerationResult:
        raise NotImplementedError

    async def ping(self) -> str:
        raise NotImplementedError


class OpenAICompatibleProvider(BaseLLMProvider):
    """
    Unified OpenAI-compatible Chat Completions provider.
    Works out-of-the-box with DeepSeek (`deepseek-chat` / `deepseek-reasoner`),
    OpenAI, Qwen/DashScope, SiliconFlow, OpenRouter, etc.
    """

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.provider_name = settings.llm_provider
        self.api_key = settings.llm_api_key
        self.model = settings.llm_model
        self.endpoint_url = normalize_chat_completions_url(settings.llm_base_url)
        self.supports_images = settings.llm_supports_vision
        self.supports_videos = False

    def _headers(self) -> Dict[str, str]:
        if not self.api_key:
            raise RuntimeError(
                f"LLM_API_KEY is not configured for provider '{self.provider_name}'."
            )
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    @staticmethod
    def _to_openai_tools(tools: List[ToolSpec]) -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    def _build_user_message(
        self, user_prompt: str, attachments: List[Dict[str, Any]]
    ) -> Tuple[Dict[str, Any], List[str]]:
        uninspected: List[str] = []
        image_blocks: List[Dict[str, Any]] = []

        for att in attachments:
            fname = att.get("filename") or "attachment"
            mime = (att.get("mime_type") or "application/octet-stream").lower()
            size = int(att.get("size") or len(att.get("bytes") or b""))
            raw_bytes = att.get("bytes")

            if self.supports_images and mime.startswith("image/") and raw_bytes:
                b64 = base64.b64encode(raw_bytes).decode("ascii")
                image_blocks.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    }
                )
            else:
                uninspected.append(f"{fname} ({mime}, {size // 1024}KB)")

        final_prompt = user_prompt
        if uninspected:
            final_prompt += (
                "\n\n[ATTACHMENT NOTICE — TEXT-ONLY MODEL MODE]\n"
                "The customer attached media files that cannot be visually inspected by the current model:\n- "
                + "\n- ".join(uninspected)
                + "\nDo NOT guess what is inside these attachments. Mention them in `internal_summary` for human review."
            )

        if image_blocks:
            return (
                {
                    "role": "user",
                    "content": [{"type": "text", "text": final_prompt}, *image_blocks],
                },
                uninspected,
            )

        return {"role": "user", "content": final_prompt}, uninspected

    @guarded
    async def generate_with_tools(
        self,
        system_instruction: str,
        user_prompt: str,
        attachments: List[Dict[str, Any]],
        tools: List[ToolSpec],
        tool_executor: ToolExecutor,
        max_tool_rounds: int = 5,
    ) -> LLMGenerationResult:
        user_msg, uninspected = self._build_user_message(user_prompt, attachments)
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_instruction},
            user_msg,
        ]
        openai_tools = self._to_openai_tools(tools)
        tool_calls_log: List[Dict[str, Any]] = []
        is_reasoner = "reasoner" in self.model.lower()

        final_text = ""
        for _round in range(max_tool_rounds + 1):
            final_round = _round == max_tool_rounds
            payload: Dict[str, Any] = {
                "model": self.model,
                "messages": messages,
            }
            if openai_tools and not final_round:
                payload["tools"] = openai_tools
                payload["tool_choice"] = "auto"
            if not is_reasoner:
                payload["temperature"] = 0.2

            data = await _post_json(self.endpoint_url, self._headers(), payload)
            choices = data.get("choices") or []
            if not choices:
                raise LLMResponseError(f"Empty choices returned by {self.provider_name}: {data}")

            assistant_msg = choices[0].get("message") or {}
            tcalls = assistant_msg.get("tool_calls") or []

            if final_round and tcalls:
                raise LLMResponseError("Model ignored final answer requirement after tool budget")

            if not tcalls:
                final_text = str(assistant_msg.get("content") or "")
                break

            messages.append(assistant_msg)
            for tc in tcalls:
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    parsed_args = {}

                result = await tool_executor(fn_name, parsed_args)
                tool_calls_log.append({"name": fn_name, "args": parsed_args, "result_status": result.get("status")})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", ""),
                        "name": fn_name,
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        if not final_text.strip():
            raise RuntimeError("Model returned no final answer")
        return LLMGenerationResult(
            raw_text=final_text,
            provider=self.provider_name,
            model=self.model,
            tool_calls_made=tool_calls_log,
            uninspected_attachments=uninspected,
        )

    async def ping(self) -> str:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": "Reply with OK only."}],
            "max_tokens": 16,
        }
        data = await _post_json(self.endpoint_url, self._headers(), payload, timeout=30.0)
        msg = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return str(msg).strip()


class GeminiProvider(BaseLLMProvider):
    """Native Google GenAI SDK provider with full multimodal support (images + video File API)."""

    provider_name = "gemini"
    supports_images = True
    supports_videos = True

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.api_key = settings.llm_api_key
        self.model = settings.llm_model

    def _build_client(self):
        from google import genai  # type: ignore

        if not self.api_key:
            raise RuntimeError("LLM_API_KEY (or GEMINI_API_KEY) is not configured for Gemini provider.")
        return genai.Client(api_key=self.api_key)

    @staticmethod
    def _json_schema_to_genai(schema_dict: Dict[str, Any]):
        from google.genai import types  # type: ignore

        type_map = {
            "object": types.Type.OBJECT,
            "string": types.Type.STRING,
            "integer": types.Type.INTEGER,
            "number": types.Type.NUMBER,
            "boolean": types.Type.BOOLEAN,
            "array": types.Type.ARRAY,
        }
        schema_type = type_map.get((schema_dict.get("type") or "object").lower(), types.Type.OBJECT)
        props = {}
        for k, v in (schema_dict.get("properties") or {}).items():
            props[k] = GeminiProvider._json_schema_to_genai(v)

        kwargs: Dict[str, Any] = {"type": schema_type}
        if schema_dict.get("description"):
            kwargs["description"] = schema_dict["description"]
        if props:
            kwargs["properties"] = props
        if schema_dict.get("required"):
            kwargs["required"] = list(schema_dict["required"])
        return types.Schema(**kwargs)

    @staticmethod
    def _to_gemini_tools(tools: List[ToolSpec]) -> List[Any]:
        from google.genai import types  # type: ignore

        declarations = [
            types.FunctionDeclaration(
                name=t.name,
                description=t.description,
                parameters=GeminiProvider._json_schema_to_genai(t.parameters),
            )
            for t in tools
        ]
        return [types.Tool(function_declarations=declarations)]

    async def _prepare_multimodal_parts(
        self, genai_client: Any, attachments: List[Dict[str, Any]]
    ) -> Tuple[List[Any], List[str], List[str]]:
        from google.genai import types  # type: ignore

        parts: List[Any] = []
        uploaded_names: List[str] = []
        uninspected: List[str] = []

        for att in attachments:
            mime = (att.get("mime_type") or "").lower()
            raw_bytes = att.get("bytes")
            filename = att.get("filename") or "attachment"
            if not raw_bytes:
                uninspected.append(f"{filename} ({mime}, media not downloaded)")
                continue

            if mime.startswith("image/"):
                parts.append(types.Part.from_bytes(data=raw_bytes, mime_type=mime))
            elif mime.startswith("video/"):
                suffix = Path(filename).suffix or ".mp4"
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(raw_bytes)
                    tmp_path = tmp.name
                try:
                    gfile = await asyncio.to_thread(
                        genai_client.files.upload,
                        file=tmp_path,
                        config={"mime_type": mime},
                    )
                    for _ in range(45):
                        state_name = getattr(getattr(gfile, "state", None), "name", "ACTIVE")
                        if state_name != "PROCESSING":
                            break
                        await asyncio.sleep(2)
                        gfile = await asyncio.to_thread(genai_client.files.get, name=gfile.name)

                    if getattr(getattr(gfile, "state", None), "name", "") == "ACTIVE":
                        parts.append(gfile)
                        uploaded_names.append(gfile.name)
                    else:
                        uninspected.append(f"{filename} (video processing incomplete)")
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
            else:
                uninspected.append(f"{filename} ({mime})")

        return parts, uploaded_names, uninspected

    @guarded
    async def generate_with_tools(
        self,
        system_instruction: str,
        user_prompt: str,
        attachments: List[Dict[str, Any]],
        tools: List[ToolSpec],
        tool_executor: ToolExecutor,
        max_tool_rounds: int = 5,
    ) -> LLMGenerationResult:
        from google.genai import types  # type: ignore

        genai_client = self._build_client()
        media_parts, uploaded_file_names, uninspected = await self._prepare_multimodal_parts(
            genai_client, attachments
        )
        contents: List[Any] = [
            types.Content(role="user", parts=[types.Part.from_text(text=user_prompt), *media_parts])
        ]
        gemini_tools = self._to_gemini_tools(tools)
        tool_calls_log: List[Dict[str, Any]] = []

        final_text = ""
        try:
            for _round in range(max_tool_rounds + 1):
                final_round = _round == max_tool_rounds
                response = await asyncio.to_thread(
                    genai_client.models.generate_content,
                    model=self.model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=gemini_tools if not final_round else None,
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                        temperature=0.2,
                    ),
                )
                function_calls = getattr(response, "function_calls", None) or []
                if final_round and function_calls:
                    raise RuntimeError("Model exceeded tool budget")
                if not function_calls:
                    final_text = response.text or ""
                    break

                if response.candidates:
                    contents.append(response.candidates[0].content)

                tool_response_parts = []
                for fc in function_calls:
                    fc_args = dict(fc.args) if fc.args else {}
                    tool_result = await tool_executor(fc.name, fc_args)
                    tool_calls_log.append(
                        {"name": fc.name, "args": fc_args, "result_status": tool_result.get("status")}
                    )
                    tool_response_parts.append(
                        types.Part.from_function_response(
                            name=fc.name,
                            response={"result": tool_result},
                        )
                    )
                contents.append(types.Content(role="user", parts=tool_response_parts))
        finally:
            for fname in uploaded_file_names:
                try:
                    await asyncio.to_thread(genai_client.files.delete, name=fname)
                except Exception:
                    pass

        if not final_text.strip():
            raise RuntimeError("Model returned no final answer")
        return LLMGenerationResult(
            raw_text=final_text,
            provider=self.provider_name,
            model=self.model,
            tool_calls_made=tool_calls_log,
            uninspected_attachments=uninspected,
        )

    async def ping(self) -> str:
        client = self._build_client()
        resp = await asyncio.to_thread(
            client.models.generate_content,
            model=self.model,
            contents="Reply with OK only.",
        )
        return (resp.text or "").strip()


def build_llm_provider(settings: Settings) -> BaseLLMProvider:
    provider = settings.llm_provider.lower()
    if provider == "gemini":
        return GeminiProvider(settings)
    if provider in ("deepseek", "openai", "openai_compatible"):
        return OpenAICompatibleProvider(settings)
    raise ValueError(
        f"Unsupported LLM_PROVIDER '{settings.llm_provider}'. Use 'deepseek', 'gemini', or 'openai_compatible'."
    )
