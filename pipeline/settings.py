"""Centralized settings. All env vars flow through here."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ---- Supabase ----
    supabase_url: str
    supabase_service_role_key: str

    # ---- AWS / S3 ----
    aws_region: str = "us-west-2"
    s3_bucket_raw: str = "dsci-raw-docs"
    s3_bucket_simplified: str = "dsci-simplified-docs"
    # If AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY are unset, boto3 falls back
    # to the IAM role (Lambda execution role or EC2 instance profile).

    # ---- LLM providers ----
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None

    simplifier_provider: Literal["anthropic", "openai"] = "anthropic"
    simplifier_model: str = "claude-haiku-4-5-20251001"
    embedding_model: str = "text-embedding-3-small"
    embedding_provider: Literal["openai"] = "openai"

    # ---- Bill-tracking APIs ----
    openstates_api_key: str | None = None
    legiscan_api_key: str | None = None
    courtlistener_api_key: str | None = None

    # ---- Westlaw (optional, paid contract only) ----
    westlaw_api_key: str | None = None
    westlaw_base_url: str = "https://api.thomsonreuters.com/legal/v1"

    # ---- Pipeline behavior ----
    sources_yaml_path: Path = Path("./config/sources.yaml")
    log_level: str = "INFO"
    dry_run: bool = False
    max_concurrent_fetches: int = 4
    http_user_agent: str = "DSCIai-Pipeline/0.2 (+contact@dsci-ai.example)"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
