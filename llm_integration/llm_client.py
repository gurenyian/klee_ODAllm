#!/usr/bin/env python3
"""真实 LLM 客户端（OpenAI 兼容）。

目标：把 LLM 调用从 demo/脚本里抽出来，方便在 pipeline 中复用。

约定：
- 走 OpenAI Python SDK（v1+）的 Chat Completions：client.chat.completions.create
- 支持 OpenAI 兼容服务（例如自建网关/Azure OpenAI compatible proxy），通过 base_url 指定。

配置（环境变量）：
- ODA_LLM_API_KEY        必填（也可用 OPENAI_API_KEY 兼容）
- ODA_LLM_MODEL          必填（例如 gpt-5.2 / gpt-4.1 / 或你的私有模型名）
- ODA_LLM_BASE_URL       可选（OpenAI 兼容 endpoint；不填走官方默认）
- ODA_LLM_TEMPERATURE    可选（默认 0.2）
- ODA_LLM_MAX_TOKENS     可选（默认 2000）

说明：
- 不在代码里打印或回显 key。
- 如果未安装 openai 库，会抛出 ImportError；由上层脚本决定如何处理。
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class LLMConfig:
    api_key: str
    model: str
    base_url: str = ""
    temperature: float = 0.2
    max_tokens: int = 2000
    retries: int = 2
    timeout_s: float = 30.0
    proxy_url: str = ""
    chat_token_parameter: str = "max_tokens"

    def __post_init__(self):
        if self.chat_token_parameter not in {"max_tokens", "max_completion_tokens"}:
            raise ValueError("Unsupported chat token parameter")


def _load_local_config() -> dict:
    def parse_from_text(text: str) -> dict:
        def extract(name: str) -> str:
            pattern = rf'^\s*{re.escape(name)}\s*=\s*(["\"])\s*(.*?)\s*\1'
            match = re.search(pattern, text, flags=re.MULTILINE | re.DOTALL)
            if not match:
                return ""
            value = match.group(2).replace("\r", "").replace("\n", "")
            return value.strip()

        return {
            "api_key": extract("ODA_LLM_API_KEY"),
            "model": extract("ODA_LLM_MODEL"),
            "base_url": extract("ODA_LLM_BASE_URL"),
            "proxy_url": extract("ODA_LLM_PROXY"),
            "temperature": extract("ODA_LLM_TEMPERATURE"),
            "max_tokens": extract("ODA_LLM_MAX_TOKENS"),
            "retries": extract("ODA_LLM_RETRIES"),
            "timeout": extract("ODA_LLM_TIMEOUT"),
        }

    try:
        from . import local_llm_config  # type: ignore

        return {
            "api_key": getattr(local_llm_config, "ODA_LLM_API_KEY", ""),
            "model": getattr(local_llm_config, "ODA_LLM_MODEL", ""),
            "base_url": getattr(local_llm_config, "ODA_LLM_BASE_URL", ""),
            "proxy_url": getattr(local_llm_config, "ODA_LLM_PROXY", ""),
            "temperature": getattr(local_llm_config, "ODA_LLM_TEMPERATURE", ""),
            "max_tokens": getattr(local_llm_config, "ODA_LLM_MAX_TOKENS", ""),
            "retries": getattr(local_llm_config, "ODA_LLM_RETRIES", ""),
            "timeout": getattr(local_llm_config, "ODA_LLM_TIMEOUT", ""),
        }
    except Exception:
        local_path = Path(__file__).with_name("local_llm_config.py")
        if not local_path.exists():
            return {}
        return parse_from_text(local_path.read_text(encoding="utf-8", errors="ignore"))


def load_llm_config_from_env() -> LLMConfig:
    def decode_b64_env(name: str) -> str:
        raw = os.environ.get(name)
        if not raw:
            return ""
        try:
            return base64.b64decode(raw).decode("utf-8")
        except Exception:
            return ""

    local_cfg = _load_local_config()

    api_key = os.environ.get("ODA_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        api_key = decode_b64_env("ODA_LLM_API_KEY_B64")
    if not api_key:
        api_key = local_cfg.get("api_key", "")

    model = os.environ.get("ODA_LLM_MODEL")
    if not model:
        model = decode_b64_env("ODA_LLM_MODEL_B64")
    if not model:
        model = local_cfg.get("model", "")

    base_url = os.environ.get("ODA_LLM_BASE_URL", "").strip()
    if not base_url:
        base_url = str(local_cfg.get("base_url", "")).strip()

    proxy_url = os.environ.get("ODA_LLM_PROXY", "").strip()
    if not proxy_url:
        proxy_url = str(local_cfg.get("proxy_url", "")).strip()

    if not api_key:
        raise ValueError("Missing env: ODA_LLM_API_KEY (or OPENAI_API_KEY)")
    if not model:
        raise ValueError("Missing env: ODA_LLM_MODEL")

    temperature_s = os.environ.get("ODA_LLM_TEMPERATURE", "")
    if not temperature_s:
        temperature_s = str(local_cfg.get("temperature", "0.2"))
    max_tokens_s = os.environ.get("ODA_LLM_MAX_TOKENS", "")
    if not max_tokens_s:
        max_tokens_s = str(local_cfg.get("max_tokens", "2000"))

    try:
        temperature = float(temperature_s)
    except Exception as e:
        raise ValueError(f"Invalid ODA_LLM_TEMPERATURE={temperature_s!r}: {e}")

    try:
        max_tokens = int(max_tokens_s)
    except Exception as e:
        raise ValueError(f"Invalid ODA_LLM_MAX_TOKENS={max_tokens_s!r}: {e}")

    retries_s = os.environ.get("ODA_LLM_RETRIES", "")
    if not retries_s:
        retries_s = str(local_cfg.get("retries", "")).strip()
    if not retries_s:
        retries_s = "2"

    timeout_s = os.environ.get("ODA_LLM_TIMEOUT", "")
    if not timeout_s:
        timeout_s = str(local_cfg.get("timeout", "")).strip()
    if not timeout_s:
        timeout_s = "30"
    try:
        retries = max(0, int(retries_s))
    except Exception as e:
        raise ValueError(f"Invalid ODA_LLM_RETRIES={retries_s!r}: {e}")
    try:
        timeout = max(1.0, float(timeout_s))
    except Exception as e:
        raise ValueError(f"Invalid ODA_LLM_TIMEOUT={timeout_s!r}: {e}")

    return LLMConfig(
        api_key=str(api_key),
        model=str(model),
        base_url=base_url,
        proxy_url=proxy_url,
        temperature=temperature,
        max_tokens=max_tokens,
        retries=retries,
        timeout_s=timeout,
        chat_token_parameter=os.environ.get("ODA_LLM_CHAT_TOKEN_PARAMETER", "max_tokens"),
    )


def _classify_exception(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    if "invalid api key" in text or "401" in text or "unauthorized" in text:
        return "auth_failed"
    if "rate limit" in text or "429" in text:
        return "rate_limited"
    if "timeout" in text:
        return "timeout"
    if "response content is empty" in text:
        return "empty_response"
    if "proxy" in text or "tunnel" in text:
        return "proxy_error"
    if "network is unreachable" in text or "connecterror" in text:
        return "network_unreachable"
    if "connection error" in text:
        return "connection_error"
    if "invalid request" in text or "400" in text:
        return "invalid_request"
    return "unknown_error"


def _proxy_snapshot() -> Dict[str, str]:
    # capture both upper/lowercase variants since some shells/tools only set one side
    keys = [
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ]
    return {k: os.environ.get(k, "") for k in keys if os.environ.get(k)}


class OpenAICompatLLM:
    """OpenAI 兼容 LLM client，提供 generate(prompt)->str 接口给 ODAGenerator 用。"""

    def __init__(self, cfg: LLMConfig):
        from openai import OpenAI  # type: ignore

        enable_responses = os.environ.get("ODA_LLM_ENABLE_RESPONSES", "").lower() in {"1", "true", "yes"}
        disable_responses = os.environ.get("ODA_LLM_DISABLE_RESPONSES", "").lower() in {"1", "true", "yes"}
        base_url_lower = (cfg.base_url or "").lower()
        if disable_responses:
            self._enable_responses = False
        elif enable_responses:
            self._enable_responses = True
        else:
            self._enable_responses = "deepseek" not in base_url_lower

        client_kwargs: Dict[str, Any] = {"api_key": cfg.api_key}
        if cfg.base_url:
            client_kwargs["base_url"] = cfg.base_url
        if cfg.proxy_url:
            from openai import DefaultHttpxClient  # type: ignore

            client_kwargs["http_client"] = DefaultHttpxClient(proxy=cfg.proxy_url)
        self._client = OpenAI(**client_kwargs)

        self._cfg = cfg

    def generate(
        self,
        prompt: str,
        *,
        system: Optional[str] = None,
        diag_path: Optional[Path] = None,
        request_tag: str = "generate",
    ) -> str:
        system_msg = system or "你是一个符号执行和程序分析专家。"
        attempts = []
        last_exc: Optional[BaseException] = None
        force_json = os.environ.get("ODA_LLM_JSON", "") in {"1", "true", "True"}

        def _is_empty_response_error(exc: BaseException) -> bool:
            return "response content is empty" in str(exc).lower()

        def _extract_response_details(exc: BaseException) -> Dict[str, Any]:
            details: Dict[str, Any] = {"status_code": None, "response_text": None}
            resp = getattr(exc, "response", None)
            if resp is not None:
                details["status_code"] = getattr(resp, "status_code", None)
                details["response_text"] = getattr(resp, "text", None)
            return details

        for attempt in range(self._cfg.retries + 1):
            started = time.time()
            try:
                content = self._request_chat(prompt, system_msg, force_json)
                attempts.append(
                    {
                        "attempt": attempt + 1,
                        "status": "success",
                        "request_type": "chat",
                        "elapsed_s": round(time.time() - started, 3),
                        "status_code": None,
                        "response_text": None,
                    }
                )
                if diag_path:
                    _write_diag(
                        diag_path,
                        self._build_diag_payload(request_tag, attempts, "success"),
                    )
                return content
            except BaseException as exc:
                last_exc = exc
                category = _classify_exception(exc)
                details = _extract_response_details(exc)
                attempts.append(
                    {
                        "attempt": attempt + 1,
                        "status": "error",
                        "request_type": "chat",
                        "category": category,
                        "message": str(exc),
                        "elapsed_s": round(time.time() - started, 3),
                        "status_code": details["status_code"],
                        "response_text": details["response_text"],
                    }
                )
                if category in {"auth_failed", "invalid_request"}:
                    break
                if category == "timeout" or _is_empty_response_error(exc):
                    if self._enable_responses:
                        response_started = time.time()
                        try:
                            content = self._request_responses(prompt, system_msg, force_json)
                            attempts.append(
                                {
                                    "attempt": attempt + 1,
                                    "status": "success",
                                    "request_type": "responses",
                                    "elapsed_s": round(time.time() - response_started, 3),
                                    "status_code": None,
                                    "response_text": None,
                                }
                            )
                            if diag_path:
                                _write_diag(
                                    diag_path,
                                    self._build_diag_payload(request_tag, attempts, "success"),
                                )
                            return content
                        except BaseException as resp_exc:
                            last_exc = resp_exc
                            resp_category = _classify_exception(resp_exc)
                            resp_details = _extract_response_details(resp_exc)
                            attempts.append(
                                {
                                    "attempt": attempt + 1,
                                    "status": "error",
                                    "request_type": "responses",
                                    "category": resp_category,
                                    "message": str(resp_exc),
                                    "elapsed_s": round(time.time() - response_started, 3),
                                    "status_code": resp_details["status_code"],
                                    "response_text": resp_details["response_text"],
                                }
                            )
                            if resp_category in {"auth_failed", "invalid_request"}:
                                break

                if attempt < self._cfg.retries:
                    time.sleep(min(2 ** attempt, 4))

        if diag_path:
            _write_diag(
                diag_path,
                self._build_diag_payload(request_tag, attempts, "failed"),
            )
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("LLM generation failed without exception details")

    def _build_diag_payload(self, request_tag: str, attempts: list, status: str) -> Dict[str, Any]:
        return {
            "request": request_tag,
            "status": status,
            "model": self._cfg.model,
            "base_url": self._cfg.base_url or "default",
            "temperature": self._cfg.temperature,
            "max_tokens": self._cfg.max_tokens,
            "retries": self._cfg.retries,
            "timeout_s": self._cfg.timeout_s,
            "proxy": _proxy_snapshot(),
            "attempts": attempts,
        }

    def _request_chat(self, prompt: str, system_msg: str, force_json: bool) -> str:
        kwargs = {
            "model": self._cfg.model,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": prompt},
            ],
            "temperature": self._cfg.temperature,
            getattr(self, '_chat_token_parameter', self._cfg.chat_token_parameter): self._cfg.max_tokens,
            "timeout": self._cfg.timeout_s,
        }
        if force_json:
            kwargs["response_format"] = {"type": "json_object"}
        if getattr(self, '_chat_default_temperature', False):
            kwargs.pop('temperature')
        for adaptation in range(3):
            try:
                resp = self._client.chat.completions.create(**kwargs)
                break
            except Exception as exc:
                message = str(exc).lower()
                if getattr(exc, 'status_code', None) != 400 or adaptation==2:
                    raise
                if ('max_tokens' in kwargs and 'unsupported parameter' in message and
                        "'max_tokens'" in message and "'max_completion_tokens'" in message):
                    # Only the server-declared spelling changes; prompt and
                    # numeric budget remain unchanged.
                    self._chat_token_parameter = 'max_completion_tokens'
                    kwargs['max_completion_tokens'] = kwargs.pop('max_tokens')
                elif ('temperature' in kwargs and "'temperature'" in message and
                      'unsupported value' in message and 'only the default (1)' in message):
                    self._chat_default_temperature = True
                    kwargs.pop('temperature')
                else:
                    raise
        self._chat_actual_parameters = dict(
            token_parameter=getattr(self, '_chat_token_parameter', self._cfg.chat_token_parameter),
            token_limit=self._cfg.max_tokens,
            temperature=1 if getattr(self, '_chat_default_temperature', False) else self._cfg.temperature,
            temperature_source='server_required_default' if getattr(self, '_chat_default_temperature', False) else 'configuration')
        content = self._extract_chat_content(resp)
        if not content.strip():
            choices = getattr(resp, 'choices', None) or []
            usage = getattr(resp, 'usage', None)
            token_details = getattr(usage, 'completion_tokens_details', None)
            metadata = dict(
                finish_reason=getattr(choices[0], 'finish_reason', None) if choices else None,
                prompt_tokens=getattr(usage, 'prompt_tokens', None),
                completion_tokens=getattr(usage, 'completion_tokens', None),
                reasoning_tokens=getattr(token_details, 'reasoning_tokens', None))
            raise ValueError("LLM response content is empty; response_metadata=" +
                             json.dumps(metadata, ensure_ascii=True))
        return content

    def _request_responses(self, prompt: str, system_msg: str, force_json: bool) -> str:
        kwargs: Dict[str, Any] = {
            "model": self._cfg.model,
            "input": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": prompt},
            ],
            "temperature": self._cfg.temperature,
            "max_output_tokens": self._cfg.max_tokens,
            "timeout": self._cfg.timeout_s,
        }
        if force_json:
            kwargs["text"] = {"format": {"type": "json_object"}}
        resp = self._client.responses.create(**kwargs)
        content = self._extract_responses_content(resp)
        if not content.strip():
            raise ValueError("LLM response content is empty")
        return content

    def _extract_chat_content(self, resp: Any) -> str:
        if isinstance(resp, str):
            return resp
        choices = getattr(resp, "choices", None)
        if not choices and isinstance(resp, dict):
            choices = resp.get("choices")
        if not choices:
            raise AttributeError("LLM response has no choices")
        message = choices[0].message if hasattr(choices[0], "message") else choices[0].get("message")
        if not message:
            raise AttributeError("LLM response has no message")
        content = message.content if hasattr(message, "content") else message.get("content")
        return content or ""

    def _extract_responses_content(self, resp: Any) -> str:
        if isinstance(resp, str):
            return resp
        output_text = getattr(resp, "output_text", None)
        if output_text:
            return output_text
        output = getattr(resp, "output", None)
        if output is None and isinstance(resp, dict):
            output = resp.get("output")
        if not output:
            raise AttributeError("LLM response has no output")
        for item in output:
            content = getattr(item, "content", None)
            if content is None and isinstance(item, dict):
                content = item.get("content")
            if not content:
                continue
            for part in content:
                text = getattr(part, "text", None)
                if text is None and isinstance(part, dict):
                    text = part.get("text")
                if text:
                    return text
        raise AttributeError("LLM response has no output text")


def _write_diag(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
