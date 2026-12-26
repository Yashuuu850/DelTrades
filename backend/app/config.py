from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    delta_environment: Literal["production", "demo"] = "production"
    delta_api_key: str = ""
    delta_api_secret: str = ""
    delta_demo_api_key: str = ""
    delta_demo_api_secret: str = ""
    delta_base_url: str = "https://api.india.delta.exchange"
    live_trading_enabled: bool = False
    database_url: str = "sqlite:///./trading.db"
    cors_origins: str = "http://localhost:5173"
    # Quote history is intentionally bounded and holds the statistical engine's
    # 60-observation window plus headroom. Age/gap defaults are operational
    # safeguards, not strategy or trading thresholds.
    option_quote_history_capacity: int = Field(default=120, ge=61, le=10_000)
    option_quote_max_age_seconds: float = Field(default=8.0, gt=0, le=300)
    option_quote_max_observation_gap_seconds: float = Field(default=15.0, gt=0, le=900)
    option_quote_clock_skew_tolerance_seconds: float = Field(default=2.0, ge=0, le=60)
    option_ws_reconnect_initial_seconds: float = Field(default=1.0, gt=0, le=60)
    option_ws_reconnect_max_seconds: float = Field(default=30.0, gt=0, le=600)
    option_max_managed_subscriptions: int = Field(default=20, ge=1, le=1000)
    # Experimental paper-exit thresholds; defaults are unvalidated examples.
    exit_z_score_threshold: float = Field(default=2.0, gt=0)
    exit_volatility_ratio_threshold: float = Field(default=1.5, gt=0)
    exit_momentum_reversal_min_return: float = Field(default=0.001, ge=0)
    exit_confirmation_observations: int = Field(default=2, ge=1, le=100)

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @model_validator(mode="after")
    def validate_option_quote_settings(self):
        if self.option_ws_reconnect_max_seconds < self.option_ws_reconnect_initial_seconds:
            raise ValueError("OPTION_WS_RECONNECT_MAX_SECONDS must be >= OPTION_WS_RECONNECT_INITIAL_SECONDS")
        return self

    @property
    def origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def rest_base_url(self) -> str:
        if self.delta_environment == "demo":
            return "https://cdn-ind.testnet.deltaex.org"
        return self.delta_base_url.rstrip("/")

    @property
    def public_websocket_url(self) -> str:
        if self.delta_environment == "demo":
            return "wss://socket-ind-pub.testnet.deltaex.org"
        return "wss://public-socket.india.delta.exchange"

    @property
    def private_websocket_url(self) -> str:
        if self.delta_environment == "demo":
            return "wss://socket-ind.testnet.deltaex.org"
        return "wss://socket.india.delta.exchange"

    @property
    def active_api_key(self) -> str:
        return self.delta_demo_api_key if self.delta_environment == "demo" else self.delta_api_key

    @property
    def active_api_secret(self) -> str:
        return self.delta_demo_api_secret if self.delta_environment == "demo" else self.delta_api_secret

    @property
    def active_credentials_configured(self) -> bool:
        return bool(self.active_api_key and self.active_api_secret)

    @property
    def order_submission_enabled(self) -> bool:
        return self.delta_environment == "production" and self.live_trading_enabled


settings = Settings()
