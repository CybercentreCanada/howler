import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, Mock

import pytest
import requests
from urllib3.exceptions import ReadTimeoutError

from howler.common.exceptions import RecoverableError
from howler.odm.models.config import AITriage
from howler.services import ai_service as transport

OK = {"choices": [{"message": {"content": "opinion"}}]}


@pytest.fixture
def provider(monkeypatch):
    session = MagicMock()
    session.__enter__.return_value = session
    factory = Mock(return_value=session)
    monkeypatch.setattr(transport.requests, "Session", factory)
    session.post.side_effect = lambda _endpoint, **kwargs: kwargs["hooks"]["response"](session.reply)
    return session, factory


def reply(session, payload, status=200, *, chunks=None):
    session.reply = MagicMock(status_code=status)
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def iter_content(chunk_size):
        session.reply.chunk_size = chunk_size
        if chunks is not None:
            return iter(chunks)
        return (body[start : start + chunk_size] for start in range(0, len(body), chunk_size))

    session.reply.iter_content.side_effect = iter_content
    session.reply.__enter__.return_value = session.reply
    return session.reply


def generate(*, prompt="Conservative system prompt", alert=None, token="qa-access-token", timeout=30, **settings):
    config = AITriage(
        enabled=True,
        endpoint="https://ai.invalid/chat",
        model="qa-model",
        headers={"X-Provider-Key": "private-key"},
        timeout_seconds=timeout,
        **settings,
    )
    return transport.generate(config, token, prompt, {"event": "alert"} if alert is None else alert)


def test_success_preserves_request_security_and_cleans_up(provider, monkeypatch):
    session, factory = provider
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid")
    response = reply(session, {"choices": [{"message": {"content": "  Conservative opinion  "}}]})

    assert generate() == "Conservative opinion"

    args, kwargs = session.post.call_args
    assert args == ("https://ai.invalid/chat",)
    assert kwargs["headers"] == {
        "X-Provider-Key": "private-key",
        "Authorization": "Bearer qa-access-token",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    assert kwargs["json"] == {
        "model": "qa-model",
        "messages": [
            {"role": "system", "content": "Conservative system prompt"},
            {"role": "user", "content": '{"event":"alert"}'},
        ],
        "stream": False,
    }
    assert (kwargs["allow_redirects"], kwargs["stream"], kwargs["timeout"]) == (False, True, (10, 30))
    assert session.trust_env is False
    factory.assert_called_once_with()
    session.__exit__.assert_called_once()
    response.__exit__.assert_called_once()
    response.json.assert_not_called()
    assert response.chunk_size == transport.AI_RESPONSE_CHUNK_SIZE


@pytest.mark.parametrize(
    ("api_key", "token", "sent"),
    [("provider-secret", None, "provider-secret"), ("provider-secret", "incoming-token", "provider-secret")],
)
def test_provider_api_key_takes_precedence_over_incoming_token(provider, api_key, token, sent):
    session, _ = provider
    reply(session, OK)

    assert generate(api_key=api_key, token=token) == "opinion"

    assert session.post.call_args.kwargs["headers"]["Authorization"] == f"Bearer {sent}"
    assert "incoming-token" not in repr(session.post.call_args)


def test_connect_timeout_is_bounded_by_configured_timeout(provider):
    session, _ = provider
    reply(session, OK)

    generate(timeout=3)

    assert session.post.call_args.kwargs["timeout"] == (3, 3)


def test_unconfigured_provider_or_credential_never_contacts_provider(provider):
    _, factory = provider
    with pytest.raises(transport.AITransportError, match="provider credential"):
        generate(token=None)
    with pytest.raises(transport.AITransportError, match="not configured"):
        transport.generate(AITriage(model="m"), "token", "prompt", {})

    factory.assert_not_called()


@pytest.mark.parametrize(
    ("status", "reason"),
    [(401, "authorization token"), (403, "authorization token"), (503, "HTTP 503"), (302, "HTTP 302")],
)
def test_http_errors_do_not_read_or_expose_provider_details(provider, status, reason):
    session, _ = provider
    response = reply(session, {"error": "private provider detail"}, status)

    with pytest.raises(transport.AITransportError, match=reason) as error:
        generate()

    assert "private provider detail" not in str(error.value)
    response.iter_content.assert_not_called()
    response.json.assert_not_called()
    response.close.assert_called_once()
    session.__exit__.assert_called_once()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (requests.exceptions.ConnectTimeout("provider-secret"), "timed out"),
        (requests.exceptions.ReadTimeout("provider-secret"), "timed out"),
        (requests.exceptions.ConnectionError(ReadTimeoutError(None, "/chat", "provider-secret")), "timed out"),
        (requests.exceptions.ConnectionError("provider-secret"), "temporarily unavailable"),
        (requests.exceptions.RequestException("provider-secret"), "temporarily unavailable"),
        (requests.exceptions.JSONDecodeError("invalid", "", 0), "invalid response"),
    ],
)
@pytest.mark.parametrize("raised_by", ["post", "body"])
def test_network_failure_is_safe_and_cleans_up(provider, failure, reason, raised_by):
    session, _ = provider
    response = reply(session, None)
    if raised_by == "post":
        session.post.side_effect = failure
    else:
        response.iter_content.side_effect = failure

    with pytest.raises(transport.AITransportError, match=reason) as error:
        generate()

    assert "provider-secret" not in str(error.value)
    session.__exit__.assert_called_once()


