"""Reading a call's outcome from its transcript, against the agent's `post_call.extract` (#23).

The agent's own LLM is asked for JSON that matches a schema built from the spec's fields. The
answer is validated here, not trusted: an enum outside its values, a summary over `max_words`,
a wrong type or a missing field is a problem. One repair attempt follows, with the problems
listed; if the answer is still wrong, extraction fails and says why. Nothing is guessed: a
field the transcript doesn't settle is `null`, and the prompt asks for exactly that.

The answer starts with `_reasoning`: the facts that decide each field, written before the
fields themselves. Small local models get much better at following a field's definition when
they write those facts down first. It is checked for and then dropped, never stored. Spec field
names can't start with `_`, so it can't clash with one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from ringbridge_core.spec import AgentSpec
from ringbridge_core.spec.models import OutcomeField

SYSTEM = """You read the transcript of a phone call handled by an AI assistant and fill in facts \
about the call as JSON.

Rules:
- A field's description defines its values. Follow it exactly.
- Use only what the transcript shows. Never guess.
- Something the agent did (a booking, a change) only happened if an [action: ...] line shows \
it succeeded. Saying it doesn't make it so.
- A yes/no field about whether something happened or was said is false when it didn't.
- Use null only when the transcript gives no basis for a value.
- Reply with the JSON object only."""

REPAIR = """That answer has problems:
{problems}

Reply with the corrected JSON object only."""


class ExtractionError(Exception):
    """The LLM couldn't be asked. `retry`: whether trying later may work."""

    def __init__(self, message: str, *, retry: bool) -> None:
        super().__init__(message)
        self.retry = retry


REASONING = "_reasoning"


class ChatLLM(Protocol):
    model: str

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str: ...


@dataclass
class Extraction:
    """`outcome` is set when the answer passed validation, else `problems` say why not."""

    outcome: dict[str, Any] | None
    problems: list[str] = field(default_factory=list)
    attempts: int = 1  # 2 when a repair was needed
    model: str = ""


# ------------------------------------------------------------------ schema and validation


def schema_for(fields: Mapping[str, OutcomeField]) -> dict[str, Any]:
    """JSON Schema for the answer: the reasoning first, then every field, each may be null."""
    props: dict[str, Any] = {
        REASONING: {
            "type": "string",
            "description": "First: for each field, the facts from the call that decide it.",
        }
    }
    for name, f in fields.items():
        if f.type == "enum":
            prop: dict[str, Any] = {"enum": [*(f.values or []), None]}
        else:
            prop = {"type": [f.type, "null"]}
        if f.description:
            prop["description"] = f.description
        props[name] = prop
    return {
        "type": "object",
        "properties": props,
        "required": [REASONING, *fields],
        "additionalProperties": False,
    }


def validate(fields: Mapping[str, OutcomeField], data: Any) -> list[str]:
    """Everything wrong with an answer, as readable problems; [] when it's right."""
    if not isinstance(data, dict):
        return ["the answer must be a JSON object"]
    problems = [f"{k}: not a field (fields: {', '.join(fields)})" for k in data if k not in fields]
    for name, f in fields.items():
        if name not in data:
            problems.append(f"{name}: missing (use null if the call doesn't say)")
            continue
        value = data[name]
        if value is None:
            continue
        if f.type == "enum" and value not in (f.values or []):
            problems.append(f"{name}: {value!r} is not one of {', '.join(f.values or [])}")
        elif f.type == "string":
            if not isinstance(value, str):
                problems.append(f"{name}: must be text")
            elif f.max_words is not None and len(value.split()) > f.max_words:
                problems.append(
                    f"{name}: {len(value.split())} words, at most {f.max_words} allowed"
                )
        elif f.type == "number" and (isinstance(value, bool) or not isinstance(value, int | float)):
            problems.append(f"{name}: must be a number")
        elif f.type == "boolean" and not isinstance(value, bool):
            problems.append(f"{name}: must be true or false")
    return problems


def describe(fields: Mapping[str, OutcomeField]) -> str:
    lines = []
    for name, f in fields.items():
        kind = f"one of: {', '.join(f.values or [])}" if f.type == "enum" else f.type
        if f.max_words:
            kind += f", at most {f.max_words} words"
        about = f" ({f.description})" if f.description else ""
        lines.append(f"- {name}: {kind}{about}")
    return "\n".join(lines)


def _parse(raw: str) -> Any:
    text = raw.strip()
    if fence := re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL):
        text = fence.group(1)
    return json.loads(text)


