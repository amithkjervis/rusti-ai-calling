"""Application settings loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE_PATH = BACKEND_ROOT / ".env"


class Settings(BaseSettings):
    """Runtime configuration for the Rusti AI Calling service."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE_PATH,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "Rusti AI Calling Assistant"
    app_env: Literal["development", "staging", "production", "test"] = "development"
    app_version: str = "0.1.0"
    debug: bool = True
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # CORS
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # Database
    database_url: str = "sqlite:///./rusti_calling.db"

    # Calling Safeguards
    require_explicit_consent: bool = True
    max_calls_per_number_per_day: int = Field(default=3, ge=1)
    call_cooldown_minutes: int = Field(default=60, ge=0)

    # Phase 2: WebRTC & Voice Audio Settings
    webrtc_ice_servers: str = "stun:stun.l.google.com:19302"
    voice_input_sample_rate: int = Field(default=16000, ge=8000, le=48000)
    voice_output_sample_rate: int = Field(default=24000, ge=8000, le=48000)

    # External Providers (kept server-side only)
    sarvam_api_key: SecretStr | None = None
    sarvam_stt_model: str = "saaras:v4"
    sarvam_high_vad_sensitivity: bool = False
    telephony_high_vad_sensitivity: bool = True
    sarvam_interrupt_min_speech_frames: int = Field(default=2, ge=1, le=20)
    sarvam_min_speech_frames: int = Field(default=2, ge=1, le=20)
    sarvam_positive_speech_threshold: float = Field(default=0.40, ge=0.1, le=0.95)
    sarvam_negative_frames_count: int | None = Field(default=None, ge=1)
    sarvam_negative_frames_window: int | None = Field(default=None, ge=1)
    sarvam_tts_model: str = "bulbul:v3"
    sarvam_tts_voice: str = "shubh"
    sarvam_tts_male_voice: str = "shubh"
    sarvam_tts_female_voice: str = "priya"
    auto_opposite_gender_voice: bool = True
    sarvam_tts_min_buffer_size: int = Field(default=12, ge=10, le=200)
    telephony_local_barge_in_enabled: bool = True
    telephony_barge_in_rms_threshold: float = Field(default=950.0, ge=200.0, le=10000.0)
    telephony_barge_in_min_speech_frames: int = Field(default=3, ge=1, le=20)

    # Turn-taking & pause tolerance (1.2-1.5s browser hold; snappy 0.45s PSTN hold on top of Sarvam VAD)
    end_of_turn_silence_secs: float = Field(default=1.35, ge=0.2, le=5.0)
    telephony_end_of_turn_silence_secs: float = Field(default=0.45, ge=0.1, le=3.0)
    user_turn_stop_timeout_secs: float = Field(default=6.0, ge=1.0, le=30.0)

    llm_provider: str | None = "sarvam"
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    llm_reasoning_effort: Literal["none", "low", "medium", "high", "max"] = "none"
    llm_max_tokens: int = Field(default=180, ge=32, le=1024)

    exotel_account_sid: str | None = None
    exotel_api_key: SecretStr | None = None
    exotel_api_token: SecretStr | None = None
    exotel_subdomain: str | None = None
    exotel_caller_id: str | None = None

    # Rusti Marketplace Internal Assistant Integration (read-only, server-side only)
    rusti_marketplace_base_url: str | None = None
    rusti_assistant_api_key: SecretStr | None = None
    rusti_marketplace_timeout_secs: float = Field(default=6.0, ge=1.0, le=30.0)

    # Phase 4A.1: Rusti Activity Event Receiver (HMAC-SHA256 authenticated)
    calling_event_api_key: SecretStr | None = None
    calling_event_hmac_secret: SecretStr | None = None
    calling_event_timestamp_tolerance_secs: int = Field(default=300, ge=30, le=3600)

    # Step 4A: FreJun Teler Sandbox Telephony Configuration (server-side only)
    frejun_api_key: SecretStr | None = None
    teler_api_key: SecretStr | None = None
    teler_api_base_url: str = "https://api.frejun.ai"
    teler_app_id: str | None = None
    teler_webhook_secret: SecretStr | None = None
    teler_flow_token: SecretStr | None = None
    teler_outbound_flow_secret: SecretStr | None = None
    teler_flow_token_ttl_secs: int = Field(default=300, ge=30, le=3600)
    teler_from_number: str | None = None
    teler_public_base_url: str | None = None
    teler_sandbox_verified_to_number: str | None = None
    teler_stream_sample_rate: int = Field(default=16000)
    teler_outbound_sample_rate: int = Field(default=8000)
    teler_chunk_size_ms: int = Field(default=100, ge=20, le=2000)
    teler_webhook_tolerance_secs: int = Field(default=300, ge=30, le=3600)

    # Phase 5 / 7: Admin Dashboard & Scheduled Calling Controls (server-side only)
    admin_dashboard_api_key: SecretStr | None = None
    teler_sandbox_only: bool = True
    scheduler_enabled: bool = True
    scheduler_poll_interval_secs: float = Field(default=5.0, ge=1.0, le=60.0)
    allowed_calling_start_hour_ist: int = Field(default=9, ge=0, le=23)
    allowed_calling_end_hour_ist: int = Field(default=21, ge=1, le=24)

    # Phase B: Automatic App-Interaction Event Calling Policy
    auto_call_enabled: bool = False
    auto_call_debounce_secs: int = Field(default=120, ge=0, le=3600)
    auto_call_registration_delay_secs: int = Field(default=45, ge=0, le=3600)
    auto_call_event_types: str = (
        "customer.registered,product.searched,product.viewed,product.inquiry,order.placed"
    )
    auto_call_default_language: str = "auto"

    @field_validator(
        "sarvam_api_key",
        "sarvam_negative_frames_count",
        "sarvam_negative_frames_window",
        "llm_provider",
        "llm_api_key",
        "llm_model",
        "exotel_account_sid",
        "exotel_api_key",
        "exotel_api_token",
        "exotel_subdomain",
        "exotel_caller_id",
        "rusti_marketplace_base_url",
        "rusti_assistant_api_key",
        "calling_event_api_key",
        "calling_event_hmac_secret",
        "frejun_api_key",
        "teler_api_key",
        "teler_app_id",
        "teler_webhook_secret",
        "teler_flow_token",
        "teler_outbound_flow_secret",
        "teler_from_number",
        "teler_public_base_url",
        "teler_sandbox_verified_to_number",
        "admin_dashboard_api_key",
        mode="before",
    )
    @classmethod
    def _empty_string_to_none(cls, value: object) -> object:
        """Normalize empty environment variable strings to None."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("teler_stream_sample_rate", "teler_outbound_sample_rate", mode="before")
    @classmethod
    def _validate_teler_sample_rate(cls, value: object, info) -> int:
        """Accept 8000 or 16000 Hz (including '8k'/'16k'), defaulting empty to field default."""
        default_rate = 8000 if info.field_name == "teler_outbound_sample_rate" else 16000
        if value is None or (isinstance(value, str) and not value.strip()):
            return default_rate
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized == "8k":
                return 8000
            if normalized == "16k":
                return 16000
            rate = int(normalized)
        elif isinstance(value, int) and not isinstance(value, bool):
            rate = value
        else:
            raise ValueError(f"{info.field_name} must be 8000 or 16000.")
        if rate not in (8000, 16000):
            raise ValueError(f"{info.field_name} must be 8000 or 16000.")
        return rate

    @field_validator("teler_chunk_size_ms", mode="before")
    @classmethod
    def _default_empty_chunk_size(cls, value: object) -> object:
        """Default empty TELER_CHUNK_SIZE_MS strings to 400 ms."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return 400
        return value

    @field_validator("teler_chunk_size_ms")
    @classmethod
    def _validate_teler_chunk_multiple(cls, value: int) -> int:
        """Enforce FreJun requirement that chunk_size (20..2000 ms) is divisible by 20."""
        if value % 20 != 0:
            raise ValueError("TELER_CHUNK_SIZE_MS must be a multiple of 20.")
        return value

    @field_validator("teler_flow_token", "teler_outbound_flow_secret")
    @classmethod
    def _validate_high_entropy_flow_secret(cls, value: SecretStr | None, info) -> SecretStr | None:
        """Enforce high-entropy (>= 32 chars) on Teler flow credentials when configured."""
        if value is None:
            return None
        cleaned = value.get_secret_value().strip()
        if len(cleaned) < 32:
            raise ValueError(f"{info.field_name} must be at least 32 characters.")
        return SecretStr(cleaned)

    @field_validator("teler_api_base_url")
    @classmethod
    def _normalize_teler_api_base_url(cls, value: str) -> str:
        """Ensure TELER_API_BASE_URL is a clean http(s) URL without trailing slash."""
        cleaned = value.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("TELER_API_BASE_URL must start with https:// or http://.")
        return cleaned

    @field_validator("teler_public_base_url")
    @classmethod
    def _normalize_teler_base_url(cls, value: str | None) -> str | None:
        """Ensure TELER_PUBLIC_BASE_URL is a clean http(s) origin without trailing slash."""
        if value is None:
            return None
        cleaned = value.strip().rstrip("/")
        if not cleaned.startswith(("http://", "https://")):
            raise ValueError("TELER_PUBLIC_BASE_URL must start with https:// or http://.")
        return cleaned

    @model_validator(mode="after")
    def _resolve_teler_credentials(self) -> "Settings":
        """Use FREJUN_API_KEY as fallback source for TELER_API_KEY without duplicating secrets."""
        if self.teler_api_key is None and self.frejun_api_key is not None:
            self.teler_api_key = self.frejun_api_key
        return self

    @property
    def cors_origins_list(self) -> list[str]:
        """Return parsed list of allowed CORS origins."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def ice_server_urls(self) -> list[str]:
        """Return parsed list of STUN/TURN server URLs."""
        return [url.strip() for url in self.webrtc_ice_servers.split(",") if url.strip()]

    @property
    def resolved_llm_provider(self) -> str:
        """Return normalized active LLM provider identifier."""
        return (self.llm_provider or "sarvam").strip().lower()

    @property
    def has_llm_credentials(self) -> bool:
        """Return True if credentials exist for the configured LLM provider."""
        provider = self.resolved_llm_provider
        if provider == "sarvam":
            return bool(self.llm_api_key or self.sarvam_api_key)
        return bool(self.llm_api_key)

    @property
    def has_rusti_marketplace_integration(self) -> bool:
        """Return True if live Rusti marketplace base URL and service key are set."""
        return bool(self.rusti_marketplace_base_url and self.rusti_assistant_api_key)

    @property
    def has_calling_event_auth(self) -> bool:
        """Return True if incoming activity event receiver authentication is configured."""
        return bool(self.calling_event_api_key)

    @property
    def resolved_calling_event_hmac_secret(self) -> SecretStr | None:
        """Return HMAC signing key, defaulting to calling_event_api_key if separate secret unset."""
        return self.calling_event_hmac_secret or self.calling_event_api_key

    @property
    def resolved_teler_api_key(self) -> SecretStr | None:
        """Return TELER_API_KEY, falling back to FREJUN_API_KEY when set."""
        return self.teler_api_key or self.frejun_api_key

    @property
    def has_teler_telephony(self) -> bool:
        """Return True when required FreJun Teler sandbox settings are configured."""
        return bool(
            self.resolved_teler_api_key
            and self.teler_webhook_secret
            and (self.teler_outbound_flow_secret or self.teler_flow_token)
            and self.teler_from_number
            and self.teler_public_base_url
        )

    @property
    def has_admin_dashboard_auth(self) -> bool:
        """Return True when Admin Dashboard API authentication key is configured."""
        return bool(self.admin_dashboard_api_key)

    @property
    def auto_call_event_types_set(self) -> set[str]:
        """Return normalized set of eventType values eligible for automatic calling."""
        return {
            item.strip().lower()
            for item in self.auto_call_event_types.split(",")
            if item.strip()
        }


@lru_cache(maxsize=2)
def _load_settings(_env_mtime_ns: int | None) -> Settings:
    """Instantiate Settings cached by the current .env file modification time."""
    return Settings()


def get_settings() -> Settings:
    """Return application settings, automatically refreshing if backend/.env changes."""
    try:
        mtime_ns: int | None = ENV_FILE_PATH.stat().st_mtime_ns
    except OSError:
        mtime_ns = None
    return _load_settings(mtime_ns)
