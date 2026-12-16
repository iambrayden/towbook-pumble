from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Process-level settings. Operational settings live in the database and are edited in the dashboard."""

    model_config = SettingsConfigDict(env_prefix="RIDGELINE_", env_file=None, extra="ignore")

    data_dir: Path = Path("/var/lib/ridgeline-dispatch")
    database_url: str = ""
    secret_key_file: Path | None = None
    update_dir: Path = Path("/var/lib/ridgeline-update")
    bind_host: str = "127.0.0.1"
    bind_port: int = 8080
    timezone: str = "America/Chicago"
    cookie_secure: bool = False
    log_level: str = "INFO"
    start_workers: bool = True
    bootstrap_admin_user: str = ""
    bootstrap_admin_password: str = ""

    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{self.data_dir / 'ridgeline.db'}"

    def resolved_key_file(self) -> Path:
        return self.secret_key_file or (self.data_dir / "secret.key")


@lru_cache
def get_settings() -> Settings:
    return Settings()
