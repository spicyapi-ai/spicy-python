"""HTTP Keep-Alive connection pool, proxy, redirect and streaming upload tests.

These tests run against real loopback TCP/HTTP servers so socket reuse, concurrency, stale
connection recovery, proxy forwarding, cross-origin redirect scrubbing and chunked file streaming
are verified over real sockets rather than mocks.
"""

from __future__ import annotations

import base64
import builtins
import concurrent.futures
import contextlib
import hashlib
import http.client
import http.server
import importlib.util
import json
import os
import pathlib
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from unittest import mock

MODULE_PATH = pathlib.Path(__file__).parents[1] / "src" / "spicyapi" / "_client.py"
SPEC = importlib.util.spec_from_file_location("spicyapi_transport_under_test", MODULE_PATH)
assert SPEC and SPEC.loader
client_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(client_module)


def start_server(handler_cls: type[http.server.BaseHTTPRequestHandler]):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    return server, server.server_address[1]


def stop_server(server: http.server.ThreadingHTTPServer) -> None:
    server.shutdown()
    server.server_close()


def create_loopback_tls_contexts(temp_dir: str) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    cert_path = os.path.join(temp_dir, "cert.pem")
    key_path = os.path.join(temp_dir, "key.pem")
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            key_path,
            "-out",
            cert_path,
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost",
        ],
        check=True,
        capture_output=True,
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    client_ctx = ssl.create_default_context(cafile=cert_path)
    return server_ctx, client_ctx


class _ThreadingHTTPSServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[http.server.BaseHTTPRequestHandler],
        ssl_context: ssl.SSLContext,
        *,
        should_send_close_notify: Callable[[], bool] | None = None,
        on_connection_closed: Callable[[], None] | None = None,
    ) -> None:
        self._ssl_context = ssl_context
        self._should_send_close_notify = should_send_close_notify
        self._on_connection_closed = on_connection_closed
        super().__init__(server_address, handler_cls)
        self.socket = self._ssl_context.wrap_socket(self.socket, server_side=True)

    def shutdown_request(self, request) -> None:
        try:
            if (
                self._should_send_close_notify is not None
                and self._should_send_close_notify()
                and isinstance(request, ssl.SSLSocket)
            ):
                with contextlib.suppress(ssl.SSLWantReadError, OSError):
                    request.settimeout(0)
                    request.unwrap()
            super().shutdown_request(request)
        finally:
            if self._on_connection_closed is not None:
                self._on_connection_closed()


def start_tls_server(
    handler_cls: type[http.server.BaseHTTPRequestHandler],
    server_ctx: ssl.SSLContext,
    *,
    should_send_close_notify: Callable[[], bool] | None = None,
    on_connection_closed: Callable[[], None] | None = None,
):
    server = _ThreadingHTTPSServer(
        ("127.0.0.1", 0),
        handler_cls,
        server_ctx,
        should_send_close_notify=should_send_close_notify,
        on_connection_closed=on_connection_closed,
    )
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    return server, server.server_address[1]


class _NoFullReadFile:
    """Wraps a real file handle and fails if unbounded ``read()`` is ever called."""

    def __init__(self, inner, max_chunk: int, read_sizes: list[int]) -> None:
        self._inner = inner
        self._max_chunk = max_chunk
        self._read_sizes = read_sizes

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            raise AssertionError("upload_file called unbounded handle.read() instead of streaming")
        if size > self._max_chunk:
            raise AssertionError(
                f"upload_file requested {size} bytes in one read, exceeding {self._max_chunk}"
            )
        chunk = self._inner.read(size)
        if chunk:
            self._read_sizes.append(len(chunk))
        return chunk

    def fileno(self) -> int:
        return self._inner.fileno()

    def seekable(self) -> bool:
        return self._inner.seekable()

    def tell(self) -> int:
        return self._inner.tell()

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self._inner.seek(offset, whence)

    def close(self) -> None:
        self._inner.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


