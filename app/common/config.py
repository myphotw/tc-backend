from pathlib import Path
from secrets import compare_digest
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    VERSION: str = "1.0.0"

    POSTGRES_HOST: str
    POSTGRES_PORT: int
    POSTGRES_DB: str
    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    MASTER_KEY: str
    TC_BACKEND_AUTH_TOKEN: str | None = None
    KBL_APP_READ_TOKEN: SecretStr | None = None
    KBL_APP_DEVICE_TOKEN: SecretStr | None = None
    KBL_FCM_SERVICE_ACCOUNT_FILE: str | None = None
    KBL_GAME_WATCH_ENABLED: bool = False
    KBL_PUSH_DISPATCH_ENABLED: bool = False
    KBL_GAME_REMINDERS_ENABLED: bool = False
    KBL_GAME_MAX_OBSERVATION_GAP_SECONDS: int = Field(default=300, gt=0, le=3600)
    KBL_PUSH_EVENT_TTL_SECONDS: int = Field(default=600, gt=0, le=3600)
    KBL_PUSH_BATCH_SIZE: int = Field(default=50, ge=1, le=500)
    KBL_AUTOMATION_MODE: Literal["compare", "active"] = "compare"
    KBL_AUTOMATION_PREP_MINUTES: int = Field(default=65, ge=65, le=180)
    KBL_AUTOMATION_WATCH_SECONDS: int = Field(default=60, gt=0, le=300)
    KBL_AUTOMATION_IDLE_REFRESH_SECONDS: int = Field(default=21600, gt=0)
    KBL_AUTOMATION_NEAR_REFRESH_SECONDS: int = Field(default=900, gt=0)
    KBL_AUTOMATION_RECHECK_SECONDS: int = Field(default=60, gt=0, le=120)
    KBL_AUTOMATION_OUTBOX_IDLE_RECHECK_SECONDS: int = Field(default=300, gt=0)
    KBL_AUTOMATION_HORIZON_DAYS: int = Field(default=7, ge=2, le=14)

    PHOTO_PLATFORM_ROOT: str = "./PhotoPlatform"
    BOOKMANAGER_COVER_ROOT: Path = Path("./BookManagerData/covers")
    INCOMING_DIR: str | None = None
    ORIGINAL_DIR: str | None = None
    MOBILE_ORIGINAL_DIR: str | None = None
    PREVIEW_DIR: str | None = None
    THUMB_DIR: str | None = None
    EXPORT_DIR: str | None = None
    CACHE_DIR: str | None = None
    TEMP_DIR: str | None = None

    GOOGLE_API_KEY: str | None = None
    # Compatibility alias used by some docs / MemoryKeeper naming.
    GOOGLE_MAP_API_KEY: str | None = None
    GOOGLE_VISION_CREDENTIAL: str | None = None
    WEATHER_API_KEY: str | None = None
    ASTROMETRY_API_KEY: str | None = None
    BOOKMANAGER_NLK_ISBN_API_KEY: SecretStr | None = None
    BOOKMANAGER_DATA4LIBRARY_API_KEY: SecretStr | None = None
    API_CLIENT_TIMEOUT: int = 30
    API_CLIENT_RETRY_COUNT: int = 3

    VISION_MONTHLY_LIMIT: int = 900
    GEOCODING_MONTHLY_LIMIT: int = 100000
    WEATHER_MONTHLY_LIMIT: int = 100000
    PLATESOLVE_MONTHLY_LIMIT: int = 100000

    @model_validator(mode="after")
    def validate_kbl_app_read_auth(self) -> "Settings":
        app_token = self.KBL_APP_READ_TOKEN
        if app_token is None or not app_token.get_secret_value().strip():
            self.KBL_APP_READ_TOKEN = None
            return self
        # Fail at configuration load, without attaching settings input to a
        # Pydantic validation error. The common LAN bypass must not be active
        # while the app token is enabled.
        admin_token = self.TC_BACKEND_AUTH_TOKEN
        if not admin_token or not admin_token.strip():
            raise RuntimeError("KBL_APP_READ_TOKEN requires TC_BACKEND_AUTH_TOKEN")
        if compare_digest(app_token.get_secret_value().encode("utf-8"), admin_token.encode("utf-8")):
            raise RuntimeError("KBL_APP_READ_TOKEN must differ from TC_BACKEND_AUTH_TOKEN")
        return self

    @model_validator(mode="after")
    def validate_kbl_app_device_auth(self) -> "Settings":
        device_token = self.KBL_APP_DEVICE_TOKEN
        if device_token is None or not device_token.get_secret_value().strip():
            self.KBL_APP_DEVICE_TOKEN = None
            return self
        # Keep the common backend out of unauthenticated LAN mode when a KBL
        # device write token is enabled, just as for the KBL read token.
        admin_token = self.TC_BACKEND_AUTH_TOKEN
        if not admin_token or not admin_token.strip():
            raise RuntimeError("KBL_APP_DEVICE_TOKEN requires TC_BACKEND_AUTH_TOKEN")
        token = device_token.get_secret_value().encode("utf-8")
        if compare_digest(token, admin_token.encode("utf-8")):
            raise RuntimeError("KBL_APP_DEVICE_TOKEN must differ from TC_BACKEND_AUTH_TOKEN")
        read_token = self.KBL_APP_READ_TOKEN
        if read_token is not None and compare_digest(token, read_token.get_secret_value().encode("utf-8")):
            raise RuntimeError("KBL_APP_DEVICE_TOKEN must differ from KBL_APP_READ_TOKEN")
        return self

    @model_validator(mode="after")
    def resolve_storage_dirs(self) -> "Settings":
        """PHOTO_PLATFORM_ROOT 기준으로 Storage 하위 경로를 채운다."""
        if (
            self.TC_BACKEND_AUTH_TOKEN is not None
            and not self.TC_BACKEND_AUTH_TOKEN.strip()
        ):
            self.TC_BACKEND_AUTH_TOKEN = None
        if not self.GOOGLE_API_KEY and self.GOOGLE_MAP_API_KEY:
            self.GOOGLE_API_KEY = self.GOOGLE_MAP_API_KEY

        root = self.PHOTO_PLATFORM_ROOT.rstrip("/\\")
        defaults = {
            "INCOMING_DIR": f"{root}/incoming",
            "ORIGINAL_DIR": f"{root}/original",
            "MOBILE_ORIGINAL_DIR": f"{root}/mobile-original",
            "PREVIEW_DIR": f"{root}/preview",
            "THUMB_DIR": f"{root}/thumb",
            "EXPORT_DIR": f"{root}/export",
            "CACHE_DIR": f"{root}/cache",
            "TEMP_DIR": f"{root}/temp",
        }
        for field_name, default_value in defaults.items():
            current = getattr(self, field_name)
            if not current:
                setattr(self, field_name, default_value)
            else:
                setattr(
                    self,
                    field_name,
                    str(current).replace("${PHOTO_PLATFORM_ROOT}", root),
                )
        return self

    @property
    def photo_platform_root_path(self) -> Path:
        return Path(self.PHOTO_PLATFORM_ROOT)

    @property
    def incoming_dir_path(self) -> Path:
        return Path(self.INCOMING_DIR)

    @property
    def original_dir_path(self) -> Path:
        return Path(self.ORIGINAL_DIR)

    @property
    def mobile_original_dir_path(self) -> Path:
        return Path(self.MOBILE_ORIGINAL_DIR)

    @property
    def preview_dir_path(self) -> Path:
        return Path(self.PREVIEW_DIR)

    @property
    def thumb_dir_path(self) -> Path:
        return Path(self.THUMB_DIR)

    @property
    def export_dir_path(self) -> Path:
        return Path(self.EXPORT_DIR)

    @property
    def cache_dir_path(self) -> Path:
        return Path(self.CACHE_DIR)

    @property
    def temp_dir_path(self) -> Path:
        return Path(self.TEMP_DIR)


settings = Settings()
