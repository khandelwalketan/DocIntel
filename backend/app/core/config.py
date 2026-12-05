from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_JWT_SECRET = "change-me-in-any-non-local-environment"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "local"
    database_url: str = "postgresql+asyncpg://docintel:docintel@localhost:5432/docintel"
    jwt_secret: str = DEFAULT_JWT_SECRET
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 60
    max_upload_bytes: int = 25 * 1024 * 1024

    # Object storage: "local" (filesystem, used by tests) or "s3" (MinIO locally, R2/S3 later)
    storage_backend: str = "local"
    storage_dir: str = "./.data/storage"
    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_bucket: str = "docintel-documents"

    # Celery / Redis
    redis_url: str = "redis://localhost:6379/0"

    # Ingestion job policy
    ingestion_max_attempts: int = 5
    ingestion_retry_base_seconds: float = 5.0
    ingestion_retry_cap_seconds: float = 300.0
    ingestion_lease_seconds: int = 900  # a worker that stops heartbeating loses its job after this
    ingestion_dispatch_grace_seconds: int = 30  # reaper: re-dispatch jobs never sent to Celery
    ingestion_redispatch_after_seconds: int = 300  # reaper: re-send jobs sitting queued too long


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if s.app_env != "local" and s.jwt_secret == DEFAULT_JWT_SECRET:
        raise RuntimeError("JWT_SECRET must be set outside the local environment")
    return s