class KeepAlivePoolTests(unittest.TestCase):
    def test_keep_alive_reuses_single_tcp_socket_and_context_manager_closes_it(self):
        lock = threading.Lock()
        client_ports: list[int] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                with lock:
                    client_ports.append(self.client_address[1])
                body = json.dumps({
                    "code": 200,
                    "msg": "success",
                    "data": {"available": "10.00", "held": "0.00", "total": "10.00"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                with lock:
                    client_ports.append(self.client_address[1])
                body = json.dumps({
                    "code": 200,
                    "msg": "success",
                    "data": {"quoteId": "q-1", "estimatedCost": "0.10"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server, port = start_server(Handler)
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            for _ in range(3):
                balance = client.get_balance()
                self.assertEqual(balance["available"], "10.00")
            for _ in range(2):
                quote = client.quote_task(model="provider/model", input_data={"prompt": "hi"})
                self.assertEqual(quote["quoteId"], "q-1")
            self.assertEqual(client._pool.idle_count(), 1)

        # Exiting the context manager must close every idle socket in the pool.
        self.assertEqual(client._pool.idle_count(), 0)
        # All 5 requests reused the exact same client TCP port.
        self.assertEqual(len(client_ports), 5)
        self.assertEqual(len(set(client_ports)), 1)

    def test_close_is_idempotent_and_subsequent_calls_do_not_leak_sockets(self):
        ports: list[int] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                ports.append(self.client_address[1])
                body = json.dumps({"code": 200, "msg": "success", "data": {"ok": True}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server, port = start_server(Handler)
        self.addCleanup(stop_server, server)

        client = client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        )
        client.get_balance()
        self.assertEqual(client._pool.idle_count(), 1)

        client.close()
        client.close()  # idempotent
        self.assertEqual(client._pool.idle_count(), 0)

        # A call made after close opens a fresh socket and closes it instead of repopulating
        # a closed pool.
        client.get_balance()
        self.assertEqual(client._pool.idle_count(), 0)
        self.assertEqual(len(ports), 2)
        self.assertNotEqual(ports[0], ports[1])

    def test_concurrent_requests_are_thread_safe_and_respect_max_idle(self):
        lock = threading.Lock()
        ports: list[int] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                with lock:
                    ports.append(self.client_address[1])
                time.sleep(0.015)
                body = json.dumps({
                    "code": 200,
                    "msg": "success",
                    "data": {"path": self.path},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server, port = start_server(Handler)
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            def worker(idx: int) -> list[str]:
                results = []
                for step in range(4):
                    data = client.get_task(f"job-{idx}-{step}")
                    results.append(data["path"])
                return results

            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
                futures = [executor.submit(worker, i) for i in range(12)]
                all_paths = [p for future in futures for p in future.result()]

            self.assertEqual(len(all_paths), 48)
            self.assertEqual(len(set(all_paths)), 48)
            self.assertLessEqual(
                client._pool.idle_count(), client_module._POOL_MAX_IDLE_PER_HOST
            )
            # Reusing pooled sockets keeps unique TCP connections far below total request count.
            self.assertLess(len(set(ports)), 24)

    def test_idle_expiration_evicts_expired_connection(self):
        ports: list[int] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                ports.append(self.client_address[1])
                body = json.dumps({"code": 200, "msg": "success", "data": {}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server, port = start_server(Handler)
        self.addCleanup(stop_server, server)

        clock = [100.0]
        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            monotonic=lambda: clock[0],
            max_retries=0,
        ) as client:
            client.get_balance()
            clock[0] = 130.0  # within 60s idle TTL -> reuse
            client.get_balance()
            clock[0] = 200.0  # past 60s idle TTL -> evict and reconnect
            client.get_balance()

        self.assertEqual(len(ports), 3)
        self.assertEqual(ports[0], ports[1])
        self.assertNotEqual(ports[1], ports[2])

    def test_stale_connection_closed_while_idle_recovers_before_send(self):
        ports: list[int] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                ports.append(self.client_address[1])
                body = json.dumps({
                    "code": 200, "msg": "success", "data": {"n": len(ports)}
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                # Close the socket silently without sending Connection: close.
                if len(ports) == 1:
                    self.close_connection = True

            def log_message(self, *args):
                pass

        server, port = start_server(Handler)
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            first = client.get_balance()
            time.sleep(0.05)  # allow peer FIN to arrive while idle
            second = client.get_balance()

        self.assertEqual(first["n"], 1)
        self.assertEqual(second["n"], 2)
        self.assertNotEqual(ports[0], ports[1])

    def test_mid_request_remote_disconnected_rebuilds_only_when_safe(self):
        lock = threading.Lock()
        seen_paths: list[str] = []
        drop_second_on_conn: set[int] = set()

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _handle_req(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                cport = self.client_address[1]
                with lock:
                    seen_paths.append(self.path)
                    # On any connection that already served one request, drop the second request
                    # without sending a status line -> triggers RemoteDisconnected in getresponse().
                    if cport in drop_second_on_conn:
                        drop_second_on_conn.remove(cport)
                        self.close_connection = True
                        return
                    drop_second_on_conn.add(cport)
                body = json.dumps({
                    "code": 200,
                    "msg": "success",
                    "data": {"taskId": "job-1", "state": "queued"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _handle_req
            do_POST = _handle_req

            def log_message(self, *args):
                pass

        server, port = start_server(Handler)
        self.addCleanup(stop_server, server)

        # max_retries=0 ensures recovery comes from the pool's stale-connection rebuild,
        # not from _request's outer retry loop.
        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            # Prime a keep-alive connection.
            client.get_balance()
            # 1. Idempotent GET on the reused connection that abruptly drops -> rebuilt safely.
            client.get_balance()
            # 2. POST with Idempotency-Key on the reused connection that abruptly drops -> rebuilt.
            created = client.create_task(
                model="m", input_data={}, idempotency_key="idem-stale-1"
            )
            self.assertEqual(created["taskId"], "job-1")
            # 3. Non-idempotent POST without Idempotency-Key (upload-url) on reused connection
            # that abruptly drops after receiving the request -> must NOT silently replay.
            seen_before = len(seen_paths)
            with self.assertRaises(client_module.SpicyApiError):
                client.create_upload_url(content_type="image/png", byte_count=4)
            self.assertEqual(len(seen_paths) - seen_before, 1)

    def test_pool_buckets_by_ssl_context_id(self):
        ctx_a = ssl.create_default_context()
        ctx_b = ssl.create_default_context()
        pool = client_module._HTTPConnectionPool(ssl_context=ctx_a)
        self.addCleanup(pool.close)

        key_a = ("https", "api.spicyapi.ai", 443, id(ctx_a), None)
        key_b = ("https", "api.spicyapi.ai", 443, id(ctx_b), None)
        self.assertNotEqual(key_a, key_b)

        client_sock, peer_sock = socket.socketpair()
        self.addCleanup(client_sock.close)
        self.addCleanup(peer_sock.close)

        fake_conn = http.client.HTTPSConnection("api.spicyapi.ai", 443, context=ctx_a)
        # Simulate a live, idle SSL socket backed by a real fd so staleness probing treats it as
        # healthy.
        fake_sock = mock.Mock(spec=ssl.SSLSocket)
        fake_sock.fileno.return_value = client_sock.fileno()
        fake_sock.pending.return_value = 0
        fake_conn.sock = fake_sock
        pool._checkin(key_a, fake_conn, pool._generation)
        self.assertEqual(pool.idle_count(), 1)

        # Checking out under ctx_b must NOT return the connection pooled under ctx_a.
        checked_out, reused, _ = pool._checkout(
            key_b, "https", "api.spicyapi.ai", 443, 5.0, ctx_b, None
        )
        self.assertFalse(reused)
        self.assertIsNot(checked_out, fake_conn)
        self.assertEqual(pool.idle_count(), 1)

        # Checking out under ctx_a DOES return the pooled connection.
        checked_out_a, reused_a, _ = pool._checkout(
            key_a, "https", "api.spicyapi.ai", 443, 5.0, ctx_a, None
        )
        self.assertTrue(reused_a)
        self.assertIs(checked_out_a, fake_conn)
        self.assertEqual(pool.idle_count(), 0)

    def test_bad_status_line_on_reused_connection_recovers_for_idempotent_get(self):
        lock = threading.Lock()
        seen_ports: set[int] = set()

        class GarbageSecondHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                cport = self.client_address[1]
                with lock:
                    if cport in seen_ports:
                        seen_ports.remove(cport)
                        # Write a malformed status line -> raises http.client.BadStatusLine.
                        self.wfile.write(b"NOT_HTTP_GARBAGE\r\n\r\n")
                        self.wfile.flush()
                        self.close_connection = True
                        return
                    seen_ports.add(cport)
                body = json.dumps({"code": 200, "msg": "success", "data": {"ok": True}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server, port = start_server(GarbageSecondHandler)
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            self.assertEqual(client.get_balance(), {"ok": True})
            # Second request reuses socket, hits BadStatusLine, rebuilds once, and succeeds.
            self.assertEqual(client.get_balance(), {"ok": True})

    def test_max_idle_total_evicts_oldest_connection_across_hosts(self):
        class OkHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        s1, p1 = start_server(OkHandler)
        s2, p2 = start_server(OkHandler)
        s3, p3 = start_server(OkHandler)
        self.addCleanup(stop_server, s1)
        self.addCleanup(stop_server, s2)
        self.addCleanup(stop_server, s3)

        clock = [1.0]
        pool = client_module._HTTPConnectionPool(
            max_idle_per_host=2,
            max_idle_total=2,
            monotonic=lambda: clock[0],
        )
        self.addCleanup(pool.close)

        for p in (p1, p2, p3):
            clock[0] += 1.0
            status, _, _ = pool.request("GET", f"http://127.0.0.1:{p}/", {}, None, 5.0)
            self.assertEqual(status, 200)

        self.assertEqual(pool.idle_count(), 2)

    def test_max_idle_total_evicting_own_bucket_preserves_checkin_and_idle_count(self):
        clock = [0.0]
        pool = client_module._HTTPConnectionPool(
            max_idle_per_host=2,
            max_idle_total=2,
            monotonic=lambda: clock[0],
        )
        self.addCleanup(pool.close)

        def make_live_conn(host: str) -> http.client.HTTPConnection:
            client_sock, peer_sock = socket.socketpair()
            self.addCleanup(client_sock.close)
            self.addCleanup(peer_sock.close)
            conn = http.client.HTTPConnection(host, 80, timeout=5.0)
            conn.sock = client_sock
            return conn

        key_a = ("http", "host-a.example", 80, 0, None)
        key_b = ("http", "host-b.example", 80, 0, None)
        conn_a1 = make_live_conn("host-a.example")
        conn_b1 = make_live_conn("host-b.example")
        conn_a2 = make_live_conn("host-a.example")

        clock[0] = 1.0
        pool._checkin(key_a, conn_a1, pool._generation)
        clock[0] = 2.0
        pool._checkin(key_b, conn_b1, pool._generation)
        # Global idle limit is reached and the oldest entry across all hosts lives in key_a's
        # own single-item bucket. Evicting it deletes key_a from _idle; conn_a2 must still be
        # stored in a live bucket under key_a rather than appended to the orphaned deque.
        clock[0] = 3.0
        pool._checkin(key_a, conn_a2, pool._generation)

        self.assertIsNone(conn_a1.sock)
        actual_idle = sum(len(bucket) for bucket in pool._idle.values())
        self.assertEqual(pool.idle_count(), 2)
        self.assertEqual(actual_idle, pool.idle_count())
        self.assertIn(key_a, pool._idle)
        self.assertEqual(len(pool._idle[key_a]), 1)

        checked_a, reused_a, _ = pool._checkout(
            key_a, "http", "host-a.example", 80, 5.0, None, None
        )
        self.assertTrue(reused_a)
        self.assertIs(checked_a, conn_a2)
        self.assertEqual(pool.idle_count(), 1)
        self.assertEqual(sum(len(bucket) for bucket in pool._idle.values()), 1)

        checked_b, reused_b, _ = pool._checkout(
            key_b, "http", "host-b.example", 80, 5.0, None, None
        )
        self.assertTrue(reused_b)
        self.assertIs(checked_b, conn_b1)
        self.assertEqual(pool.idle_count(), 0)
        self.assertEqual(sum(len(bucket) for bucket in pool._idle.values()), 0)

    def test_tls_stale_idle_connection_recovers_for_non_idempotent_quote_task(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        server_ctx, client_ctx = create_loopback_tls_contexts(tempdir.name)

        lock = threading.Lock()
        client_ports: list[int] = []
        close_count = 0
        closed_event = threading.Event()

        def next_close_notify() -> bool:
            nonlocal close_count
            with lock:
                close_count += 1
                # Alternate graceful TLS close_notify and abrupt TCP close so both EOF paths are
                # exercised against a real TLS server.
                return close_count % 2 == 1

        class ClosingTLSQuoteHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                with lock:
                    client_ports.append(self.client_address[1])
                    n = len(client_ports)
                body = json.dumps({
                    "code": 200,
                    "msg": "success",
                    "data": {"quoteId": f"q-tls-{n}", "estimatedCost": "0.10"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                # Close the idle TLS connection after every response without sending
                # Connection: close, so the client pools the socket and must detect staleness
                # before issuing the next non-idempotent POST.
                self.close_connection = True

            def log_message(self, *args):
                pass

        server, port = start_tls_server(
            ClosingTLSQuoteHandler,
            server_ctx,
            should_send_close_notify=next_close_notify,
            on_connection_closed=closed_event.set,
        )
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"https://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            client._pool._ssl_context = client_ctx
            quotes = []
            for idx in range(4):
                closed_event.clear()
                quote = client.quote_task(
                    model="provider/model",
                    input_data={"prompt": f"tls-stale-{idx}"},
                )
                quotes.append(quote["quoteId"])
                self.assertTrue(closed_event.wait(timeout=2.0))
                time.sleep(0.02)

        self.assertEqual(quotes, ["q-tls-1", "q-tls-2", "q-tls-3", "q-tls-4"])
        self.assertEqual(len(client_ports), 4)
        self.assertEqual(len(set(client_ports)), 4)

    def test_tls_keep_alive_reuses_single_socket_across_requests(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        server_ctx, client_ctx = create_loopback_tls_contexts(tempdir.name)

        lock = threading.Lock()
        client_ports: list[int] = []

        class KeepAliveTLSQuoteHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                with lock:
                    client_ports.append(self.client_address[1])
                    n = len(client_ports)
                body = json.dumps({
                    "code": 200,
                    "msg": "success",
                    "data": {"quoteId": f"q-ka-{n}", "estimatedCost": "0.10"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server, port = start_tls_server(KeepAliveTLSQuoteHandler, server_ctx)
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"https://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            client._pool._ssl_context = client_ctx
            for idx in range(4):
                quote = client.quote_task(
                    model="provider/model",
                    input_data={"prompt": f"tls-ka-{idx}"},
                )
                self.assertEqual(quote["quoteId"], f"q-ka-{idx + 1}")
                # Pause briefly after the first request so any TLS 1.3 NewSessionTicket arrives
                # before the next stale check probes the idle SSLSocket.
                if idx == 0:
                    time.sleep(0.02)
            self.assertEqual(client._pool.idle_count(), 1)

        self.assertEqual(client._pool.idle_count(), 0)
        self.assertEqual(len(client_ports), 4)
        self.assertEqual(len(set(client_ports)), 1)

    def test_is_connection_stale_probes_ssl_socket_and_restores_timeout(self):
        client_sock, peer_sock = socket.socketpair()
        self.addCleanup(client_sock.close)
        self.addCleanup(peer_sock.close)

        def make_ssl_conn(
            *,
            pending: int = 0,
            recv_return: bytes = b"",
            recv_side_effect: Exception | None = None,
            timeout: float = 12.5,
        ):
            fake_sock = mock.Mock(spec=ssl.SSLSocket)
            fake_sock.fileno.return_value = client_sock.fileno()
            fake_sock.pending.return_value = pending
            fake_sock.gettimeout.return_value = timeout
            if recv_side_effect is not None:
                fake_sock.recv.side_effect = recv_side_effect
            else:
                fake_sock.recv.return_value = recv_return
            conn = http.client.HTTPSConnection("api.spicyapi.ai", 443)
            conn.sock = fake_sock
            return conn, fake_sock

        # Unreadable idle SSLSocket with no pending bytes -> healthy without touching recv/timeout.
        conn_quiet, sock_quiet = make_ssl_conn(pending=0)
        self.assertFalse(client_module._is_connection_stale(conn_quiet))
        sock_quiet.recv.assert_not_called()
        sock_quiet.settimeout.assert_not_called()

        # Unreadable fd with buffered decrypted bytes in SSL -> still probed and marked stale.
        conn_pending, sock_pending = make_ssl_conn(pending=1, recv_return=b"X")
        self.assertTrue(client_module._is_connection_stale(conn_pending))
        sock_pending.recv.assert_called_once_with(1)
        self.assertEqual(
            sock_pending.settimeout.call_args_list,
            [mock.call(0), mock.call(12.5)],
        )

        # Make the underlying fd readable so every case below enters the non-blocking recv(1) probe.
        peer_sock.sendall(b"x")

        # TLS 1.3 NewSessionTicket consumed -> SSLWantReadError -> healthy and timeout restored.
        conn_ticket, sock_ticket = make_ssl_conn(recv_side_effect=ssl.SSLWantReadError())
        self.assertFalse(client_module._is_connection_stale(conn_ticket))
        sock_ticket.recv.assert_called_once_with(1)
        self.assertEqual(
            sock_ticket.settimeout.call_args_list,
            [mock.call(0), mock.call(12.5)],
        )

        # Clean TLS EOF -> stale and timeout restored.
        conn_eof, sock_eof = make_ssl_conn(recv_return=b"")
        self.assertTrue(client_module._is_connection_stale(conn_eof))
        self.assertEqual(
            sock_eof.settimeout.call_args_list,
            [mock.call(0), mock.call(12.5)],
        )

        # Unsolicited application bytes -> stale and timeout restored.
        conn_bytes, sock_bytes = make_ssl_conn(recv_return=b"H")
        self.assertTrue(client_module._is_connection_stale(conn_bytes))
        self.assertEqual(
            sock_bytes.settimeout.call_args_list,
            [mock.call(0), mock.call(12.5)],
        )

        # SSL/OS error during probe -> stale and timeout restored.
        conn_err, sock_err = make_ssl_conn(recv_side_effect=ssl.SSLEOFError("eof"))
        self.assertTrue(client_module._is_connection_stale(conn_err))
        self.assertEqual(
            sock_err.settimeout.call_args_list,
            [mock.call(0), mock.call(12.5)],
        )


class ProxyAndRedirectTests(unittest.TestCase):
    def test_http_proxy_and_no_proxy_environment_variables(self):
        proxy_requests: list[tuple[str, str | None, str | None, int]] = []
        direct_requests: list[str] = []

        class ProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                proxy_requests.append((
                    self.path,
                    self.headers.get("Host"),
                    self.headers.get("Proxy-Authorization"),
                    self.client_address[1],
                ))
                body = json.dumps({
                    "code": 200, "msg": "success", "data": {"via": "proxy"}
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        class DirectHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                direct_requests.append(self.path)
                body = json.dumps({
                    "code": 200, "msg": "success", "data": {"via": "direct"}
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        proxy_srv, proxy_port = start_server(ProxyHandler)
        self.addCleanup(stop_server, proxy_srv)
        direct_srv, direct_port = start_server(DirectHandler)
        self.addCleanup(stop_server, direct_srv)

        clean_env = {
            k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")
        }
        clean_env["HTTP_PROXY"] = f"http://alice:s3cr3t@127.0.0.1:{proxy_port}"
        clean_env["NO_PROXY"] = "127.0.0.1,localhost"
        with mock.patch.dict(os.environ, clean_env, clear=True):
            pool = client_module._HTTPConnectionPool()
            self.addCleanup(pool.close)

            # Non-bypassed host routes through HTTP_PROXY with absolute URI and Proxy-Authorization,
            # and reuses the proxy Keep-Alive connection.
            for _ in range(2):
                status, _, raw = pool.request(
                    "GET",
                    "http://api.example.invalid:8080/api/v1/chat/credit",
                    {"Accept": "application/json"},
                    None,
                    5.0,
                )
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(raw)["data"]["via"], "proxy")

            expected_auth = "Basic " + base64.b64encode(b"alice:s3cr3t").decode("ascii")
            self.assertEqual(len(proxy_requests), 2)
            self.assertEqual(
                proxy_requests[0][:3],
                (
                    "http://api.example.invalid:8080/api/v1/chat/credit",
                    "api.example.invalid:8080",
                    expected_auth,
                ),
            )
            self.assertEqual(proxy_requests[0][3], proxy_requests[1][3])

            # NO_PROXY host bypasses the proxy and connects directly.
            status, _, raw = pool.request(
                "GET",
                f"http://127.0.0.1:{direct_port}/api/v1/chat/credit",
                {"Accept": "application/json"},
                None,
                5.0,
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["data"]["via"], "direct")
            self.assertEqual(direct_requests, ["/api/v1/chat/credit"])

    def test_https_proxy_uses_connect_tunnel(self):
        connect_lines: list[tuple[str, str | None]] = []

        class ConnectProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_CONNECT(self):
                connect_lines.append((self.path, self.headers.get("Proxy-Authorization")))
                # Refuse the tunnel with 407 so we verify CONNECT + Proxy-Authorization without
                # needing a TLS server behind the proxy.
                self.send_response(407, "Proxy Auth Checked")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        proxy_srv, proxy_port = start_server(ConnectProxyHandler)
        self.addCleanup(stop_server, proxy_srv)

        clean_env = {
            k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")
        }
        clean_env["HTTPS_PROXY"] = f"http://bob:p%3Ass@127.0.0.1:{proxy_port}"
        with mock.patch.dict(os.environ, clean_env, clear=True):
            pool = client_module._HTTPConnectionPool()
            self.addCleanup(pool.close)
            with self.assertRaises(OSError):
                pool.request(
                    "GET",
                    "https://api.example.invalid/api/v1/chat/credit",
                    {"Accept": "application/json"},
                    None,
                    5.0,
                )

        expected_auth = "Basic " + base64.b64encode(b"bob:p:ss").decode("ascii")
        self.assertEqual(connect_lines, [("api.example.invalid:443", expected_auth)])

    def test_redirects_follow_302_307_and_strip_authorization_cross_origin(self):
        target_headers: list[dict[str, str]] = []

        class TargetHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                target_headers.append(dict(self.headers.items()))
                body = json.dumps({
                    "code": 200, "msg": "success", "data": {"ok": "target"}
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        target_srv, target_port = start_server(TargetHandler)
        self.addCleanup(stop_server, target_srv)

        same_origin_posts: list[bytes] = []

        class OriginHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path == "/api/v1/chat/credit":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{target_port}/landed")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/api/v1/models":
                    self.send_response(302)
                    self.send_header("Location", "/api/v1/models")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = self.rfile.read(length) if length else b""
                if self.path == "/api/v1/jobs/quote":
                    self.send_response(307)
                    self.send_header("Location", "/api/v1/jobs/quote-final")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                same_origin_posts.append(payload)
                body = json.dumps({
                    "code": 200, "msg": "success", "data": {"quoteId": "q-307"}
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        origin_srv, origin_port = start_server(OriginHandler)
        self.addCleanup(stop_server, origin_srv)

        with client_module.SpicyClient(
            "sk-secret-key",
            base_url=f"http://127.0.0.1:{origin_port}/api/v1",
            max_retries=0,
        ) as client:
            # Cross-origin 302 must strip Authorization so the API key never leaks.
            data = client.get_balance()
            self.assertEqual(data, {"ok": "target"})
            self.assertEqual(len(target_headers), 1)
            self.assertIsNone(client_module._header(target_headers[0], "Authorization"))

            # Same-origin 307 preserves POST method and body.
            quoted = client.quote_task(model="m", input_data={"prompt": "redirected"})
            self.assertEqual(quoted["quoteId"], "q-307")
            self.assertEqual(json.loads(same_origin_posts[0])["input"]["prompt"], "redirected")

            # Redirect loop terminates with SpicyApiError instead of looping forever.
            with self.assertRaises(client_module.SpicyApiError) as raised:
                client.list_models()
            self.assertEqual(raised.exception.status, 302)

    def test_oversized_response_fails_without_returning_socket_to_pool(self):
        class HugeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header(
                    "Content-Length", str(client_module.MAX_RESPONSE_BYTES + 1024)
                )
                self.end_headers()

            def log_message(self, *args):
                pass

        server, port = start_server(HugeHandler)
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            with self.assertRaisesRegex(client_module.SpicyApiError, "ceiling"):
                client.get_balance()
            self.assertEqual(client._pool.idle_count(), 0)


class StreamingUploadTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

    def test_upload_file_streams_in_bounded_chunks_with_exact_content_length(self):
        file_size = client_module._UPLOAD_CHUNK * 6 + 12345  # > 1.5 MiB across 7 chunks
        payload = os.urandom(file_size)
        expected_sha = hashlib.sha256(payload).hexdigest()
        file_path = os.path.join(self.tempdir.name, "weights.safetensors")
        with open(file_path, "wb") as handle:
            handle.write(payload)

        received: dict[str, object] = {}

        class UploadServer(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                if self.path == "/api/v1/common/upload-url":
                    req = json.loads(raw)
                    received["ticket_req"] = req
                    body = json.dumps({
                        "code": 200,
                        "msg": "success",
                        "data": {
                            "fileId": "fil_stream_1",
                            "key": "spicy://f/fil_stream_1",
                            "uploadUrl": f"http://127.0.0.1:{port}/storage/fil_stream_1",
                            "method": "PUT",
                            "headers": {
                                "Content-Type": req["contentType"],
                                "Content-Length": str(req["bytes"]),
                            },
                            "maxBytes": 2 * 1024 * 1024 * 1024,
                        },
                    }).encode()
                elif self.path == "/api/v1/files/fil_stream_1/commit":
                    body = json.dumps({
                        "code": 200,
                        "msg": "success",
                        "data": {
                            "fileId": "fil_stream_1",
                            "status": "ready",
                            "bytes": file_size,
                            "contentType": "application/octet-stream",
                            "uri": "spicy://f/fil_stream_1",
                        },
                    }).encode()
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self):
                received["put_headers"] = dict(self.headers.items())
                cl = int(self.headers.get("Content-Length", "0"))
                hasher = hashlib.sha256()
                remaining = cl
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    hasher.update(chunk)
                    remaining -= len(chunk)
                received["put_bytes_read"] = cl - remaining
                received["put_sha256"] = hasher.hexdigest()
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server, port = start_server(UploadServer)
        self.addCleanup(stop_server, server)

        read_sizes: list[int] = []
        real_open = builtins.open

        def guarded_open(path, mode="r", *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            if os.fspath(path) == file_path and "rb" in mode:
                return _NoFullReadFile(handle, client_module._UPLOAD_CHUNK, read_sizes)
            return handle

        with (
            mock.patch.object(builtins, "open", side_effect=guarded_open),
            client_module.SpicyClient(
                "test-key",
                base_url=f"http://127.0.0.1:{port}/api/v1",
                max_retries=0,
            ) as client,
        ):
            committed = client.upload_file(file_path)

        self.assertEqual(committed["uri"], "spicy://f/fil_stream_1")
        self.assertEqual(received["ticket_req"], {
            "contentType": "application/octet-stream",
            "bytes": file_size,
        })
        self.assertEqual(received["put_bytes_read"], file_size)
        self.assertEqual(received["put_sha256"], expected_sha)
        put_headers = received["put_headers"]
        self.assertEqual(client_module._header(put_headers, "Content-Length"), str(file_size))
        self.assertIsNone(client_module._header(put_headers, "Authorization"))
        # Must have streamed across multiple bounded chunks, never reading the whole file at once.
        self.assertEqual(len(read_sizes), 7)
        self.assertLessEqual(max(read_sizes), client_module._UPLOAD_CHUNK)
        self.assertEqual(sum(read_sizes), file_size)

    def test_upload_file_rewinds_and_recovers_on_stale_reused_storage_socket(self):
        payload = b"S" * (client_module._UPLOAD_CHUNK + 512)
        expected_sha = hashlib.sha256(payload).hexdigest()
        file_path = os.path.join(self.tempdir.name, "sample.mp4")
        with open(file_path, "wb") as handle:
            handle.write(payload)

        put_attempts = 0
        received_sha = ""

        class DropFirstPutServer(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                if self.path == "/api/v1/common/upload-url":
                    body = json.dumps({
                        "code": 200,
                        "msg": "success",
                        "data": {
                            "fileId": "fil_stale_put",
                            "key": "spicy://f/fil_stale_put",
                            "uploadUrl": f"http://127.0.0.1:{port}/storage/obj",
                            "method": "PUT",
                            "headers": {"Content-Type": "video/mp4"},
                            "maxBytes": 90 * 1024 * 1024,
                        },
                    }).encode()
                else:
                    body = json.dumps({
                        "code": 200,
                        "msg": "success",
                        "data": {"fileId": "fil_stale_put", "uri": "spicy://f/fil_stale_put"},
                    }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self):
                nonlocal put_attempts, received_sha
                put_attempts += 1
                cl = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(cl)
                if put_attempts == 1:
                    # Drop the reused socket without sending a status line.
                    self.close_connection = True
                    return
                received_sha = hashlib.sha256(data).hexdigest()
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server, port = start_server(DropFirstPutServer)
        self.addCleanup(stop_server, server)

        with client_module.SpicyClient(
            "test-key",
            base_url=f"http://127.0.0.1:{port}/api/v1",
            max_retries=0,
        ) as client:
            # Ticket POST opens a keep-alive connection to 127.0.0.1:port, then PUT reuses it,
            # hits RemoteDisconnected, rewinds the seekable file to offset 0, opens a new socket,
            # and finishes cleanly.
            committed = client.upload_file(file_path)

        self.assertEqual(committed["uri"], "spicy://f/fil_stale_put")
        self.assertEqual(put_attempts, 2)
        self.assertEqual(received_sha, expected_sha)


if __name__ == "__main__":
    unittest.main()
