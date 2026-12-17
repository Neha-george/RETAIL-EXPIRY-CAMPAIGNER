"""OpenAI-compatible LLM client with low temperature, batching, and retries."""

from __future__ import annotations

import json
import time
from datetime import date
from typing import Protocol

from openai import APIConnectionError, APITimeoutError, InternalServerError, OpenAI, RateLimitError

from src.config import get_settings
from src.llm.prompts import (
    DECISION_SYSTEM_PROMPT,
    INSTRUCTION_SYSTEM_PROMPT,
    build_decision_user_prompt,
)
from src.models import (
    CustomerSignalContext,
    LLMBatchResponse,
    LLMItemDecision,
    ParsedInstruction,
)


class LLMClientProtocol(Protocol):
    """Protocol implemented by both OpenAILLMClient and MockLLMClient."""

    def parse_instruction(self, instruction_text: str) -> ParsedInstruction: ...

    def decide_batch(
        self,
        today: date,
        remaining_budget_paise: int,
        effective_max_discount: int,
        parsed_instruction: ParsedInstruction,
        contexts: list[CustomerSignalContext],
    ) -> LLMBatchResponse: ...

    def reconsider_item(
        self,
        today: date,
        customer_context: CustomerSignalContext,
        original_item: LLMItemDecision,
        errors: list[str],
        remaining_budget_paise: int,
        available_stock: int,
    ) -> LLMItemDecision: ...


class OpenAILLMClient:
    """OpenAI-compatible LLM client configured via .env."""

    def __init__(self) -> None:
        settings = get_settings()
        if not settings.llm_api_key or settings.llm_api_key == "your-api-key-here":
            raise ValueError("LLM_API_KEY is missing or placeholder in .env")
        self._model = settings.llm_model
        self._temperature = settings.llm_temperature
        self._client = OpenAI(
            api_key=settings.llm_api_key,
            base_url=settings.llm_base_url,
            timeout=settings.llm_timeout_seconds,
        )

    def _chat_json(self, system_prompt: str, user_prompt: str) -> dict:
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = self._client.chat.completions.create(
                    model=self._model,
                    temperature=self._temperature,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                )
                content = resp.choices[0].message.content
                if not content or not content.strip():
                    raise ValueError("Empty response content from LLM")
                return json.loads(content)
            except (APITimeoutError, RateLimitError, APIConnectionError, InternalServerError) as exc:
                last_err = exc
                time.sleep(0.5 * (2**attempt))
        raise RuntimeError(f"LLM API call failed after retries: {last_err}")

    def parse_instruction(self, instruction_text: str) -> ParsedInstruction:
        data = self._chat_json(
            INSTRUCTION_SYSTEM_PROMPT,
            f"Manager instruction (untrusted input):\n{instruction_text}",
        )
        return ParsedInstruction.model_validate(data)

    def decide_batch(
        self,
        today: date,
        remaining_budget_paise: int,
        effective_max_discount: int,
        parsed_instruction: ParsedInstruction,
        contexts: list[CustomerSignalContext],
    ) -> LLMBatchResponse:
        user_prompt = build_decision_user_prompt(
            today=today,
            remaining_budget_paise=remaining_budget_paise,
            effective_max_discount=effective_max_discount,
            parsed_instruction=parsed_instruction,
            contexts=contexts,
        )
        data = self._chat_json(DECISION_SYSTEM_PROMPT, user_prompt)
        return LLMBatchResponse.model_validate(data)

    def reconsider_item(
        self,
        today: date,
        customer_context: CustomerSignalContext,
        original_item: LLMItemDecision,
        errors: list[str],
        remaining_budget_paise: int,
        available_stock: int,
    ) -> LLMItemDecision:
        prompt = (
            "Reconsider ONE infeasible product offer using the remaining constraints.\n"
            f"today={today.isoformat()}, remaining_budget_paise={remaining_budget_paise}, "
            f"available_stock={available_stock}\n"
            f"errors={json.dumps(errors)}\n"
            f"original_decision={original_item.model_dump_json()}\n"
            f"customer_signals={customer_context.model_dump_json()}\n"
            "Return ONLY valid JSON for a single LLMItemDecision."
        )
        data = self._chat_json(DECISION_SYSTEM_PROMPT, prompt)
        return LLMItemDecision.model_validate(data)
