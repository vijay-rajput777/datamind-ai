"""Application settings, loaded from environment variables / .env."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_SECRET = "change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"

    # Infrastructure
    database_url: str = "postgresql+asyncpg://datamind:datamind@localhost:5432/datamind"
    db_pool_size: int = Field(10, ge=1)
    redis_url: str = "redis://localhost:6379/0"

    # Auth
    jwt_secret: SecretStr
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_ttl_minutes: int = Field(60, ge=1, le=1440)
    password_min_length: int = Field(10, ge=8)
    max_api_keys_per_user: int = Field(20, ge=1)

    # Rate limiting (per principal, or per IP when anonymous)
    rate_limit_per_minute: int = Field(60, ge=1)
    login_attempts_per_15_min: int = Field(10, ge=1)
    rate_limit_fail_open: bool = True  # allow traffic if Redis is down

    # GraphQL limits
    graphql_max_depth: int = Field(10, ge=1)
    graphql_max_complexity: int = Field(2500, ge=1)
    graphql_max_page_size: int = Field(100, ge=1)
    graphql_introspection: bool = True
    graphql_ide: bool = False

    # Secrets at rest: comma-separated Fernet keys, newest first (older keys only decrypt).
    encryption_keys: SecretStr

    # External database connections
    allowed_db_ports: list[int] = [5432, 3306, 27017]
    db_host_allowlist: list[str] = []  # hostnames/IPs/CIDRs; if set, ONLY these are reachable
    db_host_denylist: list[str] = []
    allow_private_db_hosts: bool = False  # SSRF guard: permit loopback/private/link-local targets
    require_read_only_accounts: bool = True
    connect_timeout_seconds: int = Field(10, ge=1, le=60)
    query_timeout_seconds: int = Field(15, ge=1, le=300)
    remote_pool_size: int = Field(5, ge=1, le=20)
    max_connections_per_user: int = Field(20, ge=1)
    max_cached_connectors: int = Field(50, ge=1)
    connector_idle_seconds: int = Field(600, ge=30)
    schema_max_tables: int = Field(1000, ge=1)
    mongo_sample_size: int = Field(100, ge=1, le=1000)
    connection_ops_per_10_min: int = Field(20, ge=1)

    # Documents
    storage_dir: str = "./data/documents"  # controlled storage; mount a volume in production
    max_upload_mb: int = Field(25, ge=1, le=500)
    allowed_extensions: list[str] = ["pdf", "docx", "txt", "csv", "json"]
    document_retention_days: int = Field(0, ge=0)  # 0 = keep until deleted
    max_documents_per_user: int = Field(100, ge=1)
    uploads_per_hour: int = Field(30, ge=1)
    max_pdf_pages: int = Field(500, ge=1)
    max_extracted_chars: int = Field(5_000_000, ge=1000)
    csv_max_rows: int = Field(50_000, ge=1)
    extraction_timeout_seconds: int = Field(120, ge=5)
    chunk_size: int = Field(512, ge=64)  # tokens
    chunk_overlap: int = Field(64, ge=0)
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    embedding_dim: int = Field(384, ge=8)
    embedding_batch_size: int = Field(32, ge=1)
    vector_backend: Literal["pgvector", "memory"] = "pgvector"  # "memory" is for tests/dev only
    vector_table_name: str = "document_chunks"
    queue_backend: Literal["arq", "inline"] = "arq"  # "inline" runs jobs in-process (tests/dev)

    # LLM (Groq is the only provider)
    groq_api_key: SecretStr | None = None
    groq_model: str = "qwen/qwen3.8-27b"
    groq_api_base: str | None = None  # override for proxies / tests; default is Groq's own endpoint
    groq_timeout_seconds: float = Field(30, gt=0, le=300)  # per request
    groq_stream_idle_seconds: float = Field(20, gt=0, le=300)  # max silence between streamed chunks
    groq_max_retries: int = Field(3, ge=0, le=8)
    groq_backoff_base_seconds: float = Field(1.0, ge=0)
    groq_backoff_max_seconds: float = Field(20.0, ge=0)
    groq_max_concurrency: int = Field(4, ge=1, le=64)  # simultaneous calls per process
    groq_temperature: float = Field(0.0, ge=0, le=2)
    groq_max_tokens: int = Field(2048, ge=16)
    groq_structured_method: Literal["auto", "json_schema", "function_calling"] = "auto"
    schema_descriptions_enabled: bool = True  # sends table/column NAMES (never row data) to Groq
    schema_description_batch_tables: int = Field(30, ge=1, le=200)

    # Analysis (agent workflow)
    query_max_rows: int = Field(1000, ge=1, le=100_000)  # hard cap on rows fetched from an external DB
    analysis_rows_stored: int = Field(100, ge=0, le=10_000)  # rows kept in analysis history (0 = none)
    llm_rows_in_prompt: int = Field(20, ge=0, le=200)  # result rows shown to Groq to write the answer (0 = none)
    agent_max_sql_attempts: int = Field(3, ge=1, le=6)
    agent_max_tool_rounds: int = Field(4, ge=0, le=10)
    analysis_timeout_seconds: int = Field(120, ge=10, le=900)
    analyses_per_hour: int = Field(60, ge=1)
    max_concurrent_analyses: int = Field(3, ge=1)
    max_question_chars: int = Field(2000, ge=50, le=10_000)

    # RAG
    rag_top_k: int = Field(6, ge=1, le=50)
    rag_max_top_k: int = Field(20, ge=1, le=100)
    rag_fetch_multiplier: int = Field(3, ge=1, le=10)  # over-fetch, then dedupe and cut to top_k
    rag_passage_chars: int = Field(1500, ge=200, le=8000)
    rag_max_documents: int = Field(20, ge=1, le=200)  # documents one question may search
    document_searches_per_hour: int = Field(300, ge=1)

    # Guardrails
    guardrails_enabled: bool = True
    injection_action: Literal["block", "flag"] = "block"  # what to do with clear prompt-injection attempts
    pii_mode: Literal["mask", "off"] = "mask"  # mask PII in results, retrieved text, prompts and answers
    sensitive_columns: list[str] = [
        "password", "passwd", "pwd", "secret", "token", "api_key", "apikey", "private_key", "ssn", "social_security",
        "card_number", "cardnumber", "credit_card", "cvv", "cvc", "pin_code", "aadhaar", "aadhar", "passport",
    ]  # column/field names (substring match) that are never returned and never queried

    cors_origins: list[str] = []
    trust_proxy_headers: bool = False  # honour X-Forwarded-For for client IP

    @field_validator("jwt_secret")
    @classmethod
    def _secret_strong(cls, v: SecretStr) -> SecretStr:
        if len(v.get_secret_value()) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        return v

    @field_validator("encryption_keys")
    @classmethod
    def _keys_valid(cls, v: SecretStr) -> SecretStr:
        from cryptography.fernet import Fernet

        keys = [k.strip() for k in v.get_secret_value().split(",") if k.strip()]
        if not keys:
            raise ValueError("ENCRYPTION_KEYS must contain at least one key")
        for k in keys:
            try:
                Fernet(k.encode())
            except Exception:
                raise ValueError("ENCRYPTION_KEYS must be comma-separated Fernet keys") from None
        return v

    @model_validator(mode="after")
    def _production_checks(self) -> "Settings":
        if self.environment == "production":
            if _PLACEHOLDER_SECRET in self.jwt_secret.get_secret_value():
                raise ValueError("JWT_SECRET must not be the placeholder value in production")
            if self.allow_private_db_hosts:
                raise ValueError("ALLOW_PRIVATE_DB_HOSTS must be false in production")
            if self.graphql_ide:
                raise ValueError("GRAPHQL_IDE must be disabled in production")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
