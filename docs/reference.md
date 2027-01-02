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
  - `SpicyBillingError`: `402`, the balance or a spending limit does not cover the request.
  - `SpicyPermissionError`: `403`, the key, account, address or region may not make the call.
- `SpicyTimeoutError`: polling or request deadline exceeded.
- `SpicyUploadError`: multipart or presigned upload transfer failure.
- `SpicyWebhookError`: missing or invalid webhook signature or stale timestamp.

`SpicyApiError` and `SpicyTimeoutError` carry `task_id`, `idempotency_key` and `outcome_unknown` when
they come from `create_task`, `retry_task` or `wait_for_terminal`. A `KeyboardInterrupt`, or any other
exception that ends one of those calls, gets the same three attributes. See
[Recover without paying twice](../README.md#recover-without-paying-twice).

The client is synchronous. When you run it in a worker thread, for example with `asyncio.to_thread`,
a cancellation reaches your coroutine and not the call in the thread, so create the idempotency key
outside that call and keep it there.
