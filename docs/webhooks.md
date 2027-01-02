# Webhook Verification

`verify_webhook` is a module-level function, so a webhook endpoint can verify requests in constant
time without constructing a `SpicyClient`:

```python
import os
from spicyapi import SpicyWebhookError, verify_webhook

def handle_webhook(raw_body: bytes, headers: dict[str, str]) -> dict:
    try:
        return verify_webhook(
            raw_body=raw_body,
            signature=headers["X-Webhook-Signature"],
            timestamp=headers["X-Webhook-Timestamp"],
            payload_version=headers["X-Webhook-Payload-Version"],
            secret=os.environ["SPICY_WEBHOOK_SECRET"],
        )
    except SpicyWebhookError as exc:
        raise PermissionError(f"Invalid webhook signature: {exc}") from exc
```

Always pass the exact raw request bytes before JSON decoding. Re-serializing parsed JSON changes
the byte stream and invalidates the HMAC check.

A delivery carries the whole task record, including its input and output, so it can be several MiB.
`verify_webhook` accepts up to 8 MiB by default (`max_body_bytes` changes that). Set the body limit of
your web server or framework at least as high: a delivery that is too large once is too large on every
redelivery.
