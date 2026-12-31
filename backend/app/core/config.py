"""
Configuration Management
Loads settings from YAML files and environment variables
"""
import json
import yaml
import os
from pathlib import Path
from typing import Any, Dict
from functools import lru_cache
from urllib.parse import urlsplit, urlunsplit
from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.dotenv_compat import env_file_if_readable

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_ENV_FILE = _BACKEND_ROOT / ".env"


def _normalize_origin(url: str) -> str:
    """Return scheme://host[:port] for CORS comparisons."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url

    if not parsed.scheme or not parsed.hostname:
        return url

    hostname = parsed.hostname
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"

    netloc = hostname
    if parsed.port is not None:
        netloc = f"{hostname}:{parsed.port}"

    return urlunsplit((parsed.scheme, netloc, "", "", ""))


def _loopback_alias(origin: str) -> str | None:
    normalized = _normalize_origin(origin)
    try:
        parsed = urlsplit(normalized)
    except ValueError:
        return None

    hostname = parsed.hostname
    if hostname == "localhost":
        alias = "127.0.0.1"
    elif hostname == "127.0.0.1":
        alias = "localhost"
    else:
        return None

    netloc = alias if parsed.port is None else f"{alias}:{parsed.port}"
    return urlunsplit((parsed.scheme, netloc, "", "", ""))


class Settings(BaseSettings):
    """Application settings loaded from environment"""
    
    model_config = SettingsConfigDict(
        env_file=env_file_if_readable(_ENV_FILE),
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="allow"
    )
    
    environment: str = "development"
    debug: bool = True

    # API Settings
    api_prefix: str = "/api/v1"

    # Legal supplies the identifiers/text; enable only after the acceptance UI ships.
    legal_acceptance_required: bool = False
    legal_terms_version: str | None = Field(default=None, max_length=128)
    legal_privacy_version: str | None = Field(default=None, max_length=128)

    # CORS — populated from CORS_ORIGINS env var (comma-separated or a JSON
    # array). Falls back to FRONTEND_URL if CORS_ORIGINS is not set. The str
    # arm lets a comma-separated value reach _split_cors_origins: for a plain
    # list field pydantic-settings JSON-decodes first and refused to boot.
    cors_origins: list[str] | str = ["http://localhost:3000"]
    frontend_url: str = "http://localhost:3000"
    api_base_url: str = "http://localhost:8000"

    # Disabled until the partner application, signed events and approved catalog are ready.
    # Stays on while any license is in use: refunds and tier changes arrive through it.
    appsumo_enabled: bool = False
    # New activations only. Turning it off never touches a license already in use.
    appsumo_intake_enabled: bool = False
    appsumo_code_redemption_enabled: bool = False
    appsumo_product_id: int | None = Field(default=None, gt=0)
    appsumo_private_key: SecretStr | None = None
    appsumo_client_id: str | None = None
    appsumo_client_secret: SecretStr | None = None

    # Redis/Queue
    redis_url: str = "redis://localhost:6379"

    # Secrets Management
    master_key: str | None = None
    kms_provider: str = "local"
    jwt_secret: str | None = None
    secret_key: str | None = None
    # Enable only after administrators enrol and complete a fresh MFA login.
    platform_admin_mfa_required: bool = False
    # Dedicated write-only Alertmanager ingestion credential; not user/internal auth.
    alertmanager_ingest_token: SecretStr | None = None
    alertmanager_source_id: str = "platform-alertmanager"
    # Operational systemd notifications; presence does not certify delivery.
    talky_alert_webhook_url: SecretStr | None = None
    talky_alert_email_to: str | None = None
    # Empty until the operator verifies carrier source and assertion rewriting.
    inbound_caller_id_trusted_endpoints: str = Field(
        default="", validation_alias="TALKY_CALLER_ID_TRUSTED_ENDPOINTS"
    )
    # AH-Phase-C: previous signing key during graceful rotation.
    # When the operator rotates `JWT_SECRET`, the previous value is
    # moved into `JWT_SECRET_PREVIOUS` for one window of (access TTL
    # + refresh TTL = ~7 days). The verifier tries the current secret
    # first; on signature-only failure it retries with the previous so
    # tokens issued under the old key keep working until they expire.
    # New tokens are always signed with the current secret. Clear
    # `JWT_SECRET_PREVIOUS` after the rotation window completes.
    jwt_secret_previous: str | None = None
    
    # Provider API Keys (Centralized)
    deepgram_api_key: str | None = None
    groq_api_key: str | None = None
    google_tts_api_key: str | None = None
    cartesia_api_key: str | None = None
    elevenlabs_api_key: str | None = None
    
    # Telephony
    vonage_application_id: str | None = None
    vonage_private_key_path: str | None = None
    vonage_from_number: str | None = None
    
    # Database (Migration from os.getenv)
    database_url: str | None = None

    # Email Service (Microsoft 365 SMTP via GoDaddy)
    brand_name: str = "Talk-Lee"
    from_email: str | None = None  # Production requires an owned talkleeai.com address.
    email_user: str | None = None  # noreply@talkleeai.com
    email_pass: str | None = None  # App Password or M365 password
    # The mail server the account mailbox lives on, e.g. smtp.gmail.com for
    # Google Workspace. Unset means Microsoft 365 (smtp.office365.com).
    email_smtp_host: str | None = None

    # JWT Configuration
    jwt_expiry_hours: int = 24  # Default 24-hour token expiry
    auth_short_lived_tokens_required: bool = False  # Opt-in 15-minute body/JWT cutover.
    jwt_algorithm: str = "HS256"  # HMAC SHA-256 (OWASP recommended)
    jwt_issuer: str | None = None  # Optional issuer claim (iss)
    jwt_audience: str | None = None  # Optional audience claim (aud)
    jwt_leeway_seconds: int = 60  # Clock skew tolerance (60 seconds)

    @field_validator("environment", mode="before")
    @classmethod
    def _normalize_environment(cls, value: Any) -> Any:
        # Read one way everywhere (QA F2-15): " Production " is production.
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("jwt_secret", "secret_key", "jwt_secret_previous", mode="before")
    @classmethod
    def _normalize_secret_fields(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        if not cleaned:
            return None
        if cleaned.lower() in {"null", "none", "undefined"}:
            return None
        return cleaned

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_cors_origins(cls, value: Any) -> Any:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                return json.loads(text)
            return [part.strip() for part in text.split(",") if part.strip()]
        return value

    @property
    def allowed_origins(self) -> list[str]:
        """
        Compute the final list of allowed CORS origins.

        Priority:
        1. CORS_ORIGINS env var (comma-separated) if explicitly set
        2. FRONTEND_URL as a single-origin fallback
        """
        # If cors_origins was explicitly set via env and isn't the default
        if self.cors_origins and self.cors_origins != ["http://localhost:3000"]:
            return self._expand_local_aliases(self.cors_origins)
        # Always include the frontend URL
        origins = self._expand_local_aliases([self.frontend_url])
        api_origin = _normalize_origin(self.api_base_url) if self.api_base_url else None
        if api_origin and api_origin not in origins:
            origins.append(api_origin)
        return origins

    @staticmethod
    def _expand_local_aliases(origins: list[str]) -> list[str]:
        expanded: list[str] = []
        seen: set[str] = set()

        for origin in origins:
            normalized = _normalize_origin(origin)
            if normalized not in seen:
                seen.add(normalized)
                expanded.append(normalized)

            alias = _loopback_alias(normalized)
            if alias and alias not in seen:
                seen.add(alias)
                expanded.append(alias)

        return expanded

    @property
    def effective_jwt_secret(self) -> str | None:
        """
        Primary JWT signing secret.

        Resolution order:
        1. JWT_SECRET
        2. SECRET_KEY (legacy fallback)
        """
        return self.jwt_secret or self.secret_key

    @property
    def effective_jwt_secret_previous(self) -> str | None:
        """
        Previous JWT signing secret used only during graceful rotation.
        Returns None when no rotation is in progress (steady state).
        Verifier-only — `encode_access_token` always signs with
        `effective_jwt_secret`.
        """
        return self.jwt_secret_previous


@lru_cache
def get_settings() -> Settings:
    """Shared cached settings instance."""
    return Settings()


class ConfigManager:
    """Manages loading and merging configuration from multiple sources"""
    
    def __init__(self, env: str = "development"):
        self.env = env
        self.config_dir = Path(__file__).parent.parent.parent / "config"
        self._config: Dict[str, Any] = {}
        self._load_config()
    
    def _load_config(self) -> None:
        """Load configuration files in order of precedence"""
        # Load default config if exists
        default_path = self.config_dir / "default.yaml"
        if default_path.exists():
            self._config = self._load_yaml(default_path)
        
        # Load environment-specific config
        env_path = self.config_dir / f"{self.env}.yaml"
        if env_path.exists():
            env_config = self._load_yaml(env_path)
            self._deep_merge(self._config, env_config)
        
        # Load provider config
        providers_path = self.config_dir / "providers.yaml"
        if providers_path.exists():
            providers_config = self._load_yaml(providers_path)
            self._deep_merge(self._config, providers_config)
        
        # Substitute environment variables
        self._substitute_env_vars(self._config)
    
    def _load_yaml(self, path: Path) -> Dict:
        """Load YAML file"""
        with open(path, 'r') as f:
            return yaml.safe_load(f) or {}
    
    def _substitute_env_vars(self, config: Dict) -> None:
        """Replace ${VAR_NAME} with environment variable values"""
        for key, value in config.items():
            if isinstance(value, dict):
                self._substitute_env_vars(value)
            elif isinstance(value, str) and value.startswith("${") and value.endswith("}"):
                env_var = value[2:-1]
                config[key] = os.getenv(env_var, value)
    
    def _deep_merge(self, base: Dict, override: Dict) -> None:
        """Recursively merge override into base"""
        for key, value in override.items():
            if key in base and isinstance(base[key], dict) and isinstance(value, dict):
                self._deep_merge(base[key], value)
            else:
                base[key] = value
    
    def get(self, key_path: str, default: Any = None) -> Any:
        """
        Get configuration value using dot notation
        Example: config.get("providers.stt.active") -> "deepgram"
        """
        keys = key_path.split('.')
        value = self._config
        
        for key in keys:
            if isinstance(value, dict) and key in value:
                value = value[key]
            else:
                return default
        
        return value
    
    def get_provider_config(self, provider_type: str) -> Dict:
        """Get active provider configuration"""
        active = self.get(f"providers.{provider_type}.active")
        if not active:
            raise ValueError(f"No active {provider_type} provider configured")
        
        config = self.get(f"providers.{provider_type}.{active}", {})
        return config
    
    def get_websocket_config(self) -> Dict:
        """Get WebSocket configuration with defaults"""
        return self.get("websocket", {
            "max_connections": 1000,
            "connection_timeout_seconds": 300,
            "heartbeat_interval_seconds": 30,
            "heartbeat_timeout_seconds": 5,
            "max_message_size_bytes": 65536,
            "audio_chunk_size_ms": 80,
            "audio_buffer_size": 100,
            "transcript_buffer_size": 50,
            "enable_latency_tracking": True,
            "latency_warning_threshold_ms": 500,
            "latency_error_threshold_ms": 1000,
            "use_binary_audio": True,
            "use_json_audio": False,
        })
