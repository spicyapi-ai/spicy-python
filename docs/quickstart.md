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

quote = client.quote_task(model=model_id, input_data=payload)
print("Estimated USD:", quote["estimatedCost"], "Max charge:", quote["maxCharge"])

task = client.create_task(
    model=model_id,
    input_data=payload,
    idempotency_key=str(uuid.uuid4()),
    quote_id=quote["quoteId"],
    expected_cost=quote["estimatedCost"],
)

final = client.wait_for_terminal(task["taskId"])
for asset in output_assets(final):
    print(asset["url"])
```

## 3. Inspect balance and usage

```python
balance = client.get_balance()
usage = client.get_usage()
print(balance, usage)
```
