"""After any failure of a paid call, the caller must still hold what it takes not to pay twice."""

from __future__ import annotations

import asyncio
import dataclasses
import http.client
import http.server
import importlib.util
import json
import pathlib
import threading
import unittest

MODULE_PATH = pathlib.Path(__file__).parents[1] / "src" / "spicyapi" / "_client.py"
SPEC = importlib.util.spec_from_file_location("spicyapi_paid_recovery_under_test", MODULE_PATH)
assert SPEC and SPEC.loader
client_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client_module)

SpicyApiError = client_module.SpicyApiError
SpicyTimeoutError = client_module.SpicyTimeoutError

KEY = "generation-1"
TASK = "job_0123456789"
LOCATION = {"Location": f"/api/v1/jobs/recordInfo?taskId={TASK}"}


def refusal(status, code=None, data=None, headers=None):
    envelope = {"code": code or status, "msg": "Refused.", "request_id": "req_1"}
    if data is not None:
        envelope["data"] = data
    return status, headers or {}, json.dumps(envelope).encode()


def success(data, status=200, headers=None):
    envelope = {"code": 200, "msg": "success", "data": data, "request_id": "req_1"}
    return status, headers or {}, json.dumps(envelope).encode()


class Script:
    """A transport that replays a list of answers; an exception in the list is raised."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.keys = []

    def __call__(self, method, url, headers, body, timeout):
        self.keys.append(headers.get("Idempotency-Key"))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def client_for(script, max_retries=0):
    return client_module.SpicyClient(
        "test-key", transport=script, max_retries=max_retries, sleep=lambda _: None
    )


def caught(call):
    try:
        call()
    except BaseException as error:
        return error
    raise AssertionError("the call did not fail")


def create_error(*answers, max_retries=0):
    script = Script(*answers)
    client = client_for(script, max_retries)
    error = caught(lambda: client.create_task(
        model="maker/model/text-to-image",
        input_data={"prompt": "a lighthouse at dusk"},
        idempotency_key=KEY,
    ))
    return error, script


def wait_error(*answers, max_retries=0):
    client = client_for(Script(*answers), max_retries)
    return caught(lambda: client.wait_for_terminal(TASK))


class CreateFailureTests(unittest.TestCase):
    def assert_may_exist(self, error):
        self.assertEqual(error.idempotency_key, KEY)
        self.assertIs(error.outcome_unknown, True)

    def test_an_unclear_answer_leaves_the_key_and_says_the_task_may_exist(self):
        unclear = {
            "connection dropped": (ConnectionResetError("reset"), SpicyApiError),
            "truncated answer": (http.client.IncompleteRead(b"{"), SpicyApiError),
            "timeout": (TimeoutError("slow"), SpicyTimeoutError),
            "500": (refusal(500), SpicyApiError),
            "503": (refusal(503), SpicyApiError),
            "408": (refusal(408), SpicyApiError),
            "key still in progress": (refusal(409, headers={"Retry-After": "2"}), SpicyApiError),
            "gateway page": ((502, {}, b"<html>Bad gateway</html>"), SpicyApiError),
            "403 page of a proxy": ((403, {}, b"<html>Forbidden</html>"), SpicyApiError),
            "403 JSON of a proxy": ((403, {}, b'{"message":"Forbidden"}'), SpicyApiError),
            "unreadable success": ((202, {}, b'{"code":200,'), SpicyApiError),
            "success without a task": (success({"state": "queued"}), SpicyApiError),
            "success with empty data": (success(None), SpicyApiError),
            "success with a blank task ID": (success({"taskId": " "}), SpicyApiError),
        }
        for name, (answer, expected_type) in unclear.items():
            with self.subTest(name):
                error, _ = create_error(answer)
                self.assertIs(type(error), expected_type)
                self.assertIsNone(error.task_id)
                self.assert_may_exist(error)
                self.assertIn(KEY, str(error))

    def test_a_refusal_by_the_platform_creates_nothing(self):
        refusals = [
            (400, None), (400, 40004), (401, None), (402, 40201), (402, 40202), (403, None),
            (403, 40301), (403, 40302), (403, 40303), (403, 40309), (403, 40310), (404, None),
            (409, None), (409, 40901), (413, None), (429, None), (429, 42901), (503, 50301),
        ]
        for status, code in refusals:
            with self.subTest(status=status, code=code):
                error, _ = create_error(refusal(status, code))
                self.assertIs(error.outcome_unknown, False)
                self.assertEqual(error.idempotency_key, KEY)
                self.assertIsNone(error.task_id)
                self.assertEqual(str(error), "Refused.")

    def test_a_later_refusal_does_not_settle_an_earlier_unclear_attempt(self):
        for status, code in ((401, None), (402, 40201), (403, 40310), (429, 42901), (400, None)):
            with self.subTest(status=status, code=code):
                error, script = create_error(
                    ConnectionResetError("reset"), refusal(status, code), refusal(status, code),
                    max_retries=1,
                )
                self.assertEqual(script.keys, [KEY, KEY])
                self.assert_may_exist(error)
                self.assertIn("same Idempotency-Key", error.recovery)

    def test_recovery_does_not_deny_what_it_then_warns_about(self):
        for status, code in ((402, 40201), (402, 40202), (409, 40901), (429, 429), (429, 42901)):
            with self.subTest(code=code):
                answer = refusal(status, code)
                error, _ = create_error(
                    ConnectionResetError("reset"), answer, answer, max_retries=1
                )
                self.assertIs(error.outcome_unknown, True)
                self.assertIn("may have created the task", error.recovery)
                self.assertNotRegex(
                    error.recovery, "nothing was|no task was|not processed|were reserved"
                )

    def test_a_rate_limit_says_to_keep_the_key(self):
        for code in (429, 42901):
            with self.subTest(code=code):
                error, _ = create_error(refusal(429, code))
                self.assertIn("same Idempotency-Key", error.recovery)
                # Another copy of the request, still being accepted, may hold the last slot.
                self.assertNotIn("no task was", error.recovery)

    def test_a_server_that_names_a_wait_is_waited_for_first(self):
        error, _ = create_error(refusal(409, headers={"Retry-After": "2"}))
        self.assertIn("Wait 2s, then send the same request again", str(error))
        self.assertIn("wait 2s, then send the same request again", error.recovery)

    def test_a_refunded_failure_asks_for_a_new_key_only(self):
        error, _ = create_error(ConnectionResetError("reset"), refusal(503, 50302), max_retries=1)
        self.assertIs(error.outcome_unknown, False)
        self.assertEqual(str(error), "Refused.")
        self.assertEqual(error.recovery, client_module.RECOVERY_BY_CODE[50302])

    def test_an_accepted_task_is_named_even_when_its_body_is_unusable(self):
        for body in (b'{"code":200,', b"[]", b'{"code":200,"msg":"success","data":{}}'):
            with self.subTest(body=body):
                error, _ = create_error((202, LOCATION, body))
                self.assertEqual(error.task_id, TASK)
                self.assertEqual(error.idempotency_key, KEY)
                self.assertIs(error.outcome_unknown, False)
                self.assertIn(f"wait_for_terminal('{TASK}')", str(error))

    def test_only_a_success_can_name_a_task(self):
        for answer in (
            (502, LOCATION, b"<html>Bad gateway</html>"),
            refusal(500, headers=LOCATION, data={"taskId": TASK}),
            (202, {"Location": "https://elsewhere.example/login?taskId=x"}, b"{"),
        ):
            with self.subTest(answer=answer):
                error, _ = create_error(answer)
                self.assertIsNone(error.task_id)
                self.assert_may_exist(error)

    def test_an_interruption_keeps_its_type_and_carries_the_key(self):
        for interruption in (KeyboardInterrupt(), asyncio.CancelledError(), SystemExit(3)):
            with self.subTest(type(interruption).__name__):
                arguments = interruption.args
                error, _ = create_error(interruption)
                self.assertIs(error, interruption)
                self.assertEqual(error.args, arguments)
                self.assert_may_exist(error)
                self.assertIn(KEY, "\n".join(error.__notes__))

    def test_a_request_that_was_never_sent_created_nothing(self):
        client = client_for(Script())
        error = caught(lambda: client.create_task(
            model="maker/model", input_data={"when": object()}, idempotency_key=KEY
        ))
        self.assertIsInstance(error, TypeError)
        self.assertIs(error.outcome_unknown, False)

    def test_retry_task_reports_the_same(self):
        client = client_for(Script(ConnectionResetError("reset"), success({"state": "queued"})))
        for _ in range(2):
            self.assert_may_exist(caught(lambda: client.retry_task(TASK, KEY)))

    def test_resending_under_the_reported_key_sends_that_key(self):
        script = Script(ConnectionResetError("reset"), success({"taskId": TASK}, 202, LOCATION))
        client = client_for(script)
        request = {"model": "maker/model", "input_data": {"prompt": "a lighthouse at dusk"}}
        error = caught(lambda: client.create_task(**request, idempotency_key=KEY))
        task = client.create_task(**request, idempotency_key=error.idempotency_key)
        self.assertEqual(task["taskId"], TASK)
        self.assertEqual(script.keys, [KEY, KEY])


class SharedExceptionTests(unittest.TestCase):
    """A transport may raise one exception object every time. No call may leave its mark on it."""

    def shared(self):
        return (
            SpicyApiError("reset"), RuntimeError("own"), KeyboardInterrupt(),
            asyncio.CancelledError(),
        )

    def told(self, error):
        return "\n".join([str(error), *getattr(error, "__notes__", [])])

    def create(self, client):
        return caught(lambda: client.create_task(
            model="maker/model", input_data={"prompt": "a lighthouse"}, idempotency_key=KEY
        ))

    def test_a_create_does_not_inherit_the_task_of_an_earlier_wait(self):
        for error in self.shared():
            with self.subTest(type(error).__name__):
                client = client_for(Script(error, error))
                self.assertIs(caught(lambda c=client: c.wait_for_terminal(TASK)), error)
                self.assertEqual(error.task_id, TASK)
                self.assertIs(self.create(client), error)
                self.assertIsNone(error.task_id)
                self.assertEqual(error.idempotency_key, KEY)
                self.assertIs(error.outcome_unknown, True)
                self.assertNotIn(TASK, self.told(error))
                self.assertIn(KEY, self.told(error))

    def test_a_wait_does_not_inherit_the_key_of_an_earlier_create(self):
        for error in self.shared():
            with self.subTest(type(error).__name__):
                client = client_for(Script(error, error))
                self.create(client)
                self.assertIs(caught(lambda c=client: c.wait_for_terminal(TASK)), error)
                self.assertEqual(error.task_id, TASK)
                self.assertIsNone(error.idempotency_key)
                self.assertIs(error.outcome_unknown, False)
                self.assertNotIn(KEY, self.told(error))

    def test_what_the_exception_already_carried_is_kept(self):
        error = RuntimeError("own")
        error.task_id = "job_own"
        error.add_note("a note of the application")
        for _ in range(2):
            self.create(client_for(Script(error)))
            self.assertEqual(error.args, ("own",))
            self.assertEqual(error.task_id, "job_own")
            self.assertEqual(error.__notes__[0], "a note of the application")
            self.assertEqual(len(error.__notes__), 2)


@dataclasses.dataclass(frozen=True)
class FrozenError(Exception):
    detail: str


class FrozenExceptionTests(unittest.TestCase):
    def test_an_exception_that_takes_no_details_still_reaches_the_caller(self):
        raised = FrozenError("the custom transport failed")
        self.assertIs(create_error(raised)[0], raised)
        self.assertIs(wait_error(raised), raised)


class WaitFailureTests(unittest.TestCase):
    def test_whatever_ends_the_wait_names_the_task(self):
        failures = {
            "401": (refusal(401), SpicyApiError),
            "403": (refusal(403), SpicyApiError),
            "500": (refusal(500), SpicyApiError),
            "connection dropped": (ConnectionResetError("reset"), SpicyApiError),
            "unreadable body": ((200, {}, b"<html>"), SpicyApiError),
            "unknown state": (success({"taskId": TASK, "state": "paused"}), SpicyApiError),
            "interrupt": (KeyboardInterrupt(), KeyboardInterrupt),
            "cancellation": (asyncio.CancelledError(), asyncio.CancelledError),
        }
        for name, (answer, expected_type) in failures.items():
            with self.subTest(name):
                error = wait_error(answer)
                self.assertIsInstance(error, expected_type)
                self.assertEqual(error.task_id, TASK)
                told = "\n".join([str(error), *getattr(error, "__notes__", [])])
                self.assertIn(f"wait_for_terminal('{TASK}')", told)

    def test_a_task_this_key_cannot_see_is_not_claimed_to_exist(self):
        error = wait_error(refusal(404))
        self.assertEqual(error.task_id, TASK)
        self.assertEqual(str(error), "Refused.")

    def test_the_wait_deadline_still_raises_the_timeout_error(self):
        client = client_for(Script())
        error = caught(lambda: client.wait_for_terminal(TASK, timeout_seconds=0.5))
        self.assertIs(type(error), SpicyTimeoutError)
        self.assertEqual(error.task_id, TASK)


class ClassificationTests(unittest.TestCase):
    def test_402_and_403_have_their_own_class_and_are_sent_once(self):
        cases = [
            (402, None, client_module.SpicyBillingError),
            (402, 40201, client_module.SpicyBillingError),
            (402, 40202, client_module.SpicyBillingError),
            (403, None, client_module.SpicyPermissionError),
            (403, 40301, client_module.SpicyPermissionError),
            (403, 40302, client_module.SpicyPermissionError),
            (403, 40303, client_module.SpicyPermissionError),
            (403, 40309, client_module.SpicyPermissionError),
            (403, 40310, client_module.SpicyPermissionError),
        ]
        for status, code, expected_type in cases:
            with self.subTest(status=status, code=code):
                error, script = create_error(refusal(status, code), max_retries=3)
                self.assertIs(type(error), expected_type)
                self.assertIsInstance(error, SpicyApiError)
                self.assertEqual((error.status, error.code), (status, code or status))
                self.assertEqual(len(script.keys), 1)
                if code or status == 403:
                    self.assertNotEqual(error.recovery, "")

    def test_every_recovery_differs_by_code(self):
        texts = list(client_module.RECOVERY_BY_CODE.values())
        self.assertEqual(len(texts), len(set(texts)))

    def test_reasons_pass_through_as_received(self):
        error, _ = create_error(refusal(400, data={"reason": "minor_safety"}))
        self.assertEqual(error.reason, "minor_safety")
        record = {"taskId": TASK, "state": "failed", "errorCode": "content_rejected",
                  "errorReason": "minor_safety"}
        self.assertEqual(client_for(Script(success(record))).wait_for_terminal(TASK), record)


class AccountHolderActionTests(unittest.TestCase):
    """40309 and 40310 are cleared by the account holder, never by sending the request again."""

    def test_both_are_sent_once_and_kept_whole(self):
        for code in (40309, 40310):
            for max_retries in (0, 3):
                with self.subTest(code=code, max_retries=max_retries):
                    answer = refusal(403, code, headers={"Retry-After": "1"})
                    error, script = create_error(answer, max_retries=max_retries)
                    self.assertIs(type(error), client_module.SpicyPermissionError)
                    self.assertEqual((error.status, error.code), (403, code))
                    self.assertEqual(error.request_id, "req_1")
                    self.assertEqual(str(error), "Refused.")
                    self.assertIsNone(error.reason)
                    self.assertIs(error.outcome_unknown, False)
                    self.assertEqual(script.keys, [KEY])

    def test_the_reason_of_the_age_check_passes_through(self):
        error, _ = create_error(refusal(403, 40309, {"reason": "adult_confirmation_required"}))
        self.assertEqual(error.reason, "adult_confirmation_required")
        self.assertEqual(error.recovery, client_module.RECOVERY_BY_CODE[40309])

    def test_the_age_check_is_explained_by_the_example_file(self):
        # Most accounts never meet it: only an age-gated example file in the input triggers it.
        recovery = create_error(refusal(403, 40309))[0].recovery
        for part in ("age-gated example file", "model's page", "your own file"):
            self.assertIn(part, recovery)


class GoneFileTests(unittest.TestCase):
    """HTTP 410 with code 404: the file existed and is gone for good."""

    GONE = refusal(410, 404, headers={"Retry-After": "1"})

    def assert_not_told_to_resend(self, error):
        self.assertIn("expired or was deleted", error.recovery)
        # The old key returns the task whose file is gone.
        self.assertIn("run the task again under a new Idempotency-Key", error.recovery)
        self.assertNotIn("same request again", error.recovery)

    def test_a_download_link_and_a_save_are_asked_for_once(self):
        calls = {
            "create_download_url": lambda client: client.create_download_url(TASK),
            "assets.create": lambda client: client.assets.create(
                source="task_output", task_id=TASK, index=0
            ),
        }
        for name, call in calls.items():
            with self.subTest(name):
                script = Script(self.GONE)
                client = client_for(script, max_retries=3)
                error = caught(lambda call=call, client=client: call(client))
                self.assertIs(type(error), SpicyApiError)
                self.assertEqual((error.status, error.code), (410, 404))
                self.assertEqual(str(error), "Refused.")
                self.assertEqual(len(script.keys), 1)
                self.assert_not_told_to_resend(error)

    def test_a_plain_404_keeps_its_own_meaning(self):
        client = client_for(Script(refusal(404)))
        error = caught(lambda: client.create_download_url(TASK))
        self.assertEqual((error.status, error.code, error.recovery), (404, 404, ""))

    def test_an_answer_without_a_request_id_says_nothing_about_the_file(self):
        for read in ("get_task", "create_download_url"):
            with self.subTest(read):
                client = client_for(Script((410, {}, b'{"code":404,"msg":"Gone"}')))
                error = caught(lambda read=read, client=client: getattr(client, read)(TASK))
                self.assertEqual((error.status, error.code, error.recovery), (410, 404, ""))

    def test_a_create_refused_with_it_is_settled(self):
        error, script = create_error(self.GONE, max_retries=3)
        self.assertEqual(script.keys, [KEY])
        self.assertIs(error.outcome_unknown, False)
        self.assertEqual(str(error), "Refused.")
        self.assert_not_told_to_resend(error)

    def test_a_410_that_is_not_the_platforms_settles_nothing(self):
        for body in (b"<html>Gone</html>", b'{"message":"Gone"}', b'{"code":404,"msg":"Gone"}'):
            with self.subTest(body=body):
                error, _ = create_error((410, {}, body))
                self.assertEqual(error.status, 410)
                self.assertIs(error.outcome_unknown, True)
                self.assertIn(KEY, str(error))

    def test_only_this_pair_of_status_and_code_settles_a_create(self):
        for status, code in ((410, 500), (502, 404), (400, 404)):
            with self.subTest(status=status, code=code):
                error, _ = create_error(refusal(status, code))
                self.assertEqual((error.status, error.code), (status, code))
                self.assertIs(error.outcome_unknown, True)
                self.assertIn(KEY, str(error))

    def test_it_does_not_settle_an_earlier_unclear_attempt(self):
        error, script = create_error(ConnectionResetError("reset"), self.GONE, max_retries=1)
        self.assertEqual(script.keys, [KEY, KEY])
        self.assertIs(error.outcome_unknown, True)
        self.assertIn("same Idempotency-Key", error.recovery)
        # Running it again under a new key could pay for a second task.
        self.assertNotIn("run the task again", error.recovery)

    def test_a_wait_ended_by_it_never_says_to_run_the_task_again(self):
        # Reading a task never answers 410, so something in between did, and the task is still
        # there and billed.
        for answer in (self.GONE, (410, {}, b'{"code":404,"msg":"Gone"}')):
            with self.subTest(answer=answer):
                error = wait_error(answer)
                self.assertEqual((error.status, error.code), (410, 404))
                self.assertEqual(error.task_id, TASK)
                self.assertIn("do not submit it again", str(error))
                self.assertNotIn("run the task again", f"{error} {error.recovery}".lower())


class SilentResendTests(unittest.TestCase):
    """The pool can send one call twice by itself, so its last answer alone settles nothing."""

    def serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(stop)
        return f"http://127.0.0.1:{server.server_address[1]}/api/v1"

    def create_after_a_warm_up(self, base_url):
        client = client_module.SpicyClient("test-key", base_url=base_url, max_retries=0)
        self.addCleanup(client.close)
        client.get_balance()
        return caught(lambda: client.create_task(
            model="maker/model", input_data={"prompt": "a lighthouse"}, idempotency_key=KEY
        ))

    def handler(self, first_post):
        posts = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def answer(self, status, payload, **headers):
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self):
                self.answer(200, success({"balance": "1"})[2])

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                posts.append(self.headers["Idempotency-Key"])
                if len(posts) == 1:
                    first_post(self)
                else:
                    self.answer(403, refusal(403)[2])

        return Handler, posts

    def test_refusal_after_a_reused_connection_died(self):
        def drop(handler):
            handler.close_connection = True

        handler, posts = self.handler(drop)
        error = self.create_after_a_warm_up(self.serve(handler))
        self.assertEqual(posts, [KEY, KEY])
        self.assertIs(type(error), client_module.SpicyPermissionError)
        self.assertIs(error.outcome_unknown, True)

    def test_refusal_after_a_redirect(self):
        def redirect(handler):
            handler.answer(307, b"", Location="/api/v1/jobs/createTask")

        handler, posts = self.handler(redirect)
        error = self.create_after_a_warm_up(self.serve(handler))
        self.assertEqual(posts, [KEY, KEY])
        self.assertIs(error.outcome_unknown, True)


if __name__ == "__main__":
    unittest.main()
