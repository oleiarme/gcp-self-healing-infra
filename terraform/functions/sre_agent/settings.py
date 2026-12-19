"""Единый источник конфигурации через Pydantic BaseSettings.

Все time-window константы, kill-switch, LLM-параметры, Telegram,
context-gathering параметры — через env-переменные.

Requirements: 4.2, 7.2, 9.1, 9.2, 11.1, 11.4, 13.1, 13.2
"""

from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """SRE-agent configuration — single source of truth.

    All fields map directly to environment variables (case-insensitive).
    No module-level magic numbers anywhere in the codebase — use
    ``settings.<field>`` instead.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    # ─── Identity / GCP ───────────────────────────────────────────────
    gcp_project_id: str
    default_zone: str = "us-central1-a"
    n8n_public_host: str = ""
    # Regional MIG that runs the n8n VM: VM identity for alerts without a
    # VM in the payload (uptime check).
    mig_name: str = "n8n-mig"
    mig_region: str = "us-central1"

    @property
    def project_id(self) -> str:
        """Convenience alias used throughout the codebase (settings.project_id)."""
        return self.gcp_project_id

    # ─── Kill-switch (Req 7.2) ────────────────────────────────────────
    sre_agent_enabled: bool = True

    @property
    def enabled(self) -> bool:
        """Convenience alias used throughout the codebase (settings.enabled)."""
        return self.sre_agent_enabled

    # ─── LLM (Req 4.2, 13.1, 13.2, 11.4) ────────────────────────────
    llm_provider: Literal["gemini", "claude", "openai"] = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    llm_budget_usd_per_day: float = 0.10
    # Only the first N incidents of a UTC day get an LLM diagnosis; the rest
    # get the free rule-based one (still sent to Telegram).
    llm_max_diagnoses_per_day: int = 1
    # Extra daily LLM diagnoses reserved for severity="critical" so an early
    # warning cannot exhaust the day's LLM cap before a real outage.
    llm_critical_extra_diagnoses_per_day: int = 2
    llm_api_key: str = ""  # from Secret Manager via secret_environment_variables
    llm_timeout_seconds: int = 45

    # ─── Telegram ─────────────────────────────────────────────────────
    tg_bot_token: str = ""
    tg_chat_id: str = ""
    # Forum topic (message_thread_id); empty = main chat.
    tg_thread_id: str = ""
    # Brief "Подавлено: …" messages for live-migration / bootstrap-grace
    # suppressions. Off by default: every scheduled morning start produced one.
    notify_suppressed: bool = False

    # ─── Context-gathering ────────────────────────────────────────────
    log_lookback_minutes: int = 5
    log_lines_per_container: int = 100
    max_context_tokens: int = 12000

    # ─── Processing ──────────────────────────────────────────────────
    # 180s leaves 120s headroom for Telegram notify before the 300s function timeout.
    processing_timeout_seconds: int = 180

    # ─── Redaction ────────────────────────────────────────────────────
    redact_ipv4: bool = False

    # ─── OS profile ──────────────────────────────────────────────────
    host_os: Literal["ubuntu", "cos"] = "cos"

    # ─── Time-window contract (Req 9.1, 9.2) ─────────────────────────
    # Single source of truth — env-overridable, synced with Terraform.
    bootstrap_grace_seconds: int = 2400  # = MIG initial_delay_sec (main.tf)
    live_migration_window_sec: int = 300
    correlation_window_sec: int = 90
    cross_kind_correlation_window_sec: int = 180

    # ─── Dedup & correlation store ────────────────────────────────────
    # Short lease held while processing (> 300s function timeout); extended to
    # dedup_ttl_seconds only after handling finishes (sent/suppressed/correlated).
    dedup_lease_seconds: int = 360
    dedup_ttl_seconds: int = 3600
    window_max_open_seconds: int = 1800
    instance_cache_ttl_sec: int = 60


settings = Settings()  # type: ignore[call-arg]
