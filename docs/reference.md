# Client Reference

## Primary exports

| Symbol | Purpose |
| --- | --- |
| `SpicyClient` | Main synchronous HTTP client (`api_key`, `base_url`, timeouts, retries). |
| `SpicyAssets` | Namespace exposed at `client.assets` for persistent workspace assets. |
| `SpicyAssetCharacters` | Namespace exposed at `client.assets.characters`. |
| `output_assets(task)` | Extract generated media output records from a terminal task payload. |
| `output_text(task)` | Extract text outputs from a terminal task payload. |
| `output_transcript(task)` | Extract audio transcription outputs. |
| `output_embeddings(task)` | Extract embedding vectors. |
| `is_terminal(state)` | Return `True` for `succeeded`, `failed`, `canceled`, or `expired`. |
| `verify_webhook(...)` | Verify signed SpicyAPI webhook requests. |
| `compute_webhook_signature(...)` | Compute the expected HMAC signature for testing. |

## Exceptions

- `SpicyApiError`: non-2xx API responses with HTTP status, API business code, and `request_id`.
- `SpicyTimeoutError`: polling or request deadline exceeded.
- `SpicyUploadError`: multipart or presigned upload transfer failure.
- `SpicyWebhookError`: missing or invalid webhook signature or stale timestamp.
