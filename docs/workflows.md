# Uploads, Assets, and Retention

## Direct file uploads

Upload reference images, audio, video, documents, or LoRA weights before referencing them in a task input:

```python
import uuid
from spicyapi import SpicyClient

client = SpicyClient()
uploaded = client.upload_file("/path/to/reference.png")

task = client.create_task(
    model="MODEL_ID_FROM_CATALOG",
    input_data={"image": uploaded["uri"], "prompt": "gentle camera pan right"},
    idempotency_key=str(uuid.uuid4()),
)
```

Temporary upload URIs (`spicy://f/...`) expire after 24 hours.

## Workspace asset library

For assets reused across multiple runs, store them in your workspace library under `client.assets` to
obtain a persistent `spicy://a/...` reference:

```python
assets = client.assets.list()
print(len(assets.get("items", [])))
```

## Content retention and purging

After downloading outputs, you can explicitly remove stored task artifacts with `client.purge_task(task_id)`
or pass a shorter `retention_seconds` bound at creation time.