@pytest.mark.parametrize("payload", [[], {}, {"choices": [None]}, {"choices": [{"message": {"content": " "}}]}])
def test_invalid_provider_responses_are_rejected(provider, payload):
    session, _ = provider
    reply(session, payload)

    with pytest.raises(transport.AITransportError, match="invalid format"):
        generate()


def test_large_response_is_accepted(provider):
    session, _ = provider
    reply(session, {"choices": [{"message": {"content": "x" * 100_001}}]})

    assert len(generate()) == 100_001


def test_response_limit_accepts_exact_byte_boundary(provider):
    session, _ = provider
    body = json.dumps(OK, separators=(",", ":")).encode("utf-8")
    response = reply(session, body)

    assert generate(max_response_bytes=len(body)) == "opinion"

    assert response.chunk_size == transport.AI_RESPONSE_CHUNK_SIZE
    response.json.assert_not_called()


def test_response_limit_counts_cumulative_chunks_and_stops_before_decoding(provider, monkeypatch):
    session, _ = provider
    response = reply(session, b"unused")
    chunks = [b"123456", b"78901", b"not read"]
    read_chunks = []

    def iter_chunks(chunk_size):
        response.chunk_size = chunk_size
        for chunk in chunks:
            read_chunks.append(chunk)
            yield chunk

    response.iter_content.side_effect = iter_chunks
    decoder = Mock(wraps=json.loads)
    monkeypatch.setattr(transport.json, "loads", decoder)

    with pytest.raises(transport.AITransportError, match="response exceeded the size limit") as error:
        generate(max_response_bytes=10)

    assert "unused" not in str(error.value)
    assert read_chunks == chunks[:2]
    assert response.chunk_size == transport.AI_RESPONSE_CHUNK_SIZE
    decoder.assert_not_called()
    response.__exit__.assert_called_once()
    session.__exit__.assert_called_once()


