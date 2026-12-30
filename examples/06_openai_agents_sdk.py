"""Record an agent handoff and a function tool, then replay both for free.

First install: pip install rerunner 'openai-agents>=0.30,<0.31'
Record intentionally (uses OpenAI API, which may incur charges):
    OPENAI_API_KEY=... python examples/06_openai_agents_sdk.py --record
Replay with no API key:
    python examples/06_openai_agents_sdk.py
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from agents import Agent, Runner, function_tool

from rerunner.integrations import openai_agents_session
from rerunner.side_effects import record_tool


@function_tool(failure_error_function=None)
@record_tool
async def check_booking(reference: str) -> str:
    """Return the status of a synthetic demo booking."""
    # Substitute your real application API or database lookup here.
    return "confirmed" if reference == "DEMO-123" else "not found"


async def main(path: Path, *, record: bool, model: str) -> None:
    specialist = Agent(
        name="Booking specialist",
        model=model,
        instructions="Use check_booking to verify the booking before answering.",
        tools=[check_booking],
    )
    triage = Agent(
        name="Triage",
        model=model,
        instructions="Hand off all booking questions to the booking specialist.",
        handoffs=[specialist],
    )
    async with openai_agents_session(path, mode="record" if record else "replay") as config:
        result = await Runner.run(
            triage, "Please check whether my booking DEMO-123 is confirmed.", run_config=config
        )
        print(f"{result.last_agent.name}: {result.final_output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", action="store_true", help="Record live OpenAI model calls")
    parser.add_argument("--cassette", type=Path, default=Path("openai_agents.cassette.local.jsonl"))
    parser.add_argument("--model", default="gpt-4.1-mini")
    args = parser.parse_args()
    asyncio.run(main(args.cassette, record=args.record, model=args.model))
