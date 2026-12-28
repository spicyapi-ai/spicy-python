# SpicyAPI Python SDK

`spicyapi` is the official zero-dependency Python 3.11+ client for [SpicyAPI](https://spicyapi.ai) —
a unified AI API serving 200+ image, video, audio, and chat models with transparent pay-as-you-go USD pricing.

## Highlights

- **Standard-library only**: installs cleanly into any Python 3.11+ environment with no third-party runtime dependencies.
- **Quote before you spend**: validate inputs and inspect exact USD pricing (`estimatedCost` and `maxCharge`) via `quote_task()` before reserving balance.
- **Idempotent async execution**: pass an `idempotency_key` to `create_task()` and wait for completion with `wait_for_terminal()`.
- **Media uploads and asset library**: upload local media once and reuse `spicy://` URIs across image, video, and audio workflows.
- **Webhook verification**: verify HMAC signatures with module-level `verify_webhook()` without instantiating a client.

## Installation

```bash
pip install spicyapi
```

Set your API key in the environment:

```bash
export SPICY_API_KEY="sk-spicy-..."
```

## Links

- Homepage: [https://spicyapi.ai](https://spicyapi.ai)
- Full API Documentation: [https://docs.spicyapi.ai](https://docs.spicyapi.ai)
- Model Catalog: [https://spicyapi.ai/models](https://spicyapi.ai/models)
- Support: `support@spicyapi.ai`
