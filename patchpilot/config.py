"""Runtime configuration.

Two lessons are baked in here.

`.env` is resolved against the *package root*, not the working directory. A reviewer is
invoked from wherever the checkout happens to be (an Action workspace, a repo subdir, a
test tmpdir), and a config file that silently fails to load looks exactly like a missing
API key three call frames later.

Secrets are read from unprefixed env vars (`GITHUB_TOKEN`, `GROQ_API_KEY`) because that is
what GitHub Actions and every provider SDK already populate. Tunables carry the
`PATCHPILOT_` prefix so they cannot collide with the host repo's own environment.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        env_prefix="PATCHPILOT_",
        extra="ignore",
    )

    # --- models --------------------------------------------------------------
    review_model: str = "groq:openai/gpt-oss-120b"
    fallback_models: str = "mistral:mistral-small-latest"
    request_timeout_s: float = 120.0
    #: Free tiers meter per MINUTE, so five passes fired simultaneously trip the quota on
    #: the first burst and then spend a minute backing off. Measured on Groq's free tier:
    #: five concurrent passes produced a 429 on every one of them, ~90s of retry sleeps,
    #: and one pass that exhausted its retries and lost its findings. Staggering the
    #: requests costs a few seconds and avoids all of it.
    min_request_interval_s: float = 0.6

    # --- budgets -------------------------------------------------------------
    #: Ceiling on assembled context per hunk-group, before the prompt scaffold.
    max_context_tokens: int = 20_000
    #: Hard cap on comments posted to one PR. Precision over coverage, deliberately.
    max_comments_per_pr: int = 10
    #: Findings below this confidence are suppressed. Tuned on the benchmark, not guessed.
    min_confidence: float = 0.6
    max_cost_per_pr_usd: float = 0.05
    #: Files above this many changed lines are still reviewed, but context is rationed first.
    max_files_reviewed: int = 40

    # --- secrets (unprefixed) ------------------------------------------------
    github_token: str = Field(default="", alias="GITHUB_TOKEN")
    groq_api_key: str = Field(default="", alias="GROQ_API_KEY")
    mistral_api_key: str = Field(default="", alias="MISTRAL_API_KEY")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    openrouter_api_key: str = Field(default="", alias="OPENROUTER_API_KEY")

    # --- logging -------------------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = False

    @property
    def model_chain(self) -> list[str]:
        """Primary model first, then each configured fallback."""
        chain = [self.review_model]
        chain += [m.strip() for m in self.fallback_models.split(",") if m.strip()]
        return chain

    def export_provider_keys(self) -> list[str]:
        """Publish keys loaded from `.env` into the process environment.

        The LLM client reads `os.environ` deliberately: inside a GitHub Action the keys
        arrive as real environment variables and there is no `.env` at all. Locally they
        come from `.env`, which pydantic-settings loads into *this object* and nowhere
        else — so without this bridge every provider reports "key is not set" while the
        key sits right there in the config.

        A variable already present in the environment always wins; `.env` is the fallback,
        never an override.
        """
        exported: list[str] = []
        for env_name, value in (
            ("GROQ_API_KEY", self.groq_api_key),
            ("MISTRAL_API_KEY", self.mistral_api_key),
            ("GEMINI_API_KEY", self.gemini_api_key),
            ("OPENROUTER_API_KEY", self.openrouter_api_key),
            ("GITHUB_TOKEN", self.github_token),
        ):
            if value and not os.environ.get(env_name):
                os.environ[env_name] = value
                exported.append(env_name)
        return exported


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
