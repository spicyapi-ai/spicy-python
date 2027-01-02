# Quickstart

## 1. Discover models

Query the live model catalog to inspect callable model IDs and input JSON schemas:

```python
from spicyapi import SpicyClient

client = SpicyClient()  # reads SPICY_API_KEY from the environment
catalog = client.list_models(modality="image", include_schema=True)
for item in catalog["items"][:5]:
    print(item["model"], item.get("displayName"))
```

## 2. Quote and create a task

Every media generation call can be quoted first so you know the exact USD estimate and ceiling
before funds are reserved:

```python
import uuid
from spicyapi import SpicyClient, output_assets

client = SpicyClient()
model_id = "MODEL_ID_FROM_CATALOG"
payload = {"prompt": "Minimalist studio photograph of a ceramic teapot on warm oak"}

key = str(uuid.uuid4())  # one per generation; keep it for resends

quote = client.quote_task(model=model_id, input_data=payload)
print("Estimated USD:", quote["estimatedCost"], "Max charge:", quote["maxCharge"])

task = client.create_task(
    model=model_id,
    input_data=payload,
    idempotency_key=key,
    quote_id=quote["quoteId"],
    expected_cost=quote["estimatedCost"],
)

final = client.wait_for_terminal(task["taskId"])
for asset in output_assets(final):
    print(asset["url"])
```

If a call fails, do not start over with a new key: the exception carries the `task_id` or the
`idempotency_key` to continue with. See
[Recover without paying twice](../README.md#recover-without-paying-twice).

## 3. Inspect balance and usage

```python
balance = client.get_balance()
usage = client.get_usage()
print(balance, usage)
```
