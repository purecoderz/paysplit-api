from app.adapters.kyc_dojah import DojahVerificationProvider
from app.ports.verification import VerificationProvider


class UnsupportedKycRegionError(Exception):
    pass


def get_verification_provider(country: str) -> VerificationProvider:
    code = country.strip().upper()
    if code == "NG":
        return DojahVerificationProvider()
    raise UnsupportedKycRegionError(
        f"No KYC verification provider is configured for country '{code}'."
    )
