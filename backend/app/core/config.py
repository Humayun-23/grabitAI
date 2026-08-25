from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+asyncpg://grabitai:grabitai@localhost:5432/grabitai"
    redis_url: str = "redis://localhost:6379/0"
    debug: bool = False

    razorpay_key_id: str = ""
    anthropic_api_key: str = ""
    anthropic_base_url: str = ""  # set for Anthropic-compatible gateways
    anthropic_model: str = "claude-sonnet-4-6"
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""  # set in the Razorpay dashboard per webhook


@lru_cache
def get_settings() -> Settings:
    return Settings()