def test_response_limit_counts_multibyte_utf8_as_encoded_bytes(provider):
    session, _ = provider
    body = json.dumps({"choices": [{"message": {"content": "😀"}}]}, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    response = reply(session, body)

    assert generate(max_response_bytes=len(body)) == "😀"

    response.iter_content.reset_mock()
    with pytest.raises(transport.AITransportError, match="response exceeded the size limit"):
        generate(max_response_bytes=len(body) - 1)
    response.json.assert_not_called()


@pytest.mark.parametrize("body", [b'{"choices":', b"\xff"], ids=["malformed-json", "invalid-encoding"])
def test_malformed_json_and_invalid_encoding_are_safe_and_cleaned_up(provider, body):
    session, _ = provider
    response = reply(session, body)

    with pytest.raises(transport.AITransportError, match="invalid response") as error:
        generate()

    assert str(error.value) == "Provider returned an invalid response"
    response.json.assert_not_called()
    response.__exit__.assert_called_once()
    session.__exit__.assert_called_once()


@pytest.mark.parametrize(
    ("prompt", "alert", "limit", "allowed"),
    [
        ("x" * 10, {}, 12, True),
        ("x" * 11, {}, 12, False),
        ("😀" * 3, {}, 14, True),
        ("😀" * 3 + "x", {}, 14, False),
        ("", {"e": "😀" * 3}, 20, True),
        ("", {"e": "😀" * 4}, 20, False),
    ],
    ids=["ascii-at", "ascii-over", "utf8-at", "utf8-over", "alert-at", "alert-over"],
)
def test_input_limit_counts_utf8_bytes_of_prompt_and_alert_content(provider, prompt, alert, limit, allowed):
    session, factory = provider
    reply(session, OK)

    if allowed:
        assert generate(prompt=prompt, alert=alert, max_input_bytes=limit) == "opinion"
        assert json.loads(session.post.call_args.kwargs["json"]["messages"][1]["content"]) == alert
    else:
        with pytest.raises(transport.AITransportError, match="input exceeded the size limit"):
            generate(prompt=prompt, alert=alert, max_input_bytes=limit)
        factory.assert_not_called()


def test_reading_stops_at_the_deadline_while_the_provider_keeps_sending(provider, monkeypatch):
    session, _ = provider
    now = [0.0]
    monkeypatch.setattr(transport.time, "monotonic", lambda: now[0])

    def drip():
        for chunk in (b'{"choices":', b"[]}"):
            now[0] += 6
            yield chunk

    reply(session, OK, chunks=drip())

    with pytest.raises(transport.AITransportError, match="Provider response timed out"):
        transport.generate(AITriage(endpoint="https://ai.invalid/chat", model="m"), "token", "prompt", {}, deadline=10)


@pytest.mark.parametrize("slow_headers", [False, True], ids=["slow body", "slow headers"])
def test_deadline_interrupts_a_small_response_sent_one_byte_at_a_time(slow_headers):
    body = json.dumps(OK).encode()
    headers = f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode()

    class Trickle(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if not slow_headers:
                self.wfile.write(headers)
            try:
                for byte in headers + body if slow_headers else body:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                # The client shuts down the connection at its deadline, which is what the test expects
                return

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Trickle) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        settings = AITriage(endpoint=f"http://127.0.0.1:{server.server_address[1]}/chat", model="m", timeout_seconds=5)
        start = time.monotonic()
        try:
            # Each byte restarts the socket timeout, and the whole response fits in a single read
            with pytest.raises(transport.AITransportError, match="Provider response timed out"):
                transport.generate(settings, "token", "prompt", {}, deadline=start + 0.5)
            assert time.monotonic() - start < 2
        finally:
            server.shutdown()


def test_connections_opened_as_the_deadline_passes_are_shut_down():
    # The server only needs to accept the connection, which its listening socket does without serving it
    with ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler) as server:
        adapter = transport._DeadlineAdapter(time.monotonic())
        adapter.timer.join()
        conn = adapter.poolmanager.connection_from_url(f"http://127.0.0.1:{server.server_address[1]}")._new_conn()
        try:
            conn.connect()
            conn.sock.settimeout(1)
            assert conn.sock.recv(1) == b""
        finally:
            conn.close()
            adapter.close()


def test_deadline_bounds_a_slow_name_resolution(monkeypatch):
    resolved = threading.Event()
    getaddrinfo = socket.getaddrinfo
    # Socket timeouts don't apply to name resolution, which happens before the socket exists
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *args, **kwargs: resolved.wait(5) and getaddrinfo(*args, **kwargs)
    )
    settings = AITriage(endpoint="http://127.0.0.1:9/chat", model="m", timeout_seconds=5)
    start = time.monotonic()
    try:
        with pytest.raises(transport.AITransportError, match="Provider response timed out"):
            transport.generate(settings, "token", "prompt", {}, deadline=start + 0.5)
        assert time.monotonic() - start < 2
    finally:
        resolved.set()


def test_calls_stuck_past_their_deadline_hold_up_neither_later_calls_nor_shutdown(monkeypatch):
    monkeypatch.setattr(transport, "_BACKGROUND_SLOTS", threading.BoundedSemaphore(41))
    released = threading.Event()
    try:
        # More stuck calls than a thread pool's default size, as when name resolution hangs for every request
        for _ in range(40):
            with pytest.raises(TimeoutError):
                transport._within_deadline(time.monotonic(), released.wait, 10)
        assert transport._within_deadline(time.monotonic() + 1, lambda: "answer") == "answer"
        assert all(thread.daemon for thread in threading.enumerate() if thread.name == "ai-background")
    finally:
        released.set()


def test_calls_are_refused_while_too_many_earlier_calls_have_not_ended(monkeypatch):
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(transport, "_BACKGROUND_SLOTS", slots)
    released = threading.Event()
    try:
        for _ in range(2):
            with pytest.raises(TimeoutError):
                transport._within_deadline(time.monotonic(), released.wait, 10)
        with pytest.raises(RecoverableError, match="Too many AI requests are still in progress"):
            transport._within_deadline(time.monotonic() + 1, lambda: "answer")
    finally:
        released.set()

    # Capacity is given back only once the stuck calls end
    assert all(slots.acquire(timeout=5) for _ in range(2))
