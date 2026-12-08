"""Транспорт BloFin: чтения (GET) идут по одному соединению, а ордера (POST) — по новому каждый раз."""
import http.server
import json
import threading

import pytest
import requests

from app import blofin


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ports = []

    def _answer(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        Handler.ports.append(self.client_address[1])
        body = json.dumps({"code": "0", "data": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    Handler.ports = []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    blofin._local.session = None
    yield f"http://127.0.0.1:{srv.server_address[1]}/x"
    srv.shutdown()
    srv.server_close()


def test_reads_reuse_one_connection(server):
    for _ in range(3):
        status, payload, _h = blofin._requests_transport("GET", server, {}, "", 5)
        assert status == 200 and payload["code"] == "0"
    assert len(set(Handler.ports)) == 1


def test_orders_use_a_fresh_connection_each_time(server):
    for _ in range(3):
        blofin._requests_transport("POST", server, {}, "{}", 5)
    assert len(set(Handler.ports)) == 3


def test_every_thread_has_its_own_session(server):
    seen = []

    def go():
        blofin._requests_transport("GET", server, {}, "", 5)
        seen.append(blofin._local.session)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen[0] is not seen[1] and len(set(Handler.ports)) == 2


def test_a_dropped_pooled_connection_is_retried_on_a_new_one(server, monkeypatch):
    class Broken:
        def request(self, *a, **k):
            raise requests.exceptions.ConnectionError("Connection aborted.")

    blofin._local.session = Broken()
    status, payload, _h = blofin._requests_transport("GET", server, {}, "", 5)
    assert status == 200 and not isinstance(blofin._local.session, Broken)


def test_a_connect_timeout_is_not_retried(server):
    class Slow:
        calls = 0

        def request(self, *a, **k):
            Slow.calls += 1
            raise requests.exceptions.ConnectTimeout("timeout")

    blofin._local.session = Slow()
    with pytest.raises(requests.exceptions.ConnectTimeout):
        blofin._requests_transport("GET", server, {}, "", 5)
    assert Slow.calls == 1 and not Handler.ports
