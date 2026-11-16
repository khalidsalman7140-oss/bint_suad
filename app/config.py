"""Environment configuration. No credentials belong in source control."""
import hashlib
from functools import lru_cache
from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', extra='ignore', hide_input_in_errors=True)
    bot_token: SecretStr
    openrouter_api_key: SecretStr
    openrouter_model: str
    database_url: SecretStr
    webhook_url: str = ''
    webhook_secret: SecretStr
    admin_password: SecretStr
    admin_username: str = 'admin'
    owner_telegram_id: int
    owner_name: str = 'البتول'
    port: int = 10000
    memory_messages: int = 16
    memory_ttl_hours: int = 24
    max_input_chars: int = 3000
    max_output_tokens: int = 500
    user_cooldown_seconds: int = 8
    group_cooldown_seconds: int = 20
    max_ai_per_hour: int = 100
    openrouter_timeout_seconds: int = 35

    @field_validator('webhook_secret')
    @classmethod
    def valid_webhook_secret(cls, value):
        import re
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,256}', value.get_secret_value()):
            raise ValueError('WEBHOOK_SECRET must be 32-256 URL-safe characters')
        return value

    @field_validator('admin_password')
    @classmethod
    def strong_password(cls, value):
        if len(value.get_secret_value()) < 24:
            raise ValueError('ADMIN_PASSWORD must contain at least 24 characters')
        return value

    @field_validator('database_url')
    @classmethod
    def postgres_only(cls, value):
        if not value.get_secret_value().startswith(('postgresql://', 'postgres://')):
            raise ValueError('DATABASE_URL must be PostgreSQL')
        return value

    @model_validator(mode='after')
    def bounds(self):
        if self.owner_telegram_id <= 0:
            raise ValueError('Set OWNER_TELEGRAM_ID to the real numeric owner ID')
        if not 2 <= self.memory_messages <= 40 or not 1 <= self.memory_ttl_hours <= 168:
            raise ValueError('Invalid memory limits')
        if not 100 <= self.max_input_chars <= 8000:
            raise ValueError('Invalid MAX_INPUT_CHARS')
        if not 64 <= self.max_output_tokens <= 1500:
            raise ValueError('Invalid MAX_OUTPUT_TOKENS')
        if min(self.user_cooldown_seconds, self.group_cooldown_seconds) < 1:
            raise ValueError('Cooldown must be positive')
        if not 1 <= self.max_ai_per_hour <= 10000:
            raise ValueError('Invalid hourly budget')
        if not 5 <= self.openrouter_timeout_seconds <= 60:
            raise ValueError('Invalid AI timeout')
        return self

    @property
    def lock_id(self):
        # Stable per bot, not shared between unrelated installations in the same DB.
        digest = hashlib.sha256(self.bot_token.get_secret_value().encode()).digest()
        return int.from_bytes(digest[:8], 'big', signed=True)

    @property
    def webhook_endpoint(self):
        import os
        base = (self.webhook_url or os.getenv('RENDER_EXTERNAL_URL', '')).rstrip('/')
        if not base.startswith('https://'):
            raise ValueError('WEBHOOK_URL (or RENDER_EXTERNAL_URL) must be an HTTPS base URL')
        from urllib.parse import urlparse
        parsed = urlparse(base)
        if parsed.path not in ('', '/') or parsed.query or parsed.fragment or parsed.username:
            raise ValueError('WEBHOOK_URL must contain only https://hostname, no path or credentials')
        return base + '/telegram/webhook'


@lru_cache
def get_settings():
    return Settings()
