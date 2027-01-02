"""A webhook delivery is as large as the task record it carries."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import unittest

MODULE_PATH = pathlib.Path(__file__).parents[1] / "src" / "spicyapi" / "_client.py"
SPEC = importlib.util.spec_from_file_location("spicyapi_webhook_size_under_test", MODULE_PATH)
assert SPEC and SPEC.loader
client_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client_module)

TASK = "job_0123456789"


class WebhookSizeTests(unittest.TestCase):
    def verify(self, body, **options):
        signature = client_module.compute_webhook_signature(
            task_id=TASK, timestamp="1000", raw_body=body, secret="secret"
        )
        return client_module.verify_webhook(
            raw_body=body, signature=signature, timestamp="1000", payload_version="2",
            secret="secret", now=lambda: 1000, **options,
        )

    def test_a_record_with_a_large_output_is_accepted(self):
        vectors = [{"index": 0, "embedding": "0.123456789," * 300_000}]
        record = {"taskId": TASK, "state": "succeeded", "output": {"embeddings": vectors}}
        body = json.dumps({"request_id": "d1", "data": record}).encode()
        self.assertGreater(len(body), 3 * 1024 * 1024)
        self.assertEqual(self.verify(body)["task_id"], TASK)

    def test_the_ceiling_can_still_be_set_and_still_exists(self):
        with self.assertRaises(client_module.SpicyWebhookError):
            self.verify(b"{}" + b" " * 64, max_body_bytes=64)
        with self.assertRaises(client_module.SpicyWebhookError):
            self.verify(b" " * (client_module.WEBHOOK_MAX_BODY_BYTES + 1))


if __name__ == "__main__":
    unittest.main()
