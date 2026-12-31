from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

# Always load backend/.env regardless of process cwd (e.g. repo root via run.sh)
_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_ENV_FILE = _BACKEND_ROOT / ".env"
DEFAULT_MAX_PRICE_USD = "0.03"


def env_file_path() -> Path:
    return _ENV_FILE


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE) if _ENV_FILE.is_file() else None,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            dotenv_settings,
            env_settings,
            file_secret_settings,
        )

    app_name: str = "SvgBot"
    debug: bool = False
    cors_origins: str = (
        "http://localhost:5173,http://127.0.0.1:5173,"
        "http://localhost:4173,http://127.0.0.1:4173"
    )

    max_upload_bytes: int = 20 * 1024 * 1024
    # Hard ceiling before decode (all kinds). Prevents OOM on absurd dimensions.
    max_image_dimension_absolute: int = 8192
    # Per-kind processing caps (longest edge). Photos are rejected above their cap;
    # logos and illustrations are downscaled to their cap.
    max_image_dimension_logo: int = 4096
    max_image_dimension_illustration: int = 3072
    max_image_dimension_photo: int = 1536
    # Used by supersample smoothing to cap internal raster size.
    max_image_dimension: int = 3072

    dino_score_threshold: float = 0.35
    job_ttl_seconds: int = 3600

    # Multi-pass CV ensemble + residual refinement (set max_passes=0 to skip)
    auto_use_ensemble: bool = True
    refine_max_passes: int = 20
    refine_min_delta: float = 0.0005
    refine_residual_threshold: int = 12
    refine_min_mask_ratio: float = 0.0005

    # Smooth-curve VTracer pipeline: palette discovery + AA de-fringing + smooth grid
    vtracer_smooth_enabled: bool = True
    vtracer_smooth_palette_size: int = 6
    vtracer_smooth_bilateral: bool = True

    # Geometric smoothing post-process pass (Phase 5). Hybrid B-then-A strategy:
    # supersample-retrace first, Schneider Bezier refit as fallback.
    path_smoothing_enabled: bool = True
    path_smoothing_max_delta: float = 0.01
    path_smoothing_max_delta_logo: float = 0.015
    path_smoothing_supersample_scale: int = 8
    path_smoothing_blur_sigma: float = 2.0
    path_smoothing_chaikin_iterations: int = 3
    path_smoothing_corner_angle_deg: float = 75.0
    path_smoothing_corner_retention_threshold: float = 0.8
    path_smoothing_rdp_tolerance_logo: float = 1.5
    path_smoothing_rdp_tolerance_illustration: float = 0.6

    # Payments ($0.01 base, $0.02 Complex, $0.03 Ultra by default)
    payments_enabled: bool = False
    price_per_conversion_usd: str = "0.01"

    # MPP (Tempo charge intent via pympp)
    mpp_secret_key: str = ""
    mpp_tempo_recipient: str = ""
    mpp_tempo_currency: str = ""
    mpp_tempo_chain_id: int = 4217  # 4217 = Tempo mainnet, 42431 = Moderato testnet
    mpp_tempo_rpc_url: str = ""
    mpp_realm: str = ""

    # x402 (EVM USDC exact scheme)
    x402_enabled: bool = False
    x402_evm_address: str = ""
    x402_facilitator_url: str = "https://x402.org/facilitator"
    x402_facilitator_api_key: str = ""
    x402_cdp_api_key_id: str = ""
    x402_cdp_api_key_secret: str = ""
    x402_network: str = "eip155:84532"
    x402_sync_facilitator_on_start: bool = True
    # Dynamic complexity pricing scales base price up for both x402 and MPP
    x402_dynamic_pricing: bool = True
    x402_max_price_usd: str = DEFAULT_MAX_PRICE_USD

    # AWS Marketplace Agentic Commerce (x402 fiat, independent of EVM)
    aws_billing_enabled: bool = False
    aws_billing_product_id: str = ""
    aws_billing_endpoint: str = ""
    aws_billing_key_id: str = ""
    aws_billing_private_key: SecretStr = SecretStr("")
    aws_billing_redis_url: SecretStr = SecretStr("")

    # Optional rate-limited free tier for browser users on the official web UI
    # (strictly off by default so PAYMENTS_ENABLED=true fails closed everywhere)
    payments_free_web_ui: bool = False
    web_ui_allowed_origins: str = ""
    web_ui_free_rate_limit_per_hour: int = 3

    # Dedicated worker pool (keeps vectorization off the main FastAPI event loop)
    # 0 = auto: min(4, max(1, cpu_count - 1)) so at least 1 core stays free for HTTP I/O
    worker_max_workers: int = 0
    worker_max_queue_size: int = 64
    worker_execution_mode: Literal["process", "thread"] = "process"
    worker_process_start_method: Literal["spawn", "fork", "forkserver"] = "spawn"

    data_dir: str = "./data/jobs"


@lru_cache
def get_settings() -> Settings:
    return Settings()


QualityTier = Literal["standard", "high"]
EngineChoice = Literal["auto", "vtracer", "vtracer_smooth", "vtracer_mono"]
