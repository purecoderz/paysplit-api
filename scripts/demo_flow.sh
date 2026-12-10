#!/usr/bin/env bash
# End-to-end PaySplit API demo script (curl + jq).
# Usage:
#   BASE_URL=https://your-service.onrender.com \
#   USER_EMAIL=you@example.com \
#   ADMIN_EMAIL=admin@yourdomain.com \
#   ADMIN_PASSWORD='...' \
#   SELFIE_PATH=/path/to/selfie.jpg \
#   bash scripts/demo_flow.sh

set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
USER_EMAIL="${USER_EMAIL:-demo.user@example.com}"
USER_PASSWORD="${USER_PASSWORD:-DemoPass123!}"
ADMIN_EMAIL="${ADMIN_EMAIL:-admin@yourdomain.com}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:?Set ADMIN_PASSWORD}"
SELFIE_PATH="${SELFIE_PATH:?Set SELFIE_PATH to a JPEG or PNG file}"
PAYIN_KEY="${PAYIN_KEY:-demo-payin-$(date +%s)}"

echo "==> 0. Health check"
curl -fsS "${BASE_URL}/health" | jq .

echo "==> 1. Register customer (${USER_EMAIL})"
USER_ID=$(curl -fsS -X POST "${BASE_URL}/api/v1/auth/register" \
  -H "Content-Type: application/json" \
  -d "{\"first_name\":\"Ada\",\"last_name\":\"Lovelace\",\"email\":\"${USER_EMAIL}\",\"password\":\"${USER_PASSWORD}\",\"confirm_password\":\"${USER_PASSWORD}\"}" \
  | jq -r '.user.id')
echo "Registered user_id=${USER_ID}"

read -rp "Enter the 6-digit email verification OTP sent to ${USER_EMAIL}: " OTP_CODE

echo "==> 2. Verify email"
curl -fsS -X POST "${BASE_URL}/api/v1/auth/verify-email" \
  -H "Content-Type: application/json" \
  -d "{\"email\":\"${USER_EMAIL}\",\"code\":\"${OTP_CODE}\"}" | jq .

echo "==> 3. Login customer"
ACCESS_TOKEN=$(curl -fsS -X POST "${BASE_URL}/api/v1/auth/login" \
  -H "Content-Type: application/json" \
  -d "{\"email\":\"${USER_EMAIL}\",\"password\":\"${USER_PASSWORD}\"}" \
  | jq -r '.access_token')

echo "==> 4. Complete profile & salary day"
curl -fsS -X PUT "${BASE_URL}/api/v1/users/me/profile" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"country":"NG","phone_number":"08012345678"}' | jq .

curl -fsS -X PUT "${BASE_URL}/api/v1/users/me/salary-day" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"expected_salary_day":25}' | jq .

echo "==> 5. KYC Identity (BVN) + Selfie Liveness"
curl -fsS -X POST "${BASE_URL}/api/v1/kyc/identity" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"id_type":"bvn","id_number":"22222222222"}' | jq .

curl -fsS -X POST "${BASE_URL}/api/v1/kyc/liveness" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -F "selfie=@${SELFIE_PATH}" | jq .

echo "==> 6. Provision dedicated salary account"
curl -fsS -X POST "${BASE_URL}/api/v1/salary-account/provision" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" | jq .

echo "==> 7. Create Wallet, Beneficiary & Active Split Rules"
WALLET_ID=$(curl -fsS -X POST "${BASE_URL}/api/v1/wallets" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"name":"Emergency Fund","category":"emergency","target_minor":50000000}' \
  | jq -r '.id')

BENEFICIARY_ID=$(curl -fsS -X POST "${BASE_URL}/api/v1/beneficiaries" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"name":"Mum","category":"family","bank_name":"Guaranty Trust Bank","bank_code":"058","account_number":"0123456789","narration":"Monthly support"}' \
  | jq -r '.id')

WALLET_RULE_ID=$(curl -fsS -X POST "${BASE_URL}/api/v1/split-rules" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d "{\"name\":\"Emergency 30%\",\"wallet_id\":\"${WALLET_ID}\",\"method\":\"percentage\",\"percentage_bps\":3000,\"priority\":1}" \
  | jq -r '.id')
curl -fsS -X POST "${BASE_URL}/api/v1/split-rules/${WALLET_RULE_ID}/activate" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" | jq .

BEN_RULE_ID=$(curl -fsS -X POST "${BASE_URL}/api/v1/split-rules" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  -d "{\"name\":\"Family Support\",\"beneficiary_id\":\"${BENEFICIARY_ID}\",\"method\":\"fixed\",\"fixed_amount_minor\":2000000,\"priority\":2}" \
  | jq -r '.id')
curl -fsS -X POST "${BASE_URL}/api/v1/split-rules/${BEN_RULE_ID}/activate" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" | jq .

echo "==> 8. Admin Login & Test Pay-In (NGN 100,000.00 -> Signed Webhook -> Auto-Split)"
ADMIN_TOKEN=$(curl -fsS -X POST "${BASE_URL}/api/v1/admin/auth/login" \
  -H "Content-Type: application/json" \
  -d "{\"email\":\"${ADMIN_EMAIL}\",\"password\":\"${ADMIN_PASSWORD}\"}" \
  | jq -r '.access_token')

curl -fsS -X POST "${BASE_URL}/api/v1/admin/pay-ins" \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: ${PAYIN_KEY}" \
  -d "{\"user_id\":\"${USER_ID}\",\"amount_minor\":10000000,\"currency\":\"NGN\",\"narration\":\"December Salary\"}" | jq .

echo "==> 9. Dashboard, History, Receipt (PDF) & Statements (CSV + PDF)"
curl -fsS "${BASE_URL}/api/v1/dashboard" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" | jq .

TX_ID=$(curl -fsS "${BASE_URL}/api/v1/transactions" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" \
  | jq -r '.items[] | select(.status=="completed" or .status=="success") | .id' | head -n 1)

if [ -n "${TX_ID}" ]; then
  curl -fsS "${BASE_URL}/api/v1/transactions/${TX_ID}/receipt?format=pdf" \
    -H "Authorization: Bearer ${ACCESS_TOKEN}" -o /tmp/paysplit_receipt.pdf
  echo "Saved /tmp/paysplit_receipt.pdf"
fi

curl -fsS "${BASE_URL}/api/v1/statements?format=csv" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" -o /tmp/paysplit_statement.csv
curl -fsS "${BASE_URL}/api/v1/statements?format=pdf" \
  -H "Authorization: Bearer ${ACCESS_TOKEN}" -o /tmp/paysplit_statement.pdf
echo "Saved /tmp/paysplit_statement.csv and /tmp/paysplit_statement.pdf"
echo "==> Demo flow complete!"
