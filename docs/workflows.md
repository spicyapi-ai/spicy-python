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

Once an output has expired or was deleted, `create_download_url` and `assets.create` raise `SpicyApiError`
with `status` 410 and `code` 404, or a plain 404 once it has been cleaned up. Resending never brings the
file back: run the task again under a new `Idempotency-Key` to get a new one. For 24 hours the old key
returns the task whose file is gone.
