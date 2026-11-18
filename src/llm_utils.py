import os
import re
import time
from typing import Generator
import logging
import math
import random
import requests
import os
from constants import REPO_ROOT

logger = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT_FOR_SEARCH_QUEST = (
	"You are a helpful assistant tasked with creating a search query based on a directive. "
	"Output nothing but the search query you create, and do not include any additional commentary or explanation. "
	"Do not include any labels or quotes. "
	"The search query must be the only output, and do not format the query as an imperative to 'search for' something. "
	"Imagine that your output will be fed directly into a search engine as you provide it. "
	"For example, if the directive is 'Search on Bing for the latest news about space exploration', you might output 'latest news space exploration'. "
	"Outputting 'search on Bing for the latest news about space exploration' or 'search bing.com/news for space exploration' would be incorrect, "
	"as those answers include instructions to perform a search rather than just the search query itself. "
	"Additionally, be specific, e.g. if a prompt asks you to search for vacation flights, include "
	"a specific destination rather than just searching 'vacation flights'. The current year is 2026. "
	"Make your query concise, ideally 6 words or less, and do not include any punctuation. "
)

DEFAULT_USER_PROMPT_FOR_SEARCH_QUEST_WITHOUT_DESC = """Base your search query on the following task description: """

DEFAULT_SYSTEM_PROMPT_FOR_SEARCH_POINTS = (
	"The user is interested in learning more about topics related to a word that will be given to you. "
	"Your task is to come up with subsequent search queries that relate to each other, each one branching out "
	"from the previous one so that the user can explore a topic in depth. Your first search query should be "
	"based on the word that the user gives you, and each subsequent search query should be at least remotely based on the previous ones. "
	"Output only the single search query you come up with and do not include any additional commentary or explanation. Do not include any labels or quotes. "
	"The search queries should ideally be short (6 words max) and do not need to be fully fledged questions, but they should be unique. The current year is 2026."
)

DEFAULT_USER_PROMPT_FOR_SEARCH_POINTS_WITHOUT_DESC = """Generate the first search query based on the following word: """

USER_PROMPT_FOR_SEARCH_QUERY_CONTINUATION = """Generate the next search query."""

MAX_EMPTY_RETRIES = 5

# A local model server that is still booting refuses connections for a while
# after Windows starts. Wait for it instead of silently using fallback queries.
MAX_LOCAL_STARTUP_RETRIES = 3
DEFAULT_LOCAL_STARTUP_RETRY_SECONDS = 5.0

_startup_wait_pending = True

DEFAULT_LLM_PROVIDER = "local"

def _get_llm_provider() -> str:
	return os.getenv("LLM_PROVIDER", DEFAULT_LLM_PROVIDER).strip().lower()

def _is_local_provider() -> bool:
	return _get_llm_provider() in ("local", "ollama")

def _get_startup_retry_settings() -> tuple[int, float]:
	"""Read per call so .env edits apply without reimporting the module."""
	try:
		retries = int(os.getenv("LLM_STARTUP_RETRIES", str(MAX_LOCAL_STARTUP_RETRIES)))
	except ValueError:
		retries = MAX_LOCAL_STARTUP_RETRIES

	try:
		delay = float(os.getenv("LLM_STARTUP_RETRY_SECONDS", str(DEFAULT_LOCAL_STARTUP_RETRY_SECONDS)))
	except ValueError:
		delay = DEFAULT_LOCAL_STARTUP_RETRY_SECONDS

	# Negative retry counts are a configuration error, not an intentional
	# fail-fast (0 is); non-finite delays would make time.sleep raise.
	if not math.isfinite(delay) or delay < 0:
		delay = DEFAULT_LOCAL_STARTUP_RETRY_SECONDS
	if retries < 0:
		retries = MAX_LOCAL_STARTUP_RETRIES

	return retries, delay

def _get_llm_base_url() -> str:
	provider = _get_llm_provider()
	if provider in ("openrouter", "open-router"):
		return os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip().rstrip("/")
	elif provider in ("local", "ollama"):
		if base := os.getenv("LOCAL_LLM_BASE_URL", "").strip():
			return base.rstrip("/")
		host = os.getenv("OLLAMA_HOST", "localhost:11434").strip()
		if not host.startswith(("http://", "https://")):
			host = f"http://{host}"
		return f"{host.rstrip('/')}/v1"

	raise ValueError(f"Unsupported LLM_PROVIDER: {provider}. Supported values are 'openrouter' and 'local'.")

def _get_llm_model() -> str:
	provider = _get_llm_provider()
	if provider in ("openrouter", "open-router"):
		return os.getenv("OPENROUTER_MODEL", "openrouter/free").strip()
	elif provider in ("local", "ollama"):
		return os.getenv("LOCAL_LLM_MODEL", "gemma4:cloud").strip()

	raise ValueError(f"Unsupported LLM_PROVIDER: {provider}. Supported values are 'openrouter' and 'local'.")

