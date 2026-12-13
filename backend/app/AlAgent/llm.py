"""Single LLM instance shared by the CLI script and the API.

Prompt templates live in `prompts.py`.
"""
import os
from pathlib import Path
from dotenv import load_dotenv

# Load env BEFORE importing langchain. langchain-core reads the LANGSMITH_*
# tracing vars (LANGSMITH_TRACING / LANGSMITH_API_KEY / LANGSMITH_PROJECT) and
# caches the result via functools.lru_cache, so they must be in os.environ
# before any langchain module is imported. The main .env holds app config;
# .env.langsmith holds LangSmith keys (gitignored, override=true so the
# LangSmith file wins for any var present in both).
load_dotenv()
load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env.langsmith", override=True)

from langchain_openai import ChatOpenAI  # noqa: E402

# OpenRouter (OpenAI-compatible) so models can be swapped via env only:
# LLM_API_KEY, LARGE_LLM, SMALL_LLM (e.g. google/gemini-4-neon), LLM_BASE_URL
_kwargs = dict(
    openai_api_key=os.getenv("LLM_API_KEY"),
    openai_api_base=os.getenv("LLM_BASE_URL") or "https://openrouter.ai/api/v1",
    max_tokens=8192,
)

llm = ChatOpenAI(model=os.getenv("LARGE_LLM"), **_kwargs)
llm_small = ChatOpenAI(model=os.getenv("SMALL_LLM") or os.getenv("LARGE_LLM"), **_kwargs)
