"""Policy service settings (``TIDAL_`` prefix), extending shared tunables."""

from __future__ import annotations

from pydantic import Field

from tidal.config import TidalSettings


class PolicySettings(TidalSettings):
    policy_service_port: int = Field(default=8010, gt=0, lt=65536)
    policy_bundle_path: str = ""
    policy_service_token: str = Field(default="", repr=False)