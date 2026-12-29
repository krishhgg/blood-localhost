#!/usr/bin/env python3
"""Checks how a real daemon answers control requests over HTTP and HTTPS whose body is late, large or refused, and
that a HEAD gets no body. Takes about 11 seconds, and nearly all of it is waiting for the body deadline.

Usage: verify-control-requests.py <bdev>
"""

import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOST, MIB = "bdev.localhost", 1_048_576


def main(bdev, state):
    def cli(*args):
        ran = subprocess.run([bdev, *args, "--state-dir", state, "--json"], text=True, capture_output=True, timeout=60)
        assert ran.returncode == 0, ran.stderr
        return json.loads(ran.stdout)

    cli("tls", "init")
    try:
        cli("daemon", "start", "--tls")
        with socket.socket(socket.AF_UNIX) as control:
            control.connect(json.loads((state / "discovery.json").read_text())["control_socket"])
            control.sendall(b"GET /v1/health HTTP/1.1\r\nHost: bdev.localhost\r\nConnection: close\r\n\r\n")
            ports = json.loads(control.makefile("rb").read().partition(b"\r\n\r\n")[2])
        token = (state / "control.token").read_text().strip()
        trust = ssl.create_default_context(cafile=str(state / "tls" / "ca.pem"))

        def ask(scheme, method, path, *headers, body=(), host=None):
            """Sends the head and then the parts of the body, a second apart. Returns the status, the
            headers, the body and the seconds from the last sent byte of the head to the answer."""
            port = ports[f"{scheme}_port"]
            with socket.create_connection(("127.0.0.1", port), timeout=20) as conn:
                conn = trust.wrap_socket(conn, server_hostname=HOST) if scheme == "https" else conn
                head = [f"{method} {path} HTTP/1.1", f"Host: {host or HOST}:{port}", *headers]
                conn.sendall("\r\n".join([*head, "", ""]).encode())
                began = time.monotonic()
                for i, part in enumerate(body):
                    time.sleep(1 if i else 0)
                    conn.sendall(part)
                data = b""
                while b"\r\n\r\n" not in data:
                    more = conn.recv(65536)
                    assert more, "closed without an answer"
                    data += more
                took = time.monotonic() - began
                while more := conn.recv(65536):
                    data += more
            head, _, rest = data.partition(b"\r\n\r\n")
            fields = dict(line.lower().split(": ", 1) for line in head.decode().split("\r\n")[1:])
            return int(head.split()[1]), fields, rest.decode(), took

        def origin(scheme):
            return f"Origin: {scheme}://{HOST}:{ports[f'{scheme}_port']}"

        def refused_first(scheme):
            """The wrong token is the answer, before the body, its size or its encoding."""
            for size in ("Content-Length: 900000", f"Content-Length: {MIB * 9}", "Transfer-Encoding: chunked"):
                status, _, text, took = ask(scheme, "POST", "/v1/services/stop", origin(scheme), size)
                assert status == 403 and "INVALID_CONTROL_TOKEN" in text and took < 1, (size, status, text, took)

        def refused_during_upload(scheme):
            for more, size, want in (((), MIB, "INVALID_CONTROL_TOKEN"), ((f"X-Bdev-Control-Token: {token}",), MIB + 1,
                                                                         "PAYLOAD_TOO_LARGE")):
                got = ask(scheme, "POST", "/v1/services/stop", origin(scheme), *more, f"Content-Length: {size}",
                          body=[b"x" * size])
                assert want in got[2], got

        def late_body(scheme):
            """A byte each second does not extend the deadline of ten seconds."""
            status, _, text, took = ask(scheme, "POST", "/v1/services/stop", origin(scheme), f"X-Bdev-Control-Token: {token}",
                                        "Content-Length: 500", body=[b"{"] + [b" "] * 5)
            assert status == 408 and "REQUEST_BODY_TIMEOUT" in text and 9 < took < 12, (status, text, took)

        def whole_body(scheme):
            """A body in two parts, a second apart, still reaches the daemon."""
            body = [b'{"target":', b'"none"}']
            status, _, text, _ = ask(scheme, "POST", "/v1/services/stop", origin(scheme), f"X-Bdev-Control-Token: {token}",
                                     f"Content-Length: {sum(map(len, body))}", body=body)
            assert status == 404 and "error" in json.loads(text), (status, text)

        def head(scheme):
            for path, more in (("/v1/state", ()), ("/v1/health", ()), ("/v1/state", (f"X-Bdev-Control-Token: {token}",))):
                _, fields, text, _ = ask(scheme, "HEAD", path, *more)
                assert text == "" and int(fields["content-length"]) > 0, (path, fields, text)
            _, fields, text, _ = ask(scheme, "HEAD", "/", host="p-none.bdev.localhost")
            assert text == "" and int(fields["content-length"]) > 0, (fields, text)

        def other_host(scheme):
            for host in ("127.0.0.1", "localhost", "a.b.bdev.localhost"):
                for path, want in (("/", (404, "ROUTE_NOT_FOUND")), ("/v1/state", (403, "INVALID_CONTROL_HOST"))):
                    status, _, text, _ = ask(scheme, "GET", path, host=host)
                    assert (status, json.loads(text)["error"]["code"]) == want, (host, path, status, text)

        failed = 0
        schemes = ("http", "https") if ssl.HAS_TLSv1_3 else ("http",)
        if not ssl.HAS_TLSv1_3:
            assert os.environ.get("CI") != "true", "this Python has no TLS 1.3"
            print("SKIP https: this Python has no TLS 1.3", flush=True)
        cases = [(scheme, case) for scheme in schemes
                 for case in (refused_first, refused_during_upload, late_body, whole_body, head, other_host)]
        with ThreadPoolExecutor(6) as pool:
            for scheme, case, job in [(scheme, case, pool.submit(case, scheme)) for scheme, case in cases]:
                try:
                    job.result()
                    print("PASS", scheme, case.__name__, flush=True)
                except Exception as err:  # Report every case before failing.
                    failed += 1
                    print("FAIL", scheme, case.__name__, type(err).__name__, str(err).replace(token, "<token>"), flush=True)
    finally:
        cli("daemon", "stop")
    return 1 if failed else 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with tempfile.TemporaryDirectory(prefix="bdev-control-", dir="/tmp") as tmp:
        sys.exit(main(str(Path(sys.argv[1]).resolve()), Path(tmp).resolve() / "state"))
