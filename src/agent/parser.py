"""LLM-backed manager instruction parser with strict Pydantic validation."""

from __future__ import annotations

from typing import Protocol
from pydantic import ValidationError

from src.models import ParsedInstruction


class InstructionLLM(Protocol):
    """Protocol for LLM clients that parse manager instructions."""

    def parse_instruction(self, instruction_text: str) -> ParsedInstruction: ...


def parse_manager_instruction(
    instruction_text: str,
    llm_client: InstructionLLM | None,
) -> tuple[ParsedInstruction, bool]:
    """Parse plain-English manager guidance into ParsedInstruction.

    Returns (parsed_instruction, instruction_applied).
    If instruction_text is empty, returns default ParsedInstruction with applied=True.
    If LLM parsing or validation fails, returns default ParsedInstruction with applied=False.
    """
    cleaned = instruction_text.strip()
    if not cleaned:
        return ParsedInstruction(), True

    if llm_client is None:
        return ParsedInstruction(), False

    try:
        parsed = llm_client.parse_instruction(cleaned)
        validated = ParsedInstruction.model_validate(parsed)
        return validated, True
    except (ValidationError, Exception):
        return ParsedInstruction(), False
