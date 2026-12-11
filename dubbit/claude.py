"""One place that talks to Claude.

CLAUDE_BACKEND=cli (default): runs the `claude` terminal command, so it uses your
Claude plan's usage limits and never the Anthropic API. When the plan's limit is
reached the job pauses (ClaudeLimit); it never switches to the API on its own.

CLAUDE_BACKEND=api: the Anthropic API with ANTHROPIC_API_KEY (billed per token).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from functools import lru_cache

from pydantic import BaseModel, ValidationError

from .config import settings


class ClaudeLimit(Exception):
    """Your Claude plan's usage limit is used up. Resume after it resets."""


def backend() -> str:
    return settings.claude_backend


def ask(system: str, user: str, schema: type[BaseModel], effort: str | None = None,
        max_tokens: int = 16000) -> BaseModel:
    effort = effort or settings.claude_effort
    if backend() == "api":
        return _ask_api(system, user, schema, effort, max_tokens)
    return _ask_cli(system, user, schema, effort)


# ---------------------------------------------------------------- terminal (your plan)
def _claude_bin() -> str:
    path = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    if not os.path.exists(path):
        raise RuntimeError("The `claude` command was not found. Install Claude Code, or set "
                           "CLAUDE_BACKEND=api in .env.")
    return path


def _env() -> dict:
    env = dict(os.environ)
    # Without these the terminal command would bill the API key instead of your plan.
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
              "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_BASE_URL"):
        env.pop(k, None)
    return env


LIMIT_WORDS = ("usage limit", "rate limit", "hit your limit", "limit reached", "resets", "out of usage")


def _ask_cli(system: str, user: str, schema: type[BaseModel], effort: str) -> BaseModel:
    cmd = [
        _claude_bin(), "-p",
        "--model", settings.claude_model,
        "--effort", effort,
        "--system-prompt", system,
        "--json-schema", json.dumps(schema.model_json_schema()),
        "--output-format", "json",
        # Keep each call small: no tools, connected apps, skills, settings or saved sessions.
        "--tools", "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--setting-sources", "",
        "--no-session-persistence",
    ]
    workdir = settings.cache_dir / "claude-cli"
    workdir.mkdir(exist_ok=True)
    last = ""
    for _attempt in range(2):
        try:
            p = subprocess.run(cmd, input=user, capture_output=True, text=True, env=_env(),
                               cwd=workdir, timeout=900)
        except subprocess.TimeoutExpired:
            last = "Claude took longer than 15 minutes"
            continue
        try:
            out = json.loads(p.stdout)
        except json.JSONDecodeError:
            out = {"is_error": True, "result": (p.stdout + p.stderr).strip()}
        text = str(out.get("result") or "")
        if out.get("is_error") or p.returncode != 0:
            low = (text + p.stderr).lower()
            if out.get("api_error_status") == 429 or any(w in low for w in LIMIT_WORDS):
                raise ClaudeLimit(f"Claude usage limit reached ({text.strip()[:160] or 'try again later'}). "
                                  "Click Try again after it resets. Nothing done so far is lost.")
            if "login" in low or "auth" in low or "api key" in low:
                raise RuntimeError("Claude Code is not logged in. Run `claude` in a terminal and "
                                   "log in with your Claude account, then try again.")
            last = text.strip()[:300] or p.stderr.strip()[:300]
            continue
        if out.get("stop_reason") == "refusal" or out.get("safety_stops"):
            raise RuntimeError("Claude declined this request. Try editing these lines by hand.")
        data = out.get("structured_output")
        if data is None:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                last = "Claude's answer was not in the expected format"
                continue
        try:
            return schema.model_validate(data)
        except ValidationError as e:
            last = f"Claude's answer was not in the expected format: {e.errors()[0]['msg']}"
    raise RuntimeError(f"Claude (terminal) failed: {last}")


# ---------------------------------------------------------------- Anthropic API (per-token)
@lru_cache(maxsize=1)
def _client():
    import anthropic
    return anthropic.Anthropic()


def _ask_api(system: str, user: str, schema: type[BaseModel], effort: str, max_tokens: int) -> BaseModel:
    resp = _client().beta.messages.parse(
        model=settings.claude_model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": effort},
        # If a safety classifier declines (violent game scenes can trigger this),
        # the API retries on a fallback model inside the same call.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined this request. Try editing these lines by hand.")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("Claude's answer was cut off; lower TRANSLATE_CHUNK in .env.")
    return resp.parsed_output
