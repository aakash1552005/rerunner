"""Unit tests for Rerunner dataset evaluation exporter and `rerunner export-eval` CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typer.testing import CliRunner

from rerunner.cli import app
from rerunner.eval_exporter import (
    export_cassette_to_eval_format,
    export_deepeval,
    export_promptfoo,
)
from rerunner.cassette import Cassette
from rerunner.models import CassetteEntry, RecordedRequest, RecordedResponse

runner = CliRunner()


def _create_dummy_chat_cassette(cassette_path: Path) -> None:
    cassette = Cassette(path=cassette_path)

    req_body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": "You are a helpful assistant."},
                {"role": "user", "content": "Explain deterministic testing in one sentence."},
            ],
        }
    )
    resp_body = json.dumps(
        {
            "id": "chatcmpl-test",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "Deterministic testing guarantees that the exact same inputs yield identical outputs every single time.",
                    }
                }
            ],
        }
    )

    entry = CassetteEntry(
        step=1,
        entry_type="http",
        timestamp=1700000000.0,
        request=RecordedRequest(
            method="POST",
            url="https://api.openai.com/v1/chat/completions",
            headers={"content-type": "application/json"},
            body=req_body,
        ),
        response=RecordedResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=resp_body,
        ),
    )
    cassette.append(entry)
    cassette.save()


def test_export_openai_chat_format(tmp_path):
    cassette_file = tmp_path / "chat_cassette.jsonl"
    _create_dummy_chat_cassette(cassette_file)

    eval_output = tmp_path / "eval_openai.jsonl"
    summary = export_cassette_to_eval_format(cassette_file, eval_output, format_type="openai")

    assert summary["exported_records"] == 1
    assert eval_output.exists()

    lines = [
        json.loads(line) for line in eval_output.read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(lines) == 1
    assert "messages" in lines[0]
    messages = lines[0]["messages"]
    assert len(messages) == 3
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    assert messages[2]["role"] == "assistant"
    assert "Deterministic testing guarantees" in messages[2]["content"]


def test_export_sharegpt_format(tmp_path):
    cassette_file = tmp_path / "chat_cassette.jsonl"
    _create_dummy_chat_cassette(cassette_file)

    eval_output = tmp_path / "eval_sharegpt.jsonl"
    summary = export_cassette_to_eval_format(cassette_file, eval_output, format_type="sharegpt")

    assert summary["exported_records"] == 1
    lines = [
        json.loads(line) for line in eval_output.read_text(encoding="utf-8").splitlines() if line
    ]
    assert "conversations" in lines[0]
    convs = lines[0]["conversations"]
    assert convs[0]["from"] == "system"
    assert convs[1]["from"] == "human"
    assert convs[2]["from"] == "gpt"


def test_export_huggingface_format(tmp_path):
    cassette_file = tmp_path / "chat_cassette.jsonl"
    _create_dummy_chat_cassette(cassette_file)

    eval_output = tmp_path / "eval_hf.jsonl"
    summary = export_cassette_to_eval_format(cassette_file, eval_output, format_type="huggingface")

    assert summary["exported_records"] == 1
    lines = [
        json.loads(line) for line in eval_output.read_text(encoding="utf-8").splitlines() if line
    ]
    assert "instruction" in lines[0]
    assert "input" in lines[0]
    assert "output" in lines[0]
    assert lines[0]["instruction"] == "Explain deterministic testing in one sentence."
    assert "Deterministic testing guarantees" in lines[0]["output"]


def test_cli_export_eval_command(tmp_path):
    cassette_file = tmp_path / "cli_cassette.jsonl"
    _create_dummy_chat_cassette(cassette_file)

    out_file = tmp_path / "out_eval.jsonl"
    res = runner.invoke(
        app, ["export-eval", str(cassette_file), "-o", str(out_file), "--format", "openai"]
    )
    assert res.exit_code == 0
    assert out_file.exists()
    assert "Successfully exported cassette to OPENAI eval format" in res.stdout


def test_export_huggingface_preserves_repeated_user_turns_and_excludes_post_query(tmp_path):
    cassette_file = tmp_path / "multiturn_cassette.jsonl"
    cassette = Cassette(path=cassette_file)

    req_body = json.dumps(
        {
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": "Be concise."},
                {"role": "user", "content": "continue"},
                {"role": "assistant", "content": "Step 1 done."},
                {"role": "user", "content": "continue"},
                {"role": "tool", "content": "post-query tool output"},
            ],
        }
    )
    resp_body = json.dumps(
        {
            "id": "chatcmpl-multiturn",
            "choices": [{"message": {"role": "assistant", "content": "Step 2 done."}}],
        }
    )

    cassette.append(
        CassetteEntry(
            step=1,
            entry_type="http",
            timestamp=1700000001.0,
            request=RecordedRequest(
                method="POST",
                url="https://api.openai.com/v1/chat/completions",
                headers={"content-type": "application/json"},
                body=req_body,
            ),
            response=RecordedResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                body=resp_body,
            ),
        )
    )
    cassette.save()

    eval_output = tmp_path / "eval_hf_multiturn.jsonl"
    summary = export_cassette_to_eval_format(cassette_file, eval_output, format_type="huggingface")

    assert summary["exported_records"] == 1
    rec = json.loads(eval_output.read_text(encoding="utf-8").strip())
    assert rec["instruction"] == "continue"
    assert rec["input"] == "system: Be concise.\nuser: continue\nassistant: Step 1 done."
    assert "post-query tool output" not in rec["input"]
    assert rec["output"] == "Step 2 done."


def _parse_promptfoo_yaml(path: Path) -> list[dict]:
    """Load an exported Promptfoo YAML file via both JSON (YAML 1.2 flow) and PyYAML if installed."""
    text = path.read_text(encoding="utf-8")
    parsed_json = json.loads(text)
    assert isinstance(parsed_json, list)
    try:
        import yaml
    except ImportError:
        return parsed_json
    parsed_yaml = yaml.safe_load(text)
    assert parsed_yaml == parsed_json
    return parsed_yaml


def _http_entry(
    step: int,
    url: str,
    req_body: dict | str,
    resp_body: dict | str,
    *,
    status_code: int = 200,
    req_headers: dict[str, str] | None = None,
    resp_headers: dict[str, str] | None = None,
) -> CassetteEntry:
    return CassetteEntry(
        step=step,
        entry_type="http",
        timestamp=1700000000.0 + step,
        request=RecordedRequest(
            method="POST",
            url=url,
            headers=req_headers or {"content-type": "application/json"},
            body=req_body if isinstance(req_body, str) else json.dumps(req_body),
        ),
        response=RecordedResponse(
            status_code=status_code,
            headers=resp_headers or {"content-type": "application/json"},
            body=resp_body if isinstance(resp_body, str) else json.dumps(resp_body),
        ),
    )


def test_export_promptfoo_openai_chat_and_no_header_leak(tmp_path: Path) -> None:
    cassette_file = tmp_path / "openai_chat.jsonl"
    cassette = Cassette(path=cassette_file)
    cassette.append(
        _http_entry(
            step=1,
            url="https://api.openai.com/v1/chat/completions?api_key=sk-url-secret",
            req_headers={
                "content-type": "application/json",
                "authorization": "Bearer sk-header-secret-999",
                "x-custom-secret": "top-secret-header",
            },
            resp_headers={
                "content-type": "application/json",
                "x-request-id": "req-secret-resp-header",
            },
            req_body={
                "model": "gpt-4o",
                "temperature": 0.2,
                "user": "internal-account-id-77",
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."},
                    {"role": "user", "content": "Explain deterministic testing in one sentence."},
                ],
            },
            resp_body={
                "id": "chatcmpl-test",
                "model": "gpt-4o-2024-08-06",
                "system_fingerprint": "fp_should_not_copy",
                "usage": {"prompt_tokens": 20, "completion_tokens": 15, "total_tokens": 35},
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Deterministic testing guarantees identical outputs for identical inputs.",
                        }
                    }
                ],
            },
        )
    )
    cassette.save()

    out_file = tmp_path / "tests.promptfoo.yaml"
    summary = export_promptfoo(cassette_file, out_file)

    assert summary == {
        "format": "promptfoo",
        "exported_records": 1,
        "source": str(cassette_file),
        "destination": str(out_file),
    }
    raw_text = out_file.read_text(encoding="utf-8")
    for leaked in (
        "sk-header-secret-999",
        "sk-url-secret",
        "top-secret-header",
        "req-secret-resp-header",
        "fp_should_not_copy",
        "internal-account-id-77",
        "api.openai.com",
    ):
        assert leaked not in raw_text

    cases = _parse_promptfoo_yaml(out_file)
    assert len(cases) == 1
    case = cases[0]
    assert case["vars"]["input"] == "Explain deterministic testing in one sentence."
    assert case["vars"]["system"] == "You are a helpful assistant."
    assert case["vars"]["messages"] == [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Explain deterministic testing in one sentence."},
    ]
    assert case["assert"] == [
        {
            "type": "equals",
            "value": "Deterministic testing guarantees identical outputs for identical inputs.",
        }
    ]
    assert case["metadata"]["step"] == 1
    assert case["metadata"]["provider"] == "openai"
    assert case["metadata"]["model"] == "gpt-4o-2024-08-06"
    assert case["metadata"]["system_prompt"] == "You are a helpful assistant."


def test_export_deepeval_openai_chat_and_schema(tmp_path: Path) -> None:
    cassette_file = tmp_path / "openai_chat.jsonl"
    _create_dummy_chat_cassette(cassette_file)

    out_file = tmp_path / "cases.deepeval.json"
    summary = export_deepeval(cassette_file, out_file)

    assert summary == {
        "format": "deepeval",
        "exported_records": 1,
        "source": str(cassette_file),
        "destination": str(out_file),
    }

    cases = json.loads(out_file.read_text(encoding="utf-8"))
    assert isinstance(cases, list)
    assert len(cases) == 1
    case = cases[0]

    # Only valid DeepEval LLMTestCase keyword arguments; never fabricate actual_output.
    assert set(case.keys()) <= {
        "input",
        "expected_output",
        "expected_tools",
        "additional_metadata",
    }
    assert "actual_output" not in case
    assert "tools_called" not in case
    assert "expected_tools" not in case

    assert case["input"] == "Explain deterministic testing in one sentence."
    assert (
        case["expected_output"]
        == "Deterministic testing guarantees that the exact same inputs yield identical outputs every single time."
    )
    meta = case["additional_metadata"]
    assert meta["step"] == 1
    assert meta["provider"] == "openai"
    assert meta["model"] == "gpt-4o"
    assert meta["system_prompt"] == "You are a helpful assistant."
    assert meta["messages"] == [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "Explain deterministic testing in one sentence."},
    ]


def test_export_openai_tool_only_null_content_mixed_and_tool_results(tmp_path: Path) -> None:
    cassette_file = tmp_path / "openai_tools.jsonl"
    cassette = Cassette(path=cassette_file)

    # Step 1: Tool-only OpenAI response with explicit content: null
    cassette.append(
        _http_entry(
            step=1,
            url="https://api.openai.com/v1/chat/completions",
            req_body={
                "model": "gpt-4o",
                "messages": [
                    {"role": "developer", "content": "Always call weather tools before answering."},
                    {"role": "user", "content": "What is the weather in Paris?"},
                ],
            },
            resp_body={
                "model": "gpt-4o",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_city_1",
                                    "type": "function",
                                    "function": {
                                        "name": "get_city",
                                        "arguments": '{"city": "Paris"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
            },
        )
    )
    # Step 2: Non-HTTP side_effect entry must be skipped cleanly
    cassette.append(
        CassetteEntry(
            step=2,
            entry_type="side_effect",
            timestamp=1700000002.0,
            side_effect_name="get_city",
            side_effect_kwargs={"city": "Paris"},
            side_effect_result={"city": "Paris", "temp_c": 22},
        )
    )
    # Step 3: Mixed assistant text + follow-up tool call after prior tool result
    cassette.append(
        _http_entry(
            step=3,
            url="https://api.openai.com/v1/chat/completions",
            req_body={
                "model": "gpt-4o",
                "messages": [
                    {"role": "developer", "content": "Always call weather tools before answering."},
                    {"role": "user", "content": "What is the weather in Paris?"},
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_city_1",
                                "type": "function",
                                "function": {
                                    "name": "get_city",
                                    "arguments": '{"city": "Paris"}',
                                },
                            }
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "call_city_1",
                        "name": "get_city",
                        "content": '{"temp_c": 22, "condition": "sunny"}',
                    },
                ],
            },
            resp_body={
                "model": "gpt-4o",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Let me also check the 3-day forecast.",
                            "tool_calls": [
                                {
                                    "id": "call_fc_2",
                                    "type": "function",
                                    "function": {
                                        "name": "get_forecast",
                                        "arguments": '{"city": "Paris", "days": 3}',
                                    },
                                }
                            ],
                        }
                    }
                ],
            },
        )
    )
    cassette.save()

    pf_out = tmp_path / "tools.promptfoo.yaml"
    de_out = tmp_path / "tools.deepeval.json"
    pf_summary = export_promptfoo(cassette_file, pf_out)
    de_summary = export_deepeval(cassette_file, de_out)

    assert pf_summary["exported_records"] == 2
    assert de_summary["exported_records"] == 2

    # Validate DeepEval output
    de_cases = json.loads(de_out.read_text(encoding="utf-8"))
    turn1, turn2 = de_cases

    assert turn1["input"] == "What is the weather in Paris?"
    assert turn1["expected_output"] is None
    assert "actual_output" not in turn1
    assert turn1["expected_tools"] == [{"name": "get_city", "input_parameters": {"city": "Paris"}}]
    assert (
        turn1["additional_metadata"]["system_prompt"]
        == "Always call weather tools before answering."
    )
    assert turn1["additional_metadata"]["tool_calls"] == [
        {"id": "call_city_1", "name": "get_city", "arguments": {"city": "Paris"}}
    ]

    assert turn2["input"] == "What is the weather in Paris?"
    assert turn2["expected_output"] == "Let me also check the 3-day forecast."
    assert turn2["expected_tools"] == [
        {"name": "get_forecast", "input_parameters": {"city": "Paris", "days": 3}}
    ]
    turn2_msgs = turn2["additional_metadata"]["messages"]
    assert turn2_msgs[2]["role"] == "assistant"
    assert turn2_msgs[2]["content"] is None
    assert turn2_msgs[2]["tool_calls"] == [
        {"id": "call_city_1", "name": "get_city", "arguments": {"city": "Paris"}}
    ]
    assert turn2_msgs[3] == {
        "role": "tool",
        "tool_call_id": "call_city_1",
        "name": "get_city",
        "content": '{"temp_c": 22, "condition": "sunny"}',
    }

    # Validate Promptfoo output
    pf_cases = _parse_promptfoo_yaml(pf_out)
    pf1, pf2 = pf_cases
    assert pf1["vars"]["input"] == "What is the weather in Paris?"
    assert pf1["vars"]["system"] == "Always call weather tools before answering."
    assert pf1["assert"][0]["type"] == "equals"
    assert json.loads(pf1["assert"][0]["value"]) == [
        {"name": "get_city", "arguments": {"city": "Paris"}}
    ]
    assert pf1["metadata"]["expected_output"] is None
    assert pf1["metadata"]["tool_calls"] == [
        {"id": "call_city_1", "name": "get_city", "arguments": {"city": "Paris"}}
    ]

    assert pf2["assert"] == [{"type": "equals", "value": "Let me also check the 3-day forecast."}]
    assert pf2["metadata"]["tool_calls"] == [
        {"id": "call_fc_2", "name": "get_forecast", "arguments": {"city": "Paris", "days": 3}}
    ]
    assert pf2["vars"]["messages"][3]["role"] == "tool"
    assert pf2["vars"]["messages"][3]["content"] == '{"temp_c": 22, "condition": "sunny"}'

    # Legacy OpenAI format must stay untouched (skips content: null step 1, exports step 3).
    legacy_out = tmp_path / "legacy_openai.jsonl"
    legacy_summary = export_cassette_to_eval_format(cassette_file, legacy_out, format_type="openai")
    assert legacy_summary["exported_records"] == 1


def test_export_anthropic_system_tool_use_and_tool_results(tmp_path: Path) -> None:
    cassette_file = tmp_path / "anthropic.jsonl"
    cassette = Cassette(path=cassette_file)

    # Step 1: Anthropic list-block system prompt + tool-only tool_use response
    cassette.append(
        _http_entry(
            step=1,
            url="https://api.anthropic.com/v1/messages",
            req_headers={"x-api-key": "sk-ant-secret-key", "content-type": "application/json"},
            req_body={
                "model": "claude-3-5-sonnet-20241022",
                "system": [
                    {"type": "text", "text": "You are a travel assistant."},
                    {"type": "text", "text": "Use tools for live lookups."},
                ],
                "messages": [{"role": "user", "content": "Find flights to Lyon."}],
            },
            resp_body={
                "id": "msg_1",
                "model": "claude-3-5-sonnet-20241022",
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_01",
                        "name": "search_flights",
                        "input": {"destination": "Lyon"},
                    }
                ],
            },
        )
    )
    # Step 2: Anthropic string system + assistant tool_use & user tool_result in history + mixed answer
    cassette.append(
        _http_entry(
            step=2,
            url="https://api.anthropic.com/v1/messages",
            req_headers={"x-api-key": "sk-ant-secret-key", "content-type": "application/json"},
            req_body={
                "model": "claude-3-5-sonnet-20241022",
                "system": "You are a travel assistant.",
                "messages": [
                    {"role": "user", "content": "Find flights to Lyon."},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "toolu_01",
                                "name": "search_flights",
                                "input": {"destination": "Lyon"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_01",
                                "content": [{"type": "text", "text": "AF101 at 09:00"}],
                            }
                        ],
                    },
                ],
            },
            resp_body={
                "id": "msg_2",
                "model": "claude-3-5-sonnet-20241022",
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Flight AF101 departs at 09:00 to Lyon."},
                    {
                        "type": "tool_use",
                        "id": "toolu_02",
                        "name": "hold_seat",
                        "input": {"flight": "AF101"},
                    },
                ],
            },
        )
    )
    cassette.save()

    pf_out = tmp_path / "anthropic.promptfoo.yaml"
    de_out = tmp_path / "anthropic.deepeval.json"
    export_promptfoo(cassette_file, pf_out)
    export_deepeval(cassette_file, de_out)

    assert "sk-ant-secret-key" not in pf_out.read_text(encoding="utf-8")
    assert "sk-ant-secret-key" not in de_out.read_text(encoding="utf-8")

    de_cases = json.loads(de_out.read_text(encoding="utf-8"))
    assert len(de_cases) == 2

    assert de_cases[0]["input"] == "Find flights to Lyon."
    assert de_cases[0]["expected_output"] is None
    assert de_cases[0]["expected_tools"] == [
        {"name": "search_flights", "input_parameters": {"destination": "Lyon"}}
    ]
    assert (
        de_cases[0]["additional_metadata"]["system_prompt"]
        == "You are a travel assistant.\nUse tools for live lookups."
    )
    assert de_cases[0]["additional_metadata"]["provider"] == "anthropic"

    # tool_result turn must NOT clobber the last actual user input
    assert de_cases[1]["input"] == "Find flights to Lyon."
    assert de_cases[1]["expected_output"] == "Flight AF101 departs at 09:00 to Lyon."
    assert de_cases[1]["expected_tools"] == [
        {"name": "hold_seat", "input_parameters": {"flight": "AF101"}}
    ]
    hist = de_cases[1]["additional_metadata"]["messages"]
    assert hist[0] == {"role": "system", "content": "You are a travel assistant."}
    assert hist[2]["role"] == "assistant"
    assert hist[2]["tool_calls"] == [
        {"id": "toolu_01", "name": "search_flights", "arguments": {"destination": "Lyon"}}
    ]
    assert hist[3] == {
        "role": "tool",
        "tool_call_id": "toolu_01",
        "content": "AF101 at 09:00",
    }

    pf_cases = _parse_promptfoo_yaml(pf_out)
    assert (
        pf_cases[0]["vars"]["system"] == "You are a travel assistant.\nUse tools for live lookups."
    )
    assert pf_cases[1]["assert"] == [
        {"type": "equals", "value": "Flight AF101 departs at 09:00 to Lyon."}
    ]


def test_export_gemini_system_instruction_and_function_calls(tmp_path: Path) -> None:
    cassette_file = tmp_path / "gemini.jsonl"
    cassette = Cassette(path=cassette_file)

    cassette.append(
        _http_entry(
            step=1,
            url="https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=AIzaSecretGeminiKey",
            req_body={
                "systemInstruction": {"parts": [{"text": "Answer using verified city data."}]},
                "contents": [
                    {"role": "user", "parts": [{"text": "Population of Kyoto?"}]},
                ],
            },
            resp_body={
                "modelVersion": "gemini-2.5-flash",
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "get_city",
                                        "args": {"city": "Kyoto"},
                                    }
                                }
                            ],
                        }
                    }
                ],
            },
        )
    )
    cassette.append(
        _http_entry(
            step=2,
            url="https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=AIzaSecretGeminiKey",
            req_body={
                "system_instruction": {"parts": [{"text": "Answer using verified city data."}]},
                "contents": [
                    {"role": "user", "parts": [{"text": "Population of Kyoto?"}]},
                    {
                        "role": "model",
                        "parts": [
                            {
                                "functionCall": {
                                    "id": "kyoto-1",
                                    "name": "get_city",
                                    "args": {"city": "Kyoto"},
                                }
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "id": "kyoto-1",
                                    "name": "get_city",
                                    "response": {"population": 1465000},
                                }
                            }
                        ],
                    },
                ],
            },
            resp_body={
                "modelVersion": "gemini-2.5-flash",
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": "Kyoto has about 1.465 million residents."}],
                        }
                    }
                ],
            },
        )
    )
    cassette.save()

    pf_out = tmp_path / "gemini.promptfoo.yaml"
    de_out = tmp_path / "gemini.deepeval.json"
    export_promptfoo(cassette_file, pf_out)
    export_deepeval(cassette_file, de_out)

    assert "AIzaSecretGeminiKey" not in pf_out.read_text(encoding="utf-8")
    assert "AIzaSecretGeminiKey" not in de_out.read_text(encoding="utf-8")

    de_cases = json.loads(de_out.read_text(encoding="utf-8"))
    assert len(de_cases) == 2

    assert de_cases[0]["input"] == "Population of Kyoto?"
    assert de_cases[0]["expected_output"] is None
    assert de_cases[0]["expected_tools"] == [
        {"name": "get_city", "input_parameters": {"city": "Kyoto"}}
    ]
    assert de_cases[0]["additional_metadata"]["provider"] == "gemini"
    assert de_cases[0]["additional_metadata"]["model"] == "gemini-2.5-flash"
    assert de_cases[0]["additional_metadata"]["system_prompt"] == "Answer using verified city data."

    assert de_cases[1]["input"] == "Population of Kyoto?"
    assert de_cases[1]["expected_output"] == "Kyoto has about 1.465 million residents."
    assert de_cases[1]["additional_metadata"]["messages"][-2]["tool_calls"][0]["id"] == "kyoto-1"
    assert de_cases[1]["additional_metadata"]["messages"][-1] == {
        "tool_call_id": "kyoto-1",
        "role": "tool",
        "name": "get_city",
        "content": '{"population": 1465000}',
    }

    pf_cases = _parse_promptfoo_yaml(pf_out)
    assert pf_cases[0]["vars"]["system"] == "Answer using verified city data."
    assert json.loads(pf_cases[0]["assert"][0]["value"]) == [
        {"name": "get_city", "arguments": {"city": "Kyoto"}}
    ]
    assert pf_cases[1]["assert"] == [
        {"type": "equals", "value": "Kyoto has about 1.465 million residents."}
    ]


def test_export_skips_malformed_non_chat_and_handles_bad_tool_args(tmp_path: Path) -> None:
    cassette_file = tmp_path / "malformed.jsonl"
    cassette = Cassette(path=cassette_file)

    # 1. Non-chat embeddings request
    cassette.append(
        _http_entry(
            step=1,
            url="https://api.openai.com/v1/embeddings",
            req_body={"model": "text-embedding-3-small", "input": "hello"},
            resp_body={"data": [{"embedding": [0.1, 0.2, 0.3]}]},
        )
    )
    # 2. HTTP 500 error response
    cassette.append(
        _http_entry(
            step=2,
            url="https://api.openai.com/v1/chat/completions",
            status_code=500,
            req_body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            resp_body={"error": {"message": "internal error"}},
        )
    )
    # 3. Non-JSON HTML response body
    cassette.append(
        _http_entry(
            step=3,
            url="https://api.openai.com/v1/chat/completions",
            req_body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            resp_body="<html>502 Bad Gateway</html>",
        )
    )
    # 4. Malformed JSON request body
    cassette.append(
        _http_entry(
            step=4,
            url="https://api.openai.com/v1/chat/completions",
            req_body="{not json",
            resp_body={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        )
    )
    # 5. Empty candidates / empty choices / null content without tools
    cassette.append(
        _http_entry(
            step=5,
            url="https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent",
            req_body={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
            resp_body={"candidates": []},
        )
    )
    cassette.append(
        _http_entry(
            step=6,
            url="https://api.openai.com/v1/chat/completions",
            req_body={"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]},
            resp_body={"choices": [{"message": {"role": "assistant", "content": None}}]},
        )
    )
    # 7. Non-HTTP tool entry
    cassette.append(
        CassetteEntry(step=7, entry_type="tool", timestamp=1700000007.0, side_effect_name="db")
    )
    # 8. Valid turn with malformed JSON tool arguments and non-dict message noise
    cassette.append(
        _http_entry(
            step=8,
            url="https://api.openai.com/v1/chat/completions",
            req_body={
                "model": "gpt-4o",
                "messages": ["ignored-non-dict", {"role": "user", "content": "Look up Paris"}],
            },
            resp_body={
                "model": "gpt-4o",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                "ignored-non-dict",
                                {
                                    "id": "call_bad_args",
                                    "type": "function",
                                    "function": {
                                        "name": "get_city",
                                        "arguments": "{city: Paris",
                                    },
                                },
                            ],
                        }
                    }
                ],
            },
        )
    )
    cassette.save()

    pf_out = tmp_path / "malformed.promptfoo.yaml"
    de_out = tmp_path / "malformed.deepeval.json"
    pf_summary = export_promptfoo(cassette_file, pf_out)
    de_summary = export_deepeval(cassette_file, de_out)

    assert pf_summary["exported_records"] == 1
    assert de_summary["exported_records"] == 1

    de_cases = json.loads(de_out.read_text(encoding="utf-8"))
    assert de_cases[0]["input"] == "Look up Paris"
    assert de_cases[0]["expected_output"] is None
    # DeepEval ToolCall.input_parameters must remain dict-or-omitted, never a raw malformed string.
    assert de_cases[0]["expected_tools"] == [{"name": "get_city"}]
    assert de_cases[0]["additional_metadata"]["tool_calls"] == [
        {"id": "call_bad_args", "name": "get_city", "raw_arguments": "{city: Paris"}
    ]

    pf_cases = _parse_promptfoo_yaml(pf_out)
    assert pf_cases[0]["metadata"]["tool_calls"] == [
        {"id": "call_bad_args", "name": "get_city", "raw_arguments": "{city: Paris"}
    ]

    # Empty cassette produces an empty valid YAML / JSON list
    empty_cassette = tmp_path / "empty.jsonl"
    Cassette(path=empty_cassette).save()
    empty_pf = tmp_path / "empty.promptfoo.yaml"
    empty_de = tmp_path / "empty.deepeval.json"
    assert export_promptfoo(empty_cassette, empty_pf)["exported_records"] == 0
    assert export_deepeval(empty_cassette, empty_de)["exported_records"] == 0
    assert _parse_promptfoo_yaml(empty_pf) == []
    assert json.loads(empty_de.read_text(encoding="utf-8")) == []


def test_export_compressed_zst_and_gz_with_non_ascii(tmp_path: Path) -> None:
    unicode_system = "日本語のアシスタント — résumé"
    unicode_user = "東京の天気は? ☕\nLine 2\u2028Line 3\u0085Line 4"
    unicode_reply = "東京は晴れです! ☀️ café naïve"

    for suffix in (".jsonl.zst", ".jsonl.gz"):
        cassette_file = tmp_path / f"unicode{suffix}"
        cassette = Cassette(path=cassette_file)
        cassette.append(
            _http_entry(
                step=1,
                url="https://api.openai.com/v1/chat/completions",
                req_body={
                    "model": "gpt-4o",
                    "messages": [
                        {"role": "system", "content": unicode_system},
                        {"role": "user", "content": unicode_user},
                    ],
                },
                resp_body={
                    "model": "gpt-4o",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": unicode_reply,
                                "tool_calls": [
                                    {
                                        "id": "call_jp",
                                        "type": "function",
                                        "function": {
                                            "name": "get_city",
                                            "arguments": json.dumps(
                                                {"city": "東京", "note": "café ☕"},
                                                ensure_ascii=False,
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                },
            )
        )
        cassette.save()

        pf_out = tmp_path / f"out_{suffix.strip('.')}.promptfoo.yaml"
        de_out = tmp_path / f"out_{suffix.strip('.')}.deepeval.json"
        export_promptfoo(cassette_file, pf_out)
        export_deepeval(cassette_file, de_out)

        pf_cases = _parse_promptfoo_yaml(pf_out)
        de_cases = json.loads(de_out.read_text(encoding="utf-8"))

        assert pf_cases[0]["vars"]["system"] == unicode_system
        assert pf_cases[0]["vars"]["input"] == unicode_user
        assert pf_cases[0]["assert"] == [{"type": "equals", "value": unicode_reply}]
        assert de_cases[0]["input"] == unicode_user
        assert de_cases[0]["expected_output"] == unicode_reply
        assert de_cases[0]["expected_tools"] == [
            {"name": "get_city", "input_parameters": {"city": "東京", "note": "café ☕"}}
        ]


def test_cli_export_eval_promptfoo_deepeval_and_defaults(tmp_path: Path) -> None:
    cassette_file = tmp_path / "cli_eval.jsonl"
    _create_dummy_chat_cassette(cassette_file)

    # Default output paths per format
    res_pf = runner.invoke(app, ["export-eval", str(cassette_file), "--format", "promptfoo"])
    assert res_pf.exit_code == 0, res_pf.output
    default_pf = cassette_file.with_suffix(".promptfoo.yaml")
    assert default_pf.exists()
    assert "Successfully exported cassette to PROMPTFOO eval format" in res_pf.stdout
    assert len(_parse_promptfoo_yaml(default_pf)) == 1

    res_de = runner.invoke(app, ["export-eval", str(cassette_file), "--format", "deepeval"])
    assert res_de.exit_code == 0, res_de.output
    default_de = cassette_file.with_suffix(".deepeval.json")
    assert default_de.exists()
    assert "Successfully exported cassette to DEEPEVAL eval format" in res_de.stdout
    assert len(json.loads(default_de.read_text(encoding="utf-8"))) == 1

    # Explicit -o paths
    custom_pf = tmp_path / "nested" / "suite.yaml"
    res_pf_custom = runner.invoke(
        app,
        ["export-eval", str(cassette_file), "-o", str(custom_pf), "--format", "promptfoo"],
    )
    assert res_pf_custom.exit_code == 0, res_pf_custom.output
    assert custom_pf.exists()

    custom_de = tmp_path / "nested" / "cases.json"
    res_de_custom = runner.invoke(
        app,
        ["export-eval", str(cassette_file), "-o", str(custom_de), "--format", "deepeval"],
    )
    assert res_de_custom.exit_code == 0, res_de_custom.output
    assert custom_de.exists()

    # Legacy default path unchanged for openai
    res_default = runner.invoke(app, ["export-eval", str(cassette_file)])
    assert res_default.exit_code == 0, res_default.output
    assert cassette_file.with_suffix(".eval.jsonl").exists()

    # Unsupported format exits non-zero
    res_bad = runner.invoke(app, ["export-eval", str(cassette_file), "--format", "unknown"])
    assert res_bad.exit_code == 1
    assert "promptfoo" in res_bad.output
    assert "deepeval" in res_bad.output

    # Direct dispatch via export_cassette_to_eval_format
    via_pf = tmp_path / "via_pf.yaml"
    via_de = tmp_path / "via_de.json"
    assert (
        export_cassette_to_eval_format(cassette_file, via_pf, format_type="promptfoo")[
            "exported_records"
        ]
        == 1
    )
    assert (
        export_cassette_to_eval_format(cassette_file, via_de, format_type="deepeval")[
            "exported_records"
        ]
        == 1
    )
    assert _parse_promptfoo_yaml(via_pf) == _parse_promptfoo_yaml(default_pf)
    assert json.loads(via_de.read_text(encoding="utf-8")) == json.loads(
        default_de.read_text(encoding="utf-8")
    )


def test_export_legacy_function_call_loaded_cassette_and_invalid_format(tmp_path: Path) -> None:
    import pytest

    cassette_file = tmp_path / "legacy_fn.jsonl"
    cassette = Cassette(path=cassette_file)
    cassette.append(
        _http_entry(
            step=1,
            url="https://api.openai.com/v1/chat/completions",
            req_body={
                "model": "gpt-4o",
                "messages": [
                    {"role": "user", "content": "Run diagnostics"},
                    {
                        "role": "assistant",
                        "content": None,
                        "function_call": {"name": "ping", "arguments": ""},
                    },
                    {"role": "function", "name": "ping", "content": "pong"},
                ],
            },
            resp_body={
                "model": "gpt-4o",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "function_call": {"name": "check_items", "arguments": "[1, 2]"},
                        }
                    }
                ],
            },
        )
    )
    cassette.save()

    loaded = Cassette.load(cassette_file, verify_integrity=False)
    pf_out = tmp_path / "loaded.promptfoo.yaml"
    de_out = tmp_path / "loaded.deepeval.json"
    pf_summary = export_promptfoo(loaded, pf_out)
    de_summary = export_deepeval(loaded, de_out)

    assert pf_summary["exported_records"] == 1
    assert de_summary["exported_records"] == 1

    de_cases = json.loads(de_out.read_text(encoding="utf-8"))
    # Non-dict JSON arguments ("[1, 2]") are omitted from ToolCall.input_parameters and kept raw in metadata
    assert de_cases[0]["expected_tools"] == [{"name": "check_items"}]
    assert de_cases[0]["additional_metadata"]["tool_calls"] == [
        {"name": "check_items", "raw_arguments": "[1, 2]"}
    ]
    hist = de_cases[0]["additional_metadata"]["messages"]
    assert hist[1]["tool_calls"] == [{"name": "ping", "arguments": {}}]
    assert hist[2] == {"role": "tool", "name": "ping", "content": "pong"}

    pf_cases = _parse_promptfoo_yaml(pf_out)
    assert json.loads(pf_cases[0]["assert"][0]["value"]) == [
        {"name": "check_items", "arguments": "[1, 2]"}
    ]

    with pytest.raises(ValueError, match="Unsupported eval export format"):
        export_cassette_to_eval_format(
            cassette_file,
            tmp_path / "bad.out",
            format_type="not-a-format",  # type: ignore[arg-type]
        )


def test_openai_block_content_keeps_call_and_result_ids(tmp_path: Path) -> None:
    cassette = Cassette(path=tmp_path / "parts.jsonl")
    messages = [
        {"role": "user", "content": "Check the train"},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Checking."}],
            "tool_calls": [{"id": "rail-1", "function": {"name": "train", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "tool_call_id": "rail-1",
            "content": [{"type": "text", "text": "On time"}],
        },
    ]
    cassette.append(
        _http_entry(
            1,
            "https://example.test/chat/completions",
            {"messages": messages},
            {"choices": [{"message": {"role": "assistant", "content": "On time."}}]},
        )
    )
    pf = tmp_path / "parts.promptfoo.yaml"
    de = tmp_path / "parts.deepeval.json"
    export_promptfoo(cassette, pf)
    export_deepeval(cassette, de)
    history = _parse_promptfoo_yaml(pf)[0]["vars"]["messages"]
    assert (
        history == json.loads(de.read_text(encoding="utf-8"))[0]["additional_metadata"]["messages"]
    )
    assert history[1]["content"] == "Checking."
    assert history[1]["tool_calls"] == [{"id": "rail-1", "name": "train", "arguments": {}}]
    assert history[2] == {"role": "tool", "content": "On time", "tool_call_id": "rail-1"}


def test_hf_dataset_missing_dependency(monkeypatch) -> None:
    import sys

    import pytest

    from rerunner.eval_exporter import export_to_hf_dataset

    monkeypatch.setitem(sys.modules, "datasets", None)
    with pytest.raises(ImportError, match="pip install datasets"):
        export_to_hf_dataset([])


def test_hf_dataset_round_trip(tmp_path: Path) -> None:
    import pytest

    from rerunner.eval_exporter import export_to_hf_dataset

    datasets = pytest.importorskip("datasets")
    chat = tmp_path / "chat.jsonl"
    _create_dummy_chat_cassette(chat)
    cassette = Cassette(tmp_path / "calls.jsonl")
    url = "https://example.com/messages"
    request = {"system": "Plan", "messages": [{"role": "user", "content": "Find cafés"}]}
    reply = {
        "content": [{"type": "tool_use", "name": "find", "id": "t1", "input": {"q": "café"}}],
        "usage": {"input_tokens": 8, "output_tokens": 4},
    }
    cassette.append(_http_entry(1, url, request, reply, status_code=400))
    cassette.append(_http_entry(2, url, request, reply))

    output = tmp_path / "dataset"
    ds = export_to_hf_dataset([chat, cassette], output_path=output)
    assert isinstance(ds, datasets.Dataset)
    assert len(ds) == 2
    assert ds[0]["final_output"].startswith("Deterministic testing")
    assert ds[0]["tools_called"] == []
    assert ds[0]["tokens_used"] == 0
    assert ds[1]["system_prompt"] == "Plan"
    assert ds[1]["messages"][-1]["content"] == "Find cafés"
    assert ds[1]["final_output"] is None
    assert ds[1]["tokens_used"] == 12
    (call,) = ds[1]["tools_called"]
    assert call["name"] == "find" and call["id"] == "t1"
    assert json.loads(call["arguments"]) == {"q": "café"}
    assert datasets.load_from_disk(str(output)).to_dict() == ds.to_dict()
    empty = export_to_hf_dataset([])
    assert not len(empty)
    assert empty.features == ds.features