# ------------------------------------------------------------------ extraction


async def extract(
    llm: ChatLLM,
    fields: Mapping[str, OutcomeField],
    transcript: str,
    *,
    context: str = "",
) -> Extraction:
    """Ask once; if the answer is wrong, ask once more with the problems. Raises
    ExtractionError only when the LLM can't be reached or refuses the request."""
    schema = schema_for(fields)
    messages = [
        {"role": "system", "content": SYSTEM},
        {
            "role": "user",
            "content": (
                f"Fields:\n{describe(fields)}\n\n{context}Transcript:\n{transcript}\n\n"
                f"Start the JSON with {REASONING}: for each field, the facts from the call that "
                "decide it, following its description. Then the fields."
            ),
        },
    ]
    problems: list[str] = []
    for attempt in (1, 2):
        raw = await llm.complete(messages, schema)
        try:
            data = _parse(raw)
        except json.JSONDecodeError:
            problems = ["the answer is not valid JSON"]
        else:
            if isinstance(data, dict):
                data.pop(REASONING, None)
            problems = validate(fields, data)
            if not problems:
                return Extraction(dict(data), [], attempt, llm.model)
        if attempt == 1:
            messages += [
                {"role": "assistant", "content": raw},
                {"role": "user", "content": REPAIR.format(problems="\n".join(problems))},
            ]
    return Extraction(None, problems, 2, llm.model)


# ------------------------------------------------------------------ the agent's LLM


@dataclass
class OpenAICompatibleLLM:
    """Chat completions with a JSON schema response format: Ollama, OpenAI, Groq and others."""

    base_url: str
    model: str
    api_key: str | None = None
    timeout_s: float = 120.0
    transport: httpx.AsyncBaseTransport | None = None

    async def complete(self, messages: list[dict[str, str]], schema: dict[str, Any]) -> str:
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "call_outcome", "schema": schema},
            },
        }
        headers = {"authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as h:
                r = await h.post(f"{self.base_url}/chat/completions", json=body, headers=headers)
        except httpx.HTTPError as e:
            raise ExtractionError(f"{type(e).__name__}: {e}", retry=True) from e
        if r.status_code >= 500 or r.status_code == 429:
            raise ExtractionError(f"LLM answered HTTP {r.status_code}", retry=True)
        if r.status_code >= 400:
            raise ExtractionError(f"LLM refused: HTTP {r.status_code} {r.text[:300]}", retry=False)
        try:
            return str(r.json()["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise ExtractionError(f"unexpected LLM response: {r.text[:300]}", retry=False) from e


def llm_for(spec: AgentSpec, env: Mapping[str, str]) -> OpenAICompatibleLLM:
    """The agent's own LLM (`voice.llm`), if it speaks the OpenAI API: `ollama` or
    `openai-compatible`. `RINGBRIDGE_POSTCALL_LLM_URL` and `_MODEL` use another one for every
    agent instead."""
    if url := env.get("RINGBRIDGE_POSTCALL_LLM_URL"):
        model = env.get("RINGBRIDGE_POSTCALL_LLM_MODEL") or spec.spec.voice.llm.model or ""
        return OpenAICompatibleLLM(
            url.rstrip("/"), model, env.get("RINGBRIDGE_POSTCALL_LLM_API_KEY") or None
        )
    ref = spec.spec.voice.llm
    timeout = float(ref.options.get("timeout_s", 120))
    if ref.provider == "ollama":
        root = str(
            ref.options.get("base_url")
            or env.get("RINGBRIDGE_OLLAMA_URL")
            or "http://localhost:11436"
        ).rstrip("/")
        base = root if root.endswith("/v1") else root + "/v1"
        return OpenAICompatibleLLM(base, ref.model or "qwen3:4b-instruct", None, timeout)
    if ref.provider == "openai-compatible":
        base = str(ref.options.get("base_url") or "https://api.openai.com/v1").rstrip("/")
        key_env = str(ref.options.get("api_key_env") or "")
        key = env.get(key_env) if key_env else None
        if key_env and not key:
            raise ExtractionError(f"environment variable {key_env} is not set", retry=False)
        return OpenAICompatibleLLM(base, ref.model or "", key, timeout)
    raise ExtractionError(
        f"post-call extraction needs an OpenAI-compatible LLM; this agent uses "
        f"'{ref.provider}' (set RINGBRIDGE_POSTCALL_LLM_URL to use another)",
        retry=False,
    )
