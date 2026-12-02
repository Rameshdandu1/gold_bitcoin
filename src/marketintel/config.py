"""Environment-driven settings; live external services are OFF by default."""

from decimal import Decimal, InvalidOperation
from pathlib import Path

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Dual AI Market Intelligence"
    live_ingestion_enabled: bool = False
    ai_enabled: bool = False
    trading_enabled: bool = False
    alerts_enabled: bool = False
    paper_collection_enabled: bool = False
    btc_five_minute_reports_enabled: bool = False
    telegram_reports_enabled: bool = False
    btc_ten_minute_reports_enabled: bool = False
    btc_ten_minute_telegram_enabled: bool = False
    btc_ten_minute_narration_enabled: bool = False

    delta_rest_url: str = "https://api.india.delta.exchange"
    delta_ws_url: str = "wss://public-socket.india.delta.exchange"
    btc_symbol: str = "BTCUSD"
    gold_symbol: str = "XAUTUSD"
    database_path: Path = Path("data/marketintel.sqlite3")
    research_database_path: Path = Path("data/research.sqlite3")
    paper_database_path: Path = Path("data/paper.sqlite3")
    data_max_age_seconds: int = Field(default=180, ge=15, le=3600)
    delta_book_max_age_seconds: float = Field(default=10, ge=1, le=120)
    delta_persistence_queue_size: int = Field(default=8192, ge=256, le=100_000)
    delta_persistence_batch_size: int = Field(default=256, ge=16, le=2000)
    delta_discovery_refresh_seconds: int = Field(default=300, ge=30, le=3600)
    delta_discovery_max_age_seconds: int = Field(default=900, ge=30, le=86400)
    delta_reconciliation_max_age_seconds: int = Field(default=180, ge=15, le=3600)
    poll_seconds: int = Field(default=30, ge=10, le=600)
    min_reward_risk: float = Field(default=1.5, ge=1, le=20)
    max_ai_calls_per_day: int = Field(default=50, ge=0)
    ai_total_deadline_seconds: int = Field(default=90, ge=5, le=600)
    ai_attempt_timeout_seconds: float = Field(default=25, ge=1, le=120)
    ai_queue_max_age_seconds: int = Field(default=120, ge=5, le=3600)
    ai_job_lease_seconds: int = Field(default=120, ge=30, le=900)
    ai_max_attempts_per_provider: int = Field(default=2, ge=1, le=5)
    ai_max_output_tokens: int = Field(default=650, ge=64, le=4096)
    ai_max_input_tokens: int = Field(default=30_000, ge=1000, le=200_000)
    ai_provider_call_limit_per_day: int = Field(default=25, ge=0)
    ai_total_call_limit_per_day: int = Field(default=50, ge=0)
    ai_total_cost_limit_microusd_per_day: int = Field(default=0, ge=0)
    openai_input_microusd_per_million_tokens: int | None = Field(default=None, ge=0)
    openai_output_microusd_per_million_tokens: int | None = Field(default=None, ge=0)
    anthropic_input_microusd_per_million_tokens: int | None = Field(default=None, ge=0)
    anthropic_output_microusd_per_million_tokens: int | None = Field(default=None, ge=0)
    risk_fee_bps: str = ""
    risk_slippage_bps: str = ""
    risk_maximum_entry_drift_bps: str = "10"
    risk_maximum_spread_bps: str = "10"
    risk_minimum_net_reward_risk: str = "1.5"

    openai_api_key: str = ""
    openai_model: str = ""
    anthropic_api_key: str = ""
    anthropic_model: str = ""
    operator_auth_enabled: bool = True
    operator_username: str = ""
    operator_password: SecretStr = SecretStr("")
    cors_allowed_origins_csv: str = "http://127.0.0.1:5173,http://localhost:5173"
    slack_bot_token: SecretStr = SecretStr("")
    slack_channel_id: str = ""
    alert_max_attempts: int = Field(default=3, ge=1, le=10)
    alert_lease_seconds: int = Field(default=30, ge=5, le=300)
    btc_report_grace_seconds: int = Field(default=5, ge=0, le=60)
    btc_ten_minute_wait_seconds: int = Field(default=30, ge=5, le=120)
    btc_ten_minute_narration_deadline_seconds: int = Field(default=20, ge=2, le=60)
    btc_ten_minute_narration_call_limit_per_day: int = Field(default=0, ge=0, le=144)
    btc_ten_minute_narration_call_limit_30_days: int = Field(default=0, ge=0, le=4320)
    btc_ten_minute_narration_max_output_tokens: int = Field(default=300, ge=64, le=1000)
    btc_ten_minute_openai_model: str = ""
    btc_hourly_lookback_days: int = Field(default=12, ge=9, le=90)
    btc_hourly_retry_attempts: int = Field(default=3, ge=1, le=8)
    btc_hourly_retry_base_seconds: float = Field(default=1, ge=0.1, le=60)
    btc_hourly_refresh_delay_seconds: int = Field(default=10, ge=0, le=300)
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""
    telegram_report_max_attempts: int = Field(default=3, ge=1, le=10)
    telegram_report_lease_seconds: int = Field(default=30, ge=5, le=300)
    telegram_report_max_message_length: int = Field(default=3900, ge=256, le=4096)
    telegram_report_delivery_format: str = Field(
        default="AUTO_RICH", pattern="^(AUTO_RICH|HTML_COMPATIBILITY)$"
    )
    btc_context_timeout_seconds: float = Field(default=10, ge=1, le=60)
    btc_context_poll_seconds: int = Field(default=60, ge=15, le=3600)
    binance_context_enabled: bool = False
    binance_spot_rest_url: str = "https://data-api.binance.vision"
    binance_futures_context_enabled: bool = False
    binance_futures_rest_url: str = "https://fapi.binance.com"
    coinbase_context_enabled: bool = False
    coinbase_exchange_rest_url: str = "https://api.exchange.coinbase.com"
    alternative_me_context_enabled: bool = False
    alternative_me_url: str = "https://api.alternative.me"
    marketaux_context_enabled: bool = False
    marketaux_api_key: SecretStr = SecretStr("")
    marketaux_url: str = "https://api.marketaux.com/v1"
    fred_context_enabled: bool = False
    fred_api_key: SecretStr = SecretStr("")
    fred_url: str = "https://api.stlouisfed.org/fred"
    coinglass_enabled: bool = False
    coinglass_api_key: str = ""
    coinglass_base_url: str = "https://open-api-v4.coinglass.com"
    coinglass_plan: str = Field(
        default="HOBBYIST", pattern="^(HOBBYIST|STARTUP|STANDARD|PROFESSIONAL|ENTERPRISE)$"
    )

    @field_validator(
        "openai_input_microusd_per_million_tokens",
        "openai_output_microusd_per_million_tokens",
        "anthropic_input_microusd_per_million_tokens",
        "anthropic_output_microusd_per_million_tokens",
        mode="before",
    )
    @classmethod
    def blank_optional_rates_are_missing(cls, value: object) -> object:
        """The distributed template uses blanks to mean deliberately unconfigured pricing."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator(
        "risk_fee_bps",
        "risk_slippage_bps",
        "risk_maximum_entry_drift_bps",
        "risk_maximum_spread_bps",
        "risk_minimum_net_reward_risk",
    )
    @classmethod
    def finite_non_negative_decimal_settings(cls, value: str) -> str:
        if value == "":
            return value
        try:
            parsed = Decimal(value)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Risk settings must be finite decimal values") from exc
        if not parsed.is_finite() or parsed < 0:
            raise ValueError("Risk settings must be finite non-negative decimal values")
        return value

    @model_validator(mode="after")
    def block_execution(self) -> "Settings":
        if self.trading_enabled:
            raise ValueError("This research MVP must never enable TRADING_ENABLED")
        return self
