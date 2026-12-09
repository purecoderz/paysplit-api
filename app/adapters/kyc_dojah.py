import math
from typing import Any

import httpx2

from app.core.config import settings
from app.models.kyc_verification import KycIdType, KycStageStatus
from app.ports.verification import (
    IdentityVerificationResult,
    LivenessVerificationResult,
    VerificationProviderError,
)


def normalize_liveness_score(raw_score: Any) -> int | None:
    if raw_score is None or isinstance(raw_score, bool):
        return None
    try:
        val = float(raw_score)
    except (TypeError, ValueError):
        return None
    if math.isnan(val) or math.isinf(val):
        return None
    return max(0, min(100, round(val)))


def _extract_name(field_val: Any) -> str | None:
    if isinstance(field_val, str):
        cleaned = field_val.strip()
        return cleaned[:100] if cleaned else None
    if isinstance(field_val, dict) and isinstance(field_val.get("value"), str):
        cleaned = field_val["value"].strip()
        return cleaned[:100] if cleaned else None
    return None


def _strip_data_uri_prefix(image_b64: str) -> str:
    cleaned = image_b64.strip()
    if cleaned.startswith("data:") and "," in cleaned:
        return cleaned.split(",", 1)[1].strip()
    return cleaned


class DojahVerificationProvider:
    provider_name = "dojah"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        app_id: str | None = None,
        secret_key: str | None = None,
        timeout: float = 15.0,
        client: httpx2.Client | None = None,
    ) -> None:
        self._base_url = (
            settings.DOJAH_BASE_URL if base_url is None else base_url
        ).rstrip("/")
        self._app_id = settings.DOJAH_APP_ID if app_id is None else app_id
        self._secret_key = (
            settings.DOJAH_SECRET_KEY if secret_key is None else secret_key
        )
        self._timeout = timeout
        self._client = client

    def _auth_headers(self) -> dict[str, str]:
        if not self._app_id or not self._secret_key:
            raise VerificationProviderError(
                "Dojah credentials (DOJAH_APP_ID / DOJAH_SECRET_KEY) are not configured.",
                retryable=False,
            )
        # Dojah expects the raw secret key in Authorization (no 'Bearer ' prefix).
        return {
            "AppId": self._app_id,
            "Authorization": self._secret_key,
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx2.Response:
        headers = self._auth_headers()
        url = f"{self._base_url}{path}"
        try:
            if self._client is not None:
                return self._client.request(
                    method, url, headers=headers, params=params, json=json_body
                )
            with httpx2.Client(timeout=self._timeout) as client:
                return client.request(
                    method, url, headers=headers, params=params, json=json_body
                )
        except httpx2.HTTPError as exc:
            raise VerificationProviderError(
                "KYC provider network or timeout error.", retryable=True
            ) from exc

    def verify_identity(
        self,
        *,
        id_type: KycIdType,
        id_number: str,
        first_name: str,
        last_name: str,
    ) -> IdentityVerificationResult:
        if id_type == KycIdType.BVN:
            path, param_key = "/api/v1/kyc/bvn", "bvn"
        elif id_type == KycIdType.NIN:
            path, param_key = "/api/v1/kyc/nin", "nin"
        else:
            raise VerificationProviderError(
                f"Dojah adapter does not support id_type '{id_type}'.",
                retryable=False,
            )

        response = self._request("GET", path, params={param_key: id_number})

        if response.status_code in {400, 404, 422}:
            return IdentityVerificationResult(
                provider=self.provider_name,
                status=KycStageStatus.REJECTED,
                rejection_reason=f"No valid {id_type.value.upper()} record found for the submitted number.",
            )

        if response.status_code in {424, 429} or response.status_code >= 500:
            raise VerificationProviderError(
                f"KYC provider temporary failure ({response.status_code}).",
                retryable=True,
            )

        if not (200 <= response.status_code < 300):
            raise VerificationProviderError(
                f"KYC provider error ({response.status_code}).",
                retryable=False,
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise VerificationProviderError(
                "Invalid JSON response from KYC provider.", retryable=True
            ) from exc

        entity = body.get("entity") if isinstance(body, dict) else None
        if not isinstance(entity, dict) or not entity:
            return IdentityVerificationResult(
                provider=self.provider_name,
                status=KycStageStatus.REJECTED,
                rejection_reason=f"Could not verify {id_type.value.upper()} record.",
            )

        provider_ref = (
            str(body["reference"])[:128]
            if isinstance(body.get("reference"), (str, int))
            else None
        )
        return IdentityVerificationResult(
            provider=self.provider_name,
            status=KycStageStatus.APPROVED,
            first_name=_extract_name(entity.get("first_name")),
            last_name=_extract_name(entity.get("last_name")),
            provider_reference=provider_ref,
        )

    def verify_liveness(
        self,
        *,
        selfie_base64: str,
    ) -> LivenessVerificationResult:
        raw_image = _strip_data_uri_prefix(selfie_base64)
        response = self._request(
            "POST", "/api/v1/ml/liveness", json_body={"image": raw_image}
        )

        if response.status_code in {400, 422}:
            return LivenessVerificationResult(
                provider=self.provider_name,
                status=KycStageStatus.REJECTED,
                rejection_reason="Could not detect a clear face in the selfie image.",
            )

        if response.status_code in {424, 429} or response.status_code >= 500:
            raise VerificationProviderError(
                f"KYC liveness provider temporary failure ({response.status_code}).",
                retryable=True,
            )

        if not (200 <= response.status_code < 300):
            raise VerificationProviderError(
                f"KYC liveness provider error ({response.status_code}).",
                retryable=False,
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise VerificationProviderError(
                "Invalid JSON response from KYC liveness provider.", retryable=True
            ) from exc

        entity = body.get("entity") if isinstance(body, dict) else None
        liveness = entity.get("liveness") if isinstance(entity, dict) else None
        if not isinstance(liveness, dict):
            return LivenessVerificationResult(
                provider=self.provider_name,
                status=KycStageStatus.REJECTED,
                rejection_reason="Liveness verification did not return a valid result.",
            )

        passed = bool(liveness.get("liveness_check"))
        score = normalize_liveness_score(liveness.get("liveness_probability"))
        provider_ref = (
            str(body["reference"])[:128]
            if isinstance(body.get("reference"), (str, int))
            else None
        )

        if passed:
            return LivenessVerificationResult(
                provider=self.provider_name,
                status=KycStageStatus.APPROVED,
                liveness_score=score,
                provider_reference=provider_ref,
            )

        return LivenessVerificationResult(
            provider=self.provider_name,
            status=KycStageStatus.REJECTED,
            liveness_score=score,
            provider_reference=provider_ref,
            rejection_reason="Liveness check did not pass. Ensure good lighting and retry.",
        )
