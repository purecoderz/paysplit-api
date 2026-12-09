"""Local helper to send a signed Paystack DVA pay-in webhook to the running API.

Usage:
    .venv/bin/python -m app.scripts.simulate_payin_webhook --account-number 9970276892
    .venv/bin/python -m app.scripts.simulate_payin_webhook --account-number 9970276892 --amount-minor 60000000 --reference REF_002 --event-id 900002
"""

import argparse
import hashlib
import hmac
import json
import os
import sys
import urllib.error
import urllib.request

from dotenv import load_dotenv


def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Send a signed Paystack DVA charge.success webhook to the local API."
    )
    parser.add_argument(
        "--account-number",
        required=True,
        help="Provisioned 10-digit salary account number.",
    )
    parser.add_argument(
        "--amount-minor",
        type=int,
        default=50_000_000,
        help="Pay-in amount in kobo (default: 50000000 = NGN 500,000).",
    )
    parser.add_argument(
        "--reference",
        default="MANUAL_TEST_REF_001",
        help="Provider reference (default: MANUAL_TEST_REF_001).",
    )
    parser.add_argument(
        "--event-id",
        type=int,
        default=900001,
        help="Paystack data.id used to derive provider_event_id (default: 900001).",
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8000/api/v1/webhooks/payments/paystack",
        help="Webhook endpoint URL.",
    )
    args = parser.parse_args()

    secret = os.getenv("PAYSTACK_WEBHOOK_SECRET") or os.getenv("PAYSTACK_SECRET_KEY")
    if not secret:
        print(
            "Error: PAYSTACK_SECRET_KEY (or PAYSTACK_WEBHOOK_SECRET) is not set in .env",
            file=sys.stderr,
        )
        return 1

    body = json.dumps(
        {
            "event": "charge.success",
            "data": {
                "id": args.event_id,
                "status": "success",
                "reference": args.reference,
                "amount": args.amount_minor,
                "fees": 0,
                "currency": "NGN",
                "channel": "dedicated_nuban",
                "authorization": {
                    "channel": "dedicated_nuban",
                    "receiver_bank_account_number": args.account_number,
                },
            },
        }
    ).encode("utf-8")

    signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()
    req = urllib.request.Request(
        args.url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-paystack-signature": signature,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req) as resp:
            print(resp.status, resp.read().decode("utf-8"))
            return 0
    except urllib.error.HTTPError as exc:
        print(exc.code, exc.read().decode("utf-8"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