def _get_llm_headers() -> dict[str, str]:
	headers = {
		"Content-Type": "application/json",
	}

	if _get_llm_provider() in {"openrouter", "open-router"}:
		api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
		if not api_key:
			raise RuntimeError("OPENROUTER_API_KEY is required when LLM_PROVIDER=openrouter")

		headers["Authorization"] = f"Bearer {api_key}"
		referer = os.getenv("OPENROUTER_HTTP_REFERER", "").strip()
		title = os.getenv("OPENROUTER_TITLE", "").strip()

		if referer:
			headers["HTTP-Referer"] = referer
		if title:
			headers["X-Title"] = title
		return headers

	api_key = os.getenv("LOCAL_LLM_API_KEY", "").strip()
	if api_key:
		headers["Authorization"] = f"Bearer {api_key}"

	return headers

def _post_chat_completion(messages: list[dict[str, str]]) -> requests.Response:
	global _startup_wait_pending

	url = f"{_get_llm_base_url()}/chat/completions"
	headers = _get_llm_headers()
	payload = {
		"model": _get_llm_model(),
		"messages": messages,
	}
	timeout = float(os.getenv("LLM_REQUEST_TIMEOUT_SECONDS", "60"))

	if not _is_local_provider() or not _startup_wait_pending:
		return requests.post(url, headers=headers, json=payload, timeout=timeout)

	retries, delay = _get_startup_retry_settings()

	# One wait window per run: a server that is really absent falls back on every
	# later query instead of paying the wait again.
	_startup_wait_pending = False

	for attempt in range(retries + 1):
		try:
			return requests.post(url, headers=headers, json=payload, timeout=timeout)
		except requests.exceptions.ConnectionError:
			if attempt >= retries:
				raise

			if attempt == 0:
				logger.warning(
					"Local LLM endpoint %s is not accepting connections yet; waiting up to %.0fs for it to start.",
					url,
					retries * delay,
				)
			else:
				logger.debug("Local LLM endpoint still unreachable, retry %s/%s", attempt + 1, retries)

			time.sleep(delay)

	raise RuntimeError("Local LLM request retry loop exited without a response")

def get_llm_response(messages: list[dict[str, str]]) -> str:
	response = _post_chat_completion(messages)
	response.raise_for_status()

	content = response.json()["choices"][0]["message"]["content"]

	if not isinstance(content, str):
		raise RuntimeError(f"Unexpected LLM response content type: {type(content)!r}")

	return content

def get_nonempty_llm_response(messages: list[dict[str, str]]) -> str:
	"""Retry a bounded number of times instead of spinning forever on empties."""
	for attempt in range(MAX_EMPTY_RETRIES):
		response = get_llm_response(messages)

		if response and response.strip():
			return response

		logger.warning("Empty LLM response, retry %s/%s", attempt + 1, MAX_EMPTY_RETRIES)

	raise RuntimeError(f"LLM returned nothing usable after {MAX_EMPTY_RETRIES} attempts")

def get_search_query_from_task_description(task_description: str) -> str:
	# compat
	if "lyrics of your favorite song" in task_description.lower(): return "sweet caroline lyrics"

	messages = [
		{
			"role": "system",
			"content": DEFAULT_SYSTEM_PROMPT_FOR_SEARCH_QUEST
		},
		{
			"role": "user",
			"content": DEFAULT_USER_PROMPT_FOR_SEARCH_QUEST_WITHOUT_DESC + task_description
		}
	]

	try:
		response = get_nonempty_llm_response(messages)
		return response.lower()
	except Exception as exc:
		logger.warning("LLM is offline or unavailable (%s). Using fallback search query generator.", exc)
		words = [w for w in re.sub(r"[^\w\s]", "", task_description).split() if len(w) > 3 and w.lower() not in {"search", "bing", "find", "about", "with", "from", "that", "this"}]
		fallback_query = " ".join(words[:4]) if words else f"{get_random_noun()} search"
		return fallback_query.lower()


def get_related_search_queries(seed_word: str, num_queries: int=20) -> Generator[str, None, None]:
	messages = [
		{
			"role": "system",
			"content": DEFAULT_SYSTEM_PROMPT_FOR_SEARCH_POINTS
		},
		{
			"role": "user",
			"content": DEFAULT_USER_PROMPT_FOR_SEARCH_POINTS_WITHOUT_DESC + seed_word
		}
	]

	use_fallback = False

	for _ in range(num_queries):
		if not use_fallback:
			try:
				response = get_nonempty_llm_response(messages)
				yield response.lower()

				messages.append({
					"role": "assistant",
					"content": response
				})

				messages.append({
					"role": "user",
					"content": USER_PROMPT_FOR_SEARCH_QUERY_CONTINUATION
				})
				continue
			except Exception as exc:
				logger.warning("LLM is offline or unavailable (%s). Using built-in generator for remaining queries.", exc)
				use_fallback = True

		noun1 = get_random_noun()
		noun2 = get_random_noun()
		yield f"{seed_word} {noun1} {noun2}".lower()


NOUNS = [
	noun.strip().lower() for noun in open(os.path.join(REPO_ROOT, "nouns.txt"), "r", encoding="utf-8").read().splitlines()
	if len(noun.strip()) >= 3
]


def get_random_noun() -> str:
	return random.choice(NOUNS)
