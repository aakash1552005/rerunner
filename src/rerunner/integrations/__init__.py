"""Official framework integrations and zero-friction client adapters."""

from __future__ import annotations

from rerunner.integrations.anthropic import mock_anthropic_batch_response, wrap_anthropic
from rerunner.integrations.autogen import wrap_autogen_agent, wrap_autogen_client
from rerunner.integrations.base import (
    BaseProviderAdapter,
    get_registered_adapters,
    register_adapter,
    wrap,
)
from rerunner.integrations.bedrock import mock_bedrock_converse_response, wrap_bedrock_client
from rerunner.integrations.cohere import wrap_cohere, wrap_cohere_client
from rerunner.integrations.crewai import crewai_trace
from rerunner.integrations.deepseek import wrap_deepseek_client
from rerunner.integrations.google import (
    wrap_gemini,
    wrap_gemini_client,
    wrap_google_genai,
    wrap_vertexai,
)
from rerunner.integrations.groq import wrap_groq_client
from rerunner.integrations.langchain import RerunnerCallbackHandler, wrap_langchain_model
from rerunner.integrations.langgraph import RerunnerCheckpointer, wrap_langgraph_graph
from rerunner.integrations.llamaindex import (
    LlamaIndexClients,
    LlamaIndexReplayError,
    LlamaIndexRerunnerHandler,
    wrap_llamaindex_agent,
    wrap_llamaindex_query_engine,
    wrap_llamaindex_retriever,
)
from rerunner.integrations.mcp import RerunnerMCPClient, record_mcp_tool
from rerunner.integrations.mistral import wrap_mistral_client
from rerunner.integrations.ollama import wrap_ollama
from rerunner.integrations.openai import wrap_openai
from rerunner.integrations.openai_agents import openai_agents_session
from rerunner.integrations.pydantic_ai import pydantic_ai_session
from rerunner.integrations.semantic_kernel import wrap_semantic_kernel
from rerunner.integrations.together import wrap_together_client

__all__ = [
    "BaseProviderAdapter",
    "LlamaIndexClients",
    "LlamaIndexReplayError",
    "LlamaIndexRerunnerHandler",
    "RerunnerCallbackHandler",
    "RerunnerCheckpointer",
    "RerunnerMCPClient",
    "crewai_trace",
    "get_registered_adapters",
    "mock_anthropic_batch_response",
    "mock_bedrock_converse_response",
    "openai_agents_session",
    "pydantic_ai_session",
    "record_mcp_tool",
    "register_adapter",
    "wrap",
    "wrap_anthropic",
    "wrap_autogen_agent",
    "wrap_autogen_client",
    "wrap_bedrock_client",
    "wrap_cohere",
    "wrap_cohere_client",
    "wrap_deepseek_client",
    "wrap_gemini",
    "wrap_gemini_client",
    "wrap_google_genai",
    "wrap_groq_client",
    "wrap_langchain_model",
    "wrap_langgraph_graph",
    "wrap_llamaindex_agent",
    "wrap_llamaindex_query_engine",
    "wrap_llamaindex_retriever",
    "wrap_mistral_client",
    "wrap_ollama",
    "wrap_openai",
    "wrap_semantic_kernel",
    "wrap_together_client",
    "wrap_vertexai",
]
