from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TierLimits:
    tier: int
    can_disburse: bool
    max_single_transfer_minor: int
    max_daily_disbursement_minor: int
    max_monthly_disbursement_minor: int
    max_wallet_balance_minor: int


# All monetary limits are in integer minor units (e.g., kobo: 100 kobo = 1 NGN).
TIER_LIMITS: dict[int, TierLimits] = {
    0: TierLimits(
        tier=0,
        can_disburse=False,
        max_single_transfer_minor=0,
        max_daily_disbursement_minor=0,
        max_monthly_disbursement_minor=0,
        max_wallet_balance_minor=0,
    ),
    1: TierLimits(
        tier=1,
        can_disburse=True,
        max_single_transfer_minor=50_000_000,       # 500,000.00
        max_daily_disbursement_minor=100_000_000,   # 1,000,000.00
        max_monthly_disbursement_minor=500_000_000, # 5,000,000.00
        max_wallet_balance_minor=1_000_000_000,     # 10,000,000.00
    ),
    2: TierLimits(
        tier=2,
        can_disburse=True,
        max_single_transfer_minor=500_000_000,        # 5,000,000.00
        max_daily_disbursement_minor=1_000_000_000,   # 10,000,000.00
        max_monthly_disbursement_minor=5_000_000_000, # 50,000,000.00
        max_wallet_balance_minor=10_000_000_000,      # 100,000,000.00
    ),
}

MAX_DEFINED_TIER = max(TIER_LIMITS)


def get_tier_limits(kyc_tier: int) -> TierLimits:
    if kyc_tier <= 0:
        return TIER_LIMITS[0]
    if kyc_tier >= MAX_DEFINED_TIER:
        return TIER_LIMITS[MAX_DEFINED_TIER]
    return TIER_LIMITS[kyc_tier]
