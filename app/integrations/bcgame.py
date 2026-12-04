from __future__ import annotations

from dataclasses import dataclass

from app.core.config import get_settings

settings = get_settings()


@dataclass(frozen=True)
class BCGameAdapter:
    """Configuration boundary for BC.GAME Classic High Low (Zero Spread) routes."""

    product: str
    registration_url: str | None
    deposit_url: str | None
    spread_url: str | None

    @classmethod
    def from_settings(cls) -> 'BCGameAdapter':
        return cls(
            product=settings.default_product,
            registration_url=settings.bcgame_registration_url,
            deposit_url=settings.bcgame_deposit_url,
            spread_url=settings.bcgame_spread_url,
        )


bcgame_adapter = BCGameAdapter.from_settings()
