"""Runtime configuration, loaded from environment variables (see .env.example)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="", extra="ignore")

    # --- Service -----------------------------------------------------------
    app_name: str = "StructuraMCP"
    public_base_url: str = Field("http://localhost:8000", alias="STRUCTURA_PUBLIC_BASE_URL")
    host: str = Field("0.0.0.0", alias="STRUCTURA_HOST")
    port: int = Field(8000, alias="STRUCTURA_PORT")
    log_level: str = Field("INFO", alias="STRUCTURA_LOG_LEVEL")
    redis_url: str = Field("redis://localhost:6379/0", alias="REDIS_URL")
    admin_token: str = Field("", alias="STRUCTURA_ADMIN_TOKEN")
    # Used by stdio MCP mode where there are no HTTP headers.
    stdio_api_key: str = Field("", alias="STRUCTURA_API_KEY")

    # --- Limits --------------------------------------------------------------
    max_upload_mb: int = Field(40, alias="STRUCTURA_MAX_UPLOAD_MB")
    max_pages: int = Field(500, alias="STRUCTURA_MAX_PAGES")
    url_fetch_timeout_s: float = Field(20.0, alias="STRUCTURA_URL_FETCH_TIMEOUT_S")
    allow_private_urls: bool = Field(False, alias="STRUCTURA_ALLOW_PRIVATE_URLS")

    # --- Extraction ----------------------------------------------------------
    confidence_threshold: float = Field(0.80, alias="STRUCTURA_CONFIDENCE_THRESHOLD")
    cache_ttl_s: int = Field(60 * 60 * 24 * 30, alias="STRUCTURA_CACHE_TTL_S")
    failure_log_path: str = Field("logs/failed_extractions.jsonl", alias="STRUCTURA_FAILURE_LOG")

    # --- LLM fallback --------------------------------------------------------
    llm_provider: Literal["none", "openai", "anthropic"] = Field("none", alias="STRUCTURA_LLM_PROVIDER")
    llm_model: str = Field("", alias="STRUCTURA_LLM_MODEL")
    llm_input_usd_per_mtok: float = Field(0.10, alias="STRUCTURA_LLM_INPUT_USD_PER_MTOK")
    llm_output_usd_per_mtok: float = Field(0.50, alias="STRUCTURA_LLM_OUTPUT_USD_PER_MTOK")
    llm_max_output_tokens: int = Field(16000, alias="STRUCTURA_LLM_MAX_OUTPUT_TOKENS")
    llm_timeout_s: float = Field(120.0, alias="STRUCTURA_LLM_TIMEOUT_S")
    openai_api_key: str = Field("", alias="OPENAI_API_KEY")
    openai_base_url: str = Field("", alias="OPENAI_BASE_URL")
    anthropic_api_key: str = Field("", alias="ANTHROPIC_API_KEY")
    anthropic_base_url: str = Field("", alias="ANTHROPIC_BASE_URL")

    # --- Pricing & guardrails -----------------------------------------------
    price_per_page_usd: float = Field(0.03, alias="STRUCTURA_PRICE_PER_PAGE_USD")
    cogs_target_per_page_usd: float = Field(0.01, alias="STRUCTURA_COGS_TARGET_PER_PAGE_USD")
    max_llm_cost_ratio: float = Field(0.25, alias="STRUCTURA_MAX_LLM_COST_RATIO")
    breaker_window_s: int = Field(3600, alias="STRUCTURA_BREAKER_WINDOW_S")
    breaker_cooldown_s: int = Field(900, alias="STRUCTURA_BREAKER_COOLDOWN_S")
    breaker_min_revenue_usd: float = Field(1.0, alias="STRUCTURA_BREAKER_MIN_REVENUE_USD")
    default_monthly_llm_cap_usd: float = Field(25.0, alias="STRUCTURA_DEFAULT_MONTHLY_LLM_CAP_USD")
    # Self-serve signup (POST /v1/keys): free pages per new key, and abuse limits.
    free_trial_pages: int = Field(25, alias="STRUCTURA_FREE_TRIAL_PAGES")
    signup_per_ip_per_day: int = Field(3, alias="STRUCTURA_SIGNUP_PER_IP_PER_DAY")
    signup_global_per_day: int = Field(200, alias="STRUCTURA_SIGNUP_GLOBAL_PER_DAY")
    # One small file of the visitor's own, read without a key (POST /v1/try), so they see it work on their
    # document before they sign up. Never uses the paid AI reader. 0 files a day turns it off.
    try_max_pages: int = Field(3, alias="STRUCTURA_TRY_MAX_PAGES")
    try_max_mb: int = Field(8, alias="STRUCTURA_TRY_MAX_MB")
    try_per_ip_per_day: int = Field(3, alias="STRUCTURA_TRY_PER_IP_PER_DAY")
    # Keys made at checkout for people who buy without signing up. They start empty, so the limits only stop floods.
    buyer_keys_per_ip_per_day: int = Field(10, alias="STRUCTURA_BUYER_KEYS_PER_IP_PER_DAY")
    buyer_keys_global_per_day: int = Field(300, alias="STRUCTURA_BUYER_KEYS_GLOBAL_PER_DAY")
    try_global_per_day: int = Field(150, alias="STRUCTURA_TRY_GLOBAL_PER_DAY")
    # Sleep-friendly mode for serverless hosts (e.g. Railway Free): no background loops, and
    # Redis connections are closed after this many idle seconds so the container can sleep.
    idle_sleep: bool = Field(False, alias="STRUCTURA_IDLE_SLEEP")
    idle_disconnect_s: float = Field(20.0, alias="STRUCTURA_IDLE_DISCONNECT_S")

    # --- Stripe --------------------------------------------------------------
    stripe_secret_key: str = Field("", alias="STRIPE_SECRET_KEY")
    stripe_webhook_secret: str = Field("", alias="STRIPE_WEBHOOK_SECRET")
    stripe_meter_event_name: str = Field("structura_pages", alias="STRIPE_METER_EVENT_NAME")
    stripe_flush_interval_s: int = Field(60, alias="STRIPE_FLUSH_INTERVAL_S")
    stripe_credit_success_url: str = Field(
        "http://localhost:8000/v1/credits/success", alias="STRIPE_CREDIT_SUCCESS_URL"
    )
    stripe_credit_cancel_url: str = Field("http://localhost:8000/", alias="STRIPE_CREDIT_CANCEL_URL")

    # --- PayPal (prepaid page credits; PayPal's checkout also takes debit/credit cards) -----
    paypal_client_id: str = Field("", alias="PAYPAL_CLIENT_ID")
    paypal_client_secret: str = Field("", alias="PAYPAL_CLIENT_SECRET")
    paypal_webhook_id: str = Field("", alias="PAYPAL_WEBHOOK_ID")
    paypal_env: str = Field("live", alias="PAYPAL_ENV")  # live (default) | sandbox
    paypal_api_base: str = Field("", alias="PAYPAL_API_BASE")  # optional override, e.g. for tests

    # --- Sign in with Google (optional): a Google OAuth web client id; empty turns it off ---------
    google_client_id: str = Field("", alias="GOOGLE_CLIENT_ID")

    def default_llm_model(self) -> str:
        if self.llm_model:
            return self.llm_model
        return {"openai": "gpt-6-luna", "anthropic": "claude-haiku-5-5"}.get(self.llm_provider, "")


@lru_cache
def get_settings() -> Settings:
    return Settings()
