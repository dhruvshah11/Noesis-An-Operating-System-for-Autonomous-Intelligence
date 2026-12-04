"""Regression tests for runtime bugs surfaced by the strict mypy pass.

* ``validate_structured`` on empty LLM output raised ``KeyError`` (invalid
  pydantic-core error type) instead of ``ValidationError``, so the 3-layer
  parse pipeline never reached its LLM-repair layer.
* ``noesis run`` (full pipeline) crashed with ``AttributeError`` because it
  read ``PlannerReport.summary`` / ``.steps`` / ``PlanStep.agent_type``.
* ``noesis doctor`` flagged the default ``APP_ENV=development`` as invalid and
  ``DEBUG`` in development as a policy violation ("local"/"test" are not
  valid APP_ENV values).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic import BaseModel, ValidationError
from typer.testing import CliRunner

from noesis.benchmarks.stats import process_all_to_json
from noesis.cli import _config_policy_checks, app
from noesis.config import Settings
from noesis.llm.ollama_provider import _messages_to_ollama
from noesis.llm.parse import parse_structured_output, validate_structured
from noesis.types import ChatMessage, MessageRole

if TYPE_CHECKING:
    from pathlib import Path


class _Answer(BaseModel):
    value: int


def test_validate_structured_empty_raises_validation_error() -> None:
    with pytest.raises(ValidationError) as excinfo:
        validate_structured(_Answer, "")
    err = excinfo.value.errors()[0]
    assert err["type"] == "empty_output"
    assert err["loc"] == ("__root__",)


async def test_parse_structured_output_empty_without_repair_raises_validation_error() -> None:
    with pytest.raises(ValidationError):
        await parse_structured_output(_Answer, "", chat_for_repair=None)


def test_cli_run_full_pipeline_json() -> None:
    result = CliRunner().invoke(app, ["run", "-g", "Produce a Rust CLI todo list", "-s", "42", "-f", "json"])
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert "AttributeError" not in result.output
    payload = json.loads(result.output[result.output.index("{") :])
    planner_step = payload["steps"][0]
    assert planner_step["agent"] == "planner"
    assert planner_step["status"] == "SUCCESS"
    assert planner_step["summary"]
    assert payload["steps"][1]["agent"] == "orchestrator"


def _settings(**overrides: object) -> Settings:
    return Settings.model_validate({"database_url": "sqlite+aiosqlite:///:memory:", **overrides})


def test_doctor_config_checks_accept_development_defaults() -> None:
    rows = _config_policy_checks(_settings(app_env="development", debug=True))
    assert all("✓" in status for status, _name, _detail in rows), rows


def test_doctor_config_checks_flag_empty_cors() -> None:
    rows = {name: status for status, name, _detail in _config_policy_checks(_settings(cors_origins=[]))}
    assert "✗" in rows["CORS origins count"]


def test_ollama_role_mapping() -> None:
    msgs = [
        ChatMessage(role=MessageRole.SYSTEM, content="s"),
        ChatMessage(role=MessageRole.USER, content="u"),
        ChatMessage(role=MessageRole.ASSISTANT, content="a"),
        ChatMessage(role=MessageRole.OBSERVATION, content="o"),
    ]
    assert [m["role"] for m in _messages_to_ollama(msgs)] == ["system", "user", "assistant", "user"]


def test_process_all_to_json_mbpp_only(tmp_path: Path) -> None:
    mbpp_dir = tmp_path / "mbpp"
    mbpp_dir.mkdir()
    (mbpp_dir / "mbpp_results.csv").write_text("task_id,compile_pass\nMbpp/1,1\nMbpp/2,0\n", encoding="utf-8")
    payload = process_all_to_json(tmp_path / "out", [tmp_path / "se50", tmp_path / "he", mbpp_dir])
    assert payload["mbpp_pass_at_1"] == pytest.approx(0.5)
    assert payload["humaneval_pass_at_1"] == 0.0
