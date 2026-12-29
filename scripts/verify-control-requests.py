#!/usr/bin/env python3
"""Checks how a real daemon answers control requests over HTTP and HTTPS whose body is late, large or refused, and
that a HEAD gets no body. Every answer has to end cleanly and at once. Takes about 13 seconds, and nearly all of it is
waiting for the body deadline.

Usage: verify-control-requests.py <bdev>
"""

import _ssl
import ctypes
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOST, MIB = "bdev.localhost", 1_048_576


def cpu_seconds(pid):
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return sum(map(int, stat.read_text().rpartition(")")[2].split()[11:13])) / os.sysconf("SC_CLK_TCK")
    used = 0.0
    for part in subprocess.run(["ps", "-o", "time=", "-p", str(pid)], text=True, capture_output=True).stdout.strip().split(":"):
        used = used * 60 + float(part)
    return used


def main(bdev, state):
    def cli(*args, at=state):
        ran = subprocess.run([bdev, *args, "--state-dir", at, "--json"], text=True, capture_output=True, timeout=60)
        assert ran.returncode == 0, ran.stderr
        return json.loads(ran.stdout)

    def health(at):
        with socket.socket(socket.AF_UNIX) as control:
            control.connect(json.loads((at / "discovery.json").read_text())["control_socket"])
            control.sendall(b"GET /v1/health HTTP/1.1\r\nHost: bdev.localhost\r\nConnection: close\r\n\r\n")
            return json.loads(control.makefile("rb").read().partition(b"\r\n\r\n")[2])

    cli("tls", "init")
    try:
        cli("daemon", "start", "--tls")
        ports = health(state)
        token = (state / "control.token").read_text().strip()
        trust = ssl.create_default_context(cafile=str(state / "tls" / "ca.pem"))

        def ask(scheme, method, path, *headers, body=(), host=None):
            """Sends the head and then the parts of the body, a second apart. Returns the status, the
            headers, the body and the seconds from the last sent byte of the head to the end of the answer.
            A connection that breaks off, or TLS that ends without `close_notify`, is an error."""
            port = ports[f"{scheme}_port"]
            with socket.create_connection(("127.0.0.1", port), timeout=20) as conn:
                conn = trust.wrap_socket(conn, server_hostname=HOST, suppress_ragged_eofs=False) if scheme == "https" else conn
                head = [f"{method} {path} HTTP/1.1", f"Host: {host or HOST}:{port}", *headers]
                conn.sendall("\r\n".join([*head, "", ""]).encode())
                began = time.monotonic()
                for i, part in enumerate(body):
                    time.sleep(1 if i else 0)
                    conn.sendall(part)
                data = b""
                while more := conn.recv(65536):
                    data += more
                took = time.monotonic() - began
            assert b"\r\n\r\n" in data, "closed without an answer"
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
            allowed = f"X-Bdev-Control-Token: {token}"
            for more, body, want in (
                ((f"Content-Length: {MIB}",), b"x" * MIB, (403, "INVALID_CONTROL_TOKEN")),
                ((allowed, f"Content-Length: {MIB + 1}"), b"x" * (MIB + 1), (413, "PAYLOAD_TOO_LARGE")),
                ((allowed, "Transfer-Encoding: chunked"), b"%x\r\n%s\r\n0\r\n\r\n" % (MIB, b"x" * MIB),
                 (400, "UNSUPPORTED_TRANSFER_ENCODING")),
            ):
                status, _, text, took = ask(scheme, "POST", "/v1/services/stop", origin(scheme), *more, body=[body])
                assert (status, json.loads(text)["error"]["code"]) == want and took < 2, (want, status, text, took)
            for host, path, want in (("127.0.0.1", "/v1/services/stop", (403, "INVALID_CONTROL_HOST")),
                                     ("p-none.bdev.localhost", "/save", (404, "ROUTE_NOT_FOUND"))):
                status, _, text, took = ask(scheme, "POST", path, f"Content-Length: {MIB}", body=[b"x" * MIB], host=host)
                assert (status, json.loads(text)["error"]["code"]) == want and took < 2, (host, status, text, took)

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
            # The control API takes no HEAD yet, so a request that may ask gets a 405.
            for path, more, want in (("/v1/state", (), 403), ("/v1/health", (), 405),
                                     ("/v1/state", (f"X-Bdev-Control-Token: {token}",), 405)):
                status, fields, text, _ = ask(scheme, "HEAD", path, *more)
                assert status == want and text == "" and int(fields["content-length"]) > 0, (path, status, fields, text)
            status, fields, text, _ = ask(scheme, "HEAD", "/", host="p-none.bdev.localhost")
            assert status == 404 and text == "" and int(fields["content-length"]) > 0, (status, fields, text)

        def other_host(scheme):
            for host in ("127.0.0.1", "localhost", "a.b.bdev.localhost"):
                for path, want in (("/", (404, "ROUTE_NOT_FOUND")), ("/v1/state", (403, "INVALID_CONTROL_HOST"))):
                    status, _, text, _ = ask(scheme, "GET", path, host=host)
                    assert (status, json.loads(text)["error"]["code"]) == want, (host, path, status, text)

        def late_while_suspended(_scheme):
            """The daemon is suspended past the deadline. Part of the body arrives in time, which ends its wait for events, and
            the rest too late. When it wakes it finds the whole body and still does nothing with it. This needs a daemon of
            its own."""
            own = state.with_name("suspended")
            cli("daemon", "start", at=own)
            try:
                pid, port = json.loads((own / "daemon.lock").read_text())["pid"], health(own)["http_port"]
                with socket.create_connection(("127.0.0.1", port), timeout=20) as conn:
                    conn.sendall("\r\n".join([
                        "POST /v1/services/stop HTTP/1.1", f"Host: {HOST}:{port}", f"Origin: http://{HOST}:{port}",
                        f"X-Bdev-Control-Token: {(own / 'control.token').read_text().strip()}", "Content-Length: 17", "", '{"target":',
                    ]).encode())
                    time.sleep(0.5)
                    os.kill(pid, signal.SIGSTOP)
                    try:
                        conn.sendall(b'"no')
                        time.sleep(10)
                        conn.sendall(b'ne"}')
                    finally:
                        os.kill(pid, signal.SIGCONT)
                    text = conn.makefile("rb").read().decode()
                assert " 408 " in text and "REQUEST_BODY_TIMEOUT" in text, text
            finally:
                cli("daemon", "stop", at=own)

        def cpu_after_key_updates(head, seconds, read_again):
            """The CPU time that the daemon uses in 0.8 s, once a client that asked for new TLS keys for `seconds` after
            `head` is quiet. The client reads the replies at the end or not at all. Python cannot ask for new keys, so
            this calls the OpenSSL that Python uses."""
            openssl = ctypes.CDLL(_ssl.__file__)
            for name in ("TLS_client_method", "SSL_CTX_new", "SSL_new"):
                getattr(openssl, name).restype = ctypes.c_void_p
            port, pid = ports["https_port"], json.loads((state / "daemon.lock").read_text())["pid"]
            with socket.socket() as conn:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                conn.connect(("127.0.0.1", port))
                tls = ctypes.c_void_p(openssl.SSL_new(ctypes.c_void_p(openssl.SSL_CTX_new(ctypes.c_void_p(openssl.TLS_client_method())))))
                openssl.SSL_ctrl(tls, 55, 0, HOST.encode())  # The server name.
                openssl.SSL_set_fd(tls, conn.fileno())
                assert openssl.SSL_connect(tls) == 1
                openssl.SSL_write(tls, head.encode(), len(head))
                used = []

                def watch():
                    time.sleep(seconds + 0.2)
                    end = time.monotonic() + 0.3
                    while read_again and time.monotonic() < end:
                        try:
                            assert conn.recv(65536, socket.MSG_DONTWAIT), "the daemon closed the connection"
                        except BlockingIOError:
                            time.sleep(0.01)
                    before = cpu_seconds(pid)
                    time.sleep(0.8)
                    used.append(cpu_seconds(pid) - before)

                watcher = threading.Thread(target=watch)
                watcher.start()
                until = time.monotonic() + seconds
                while time.monotonic() < until and openssl.SSL_key_update(tls, 1) == 1 and openssl.SSL_do_handshake(tls) == 1:
                    if openssl.SSL_write(tls, b"x", 1) != 1:
                        break
                watcher.join()
            assert used and used[0] < 0.4, f"the daemon used {used} s of CPU time in 0.8 s"

        def key_updates(scheme):
            """During a refused upload, by a client that reads nothing back."""
            cpu_after_key_updates(f"POST /v1/services/stop HTTP/1.1\r\nHost: {HOST}:{ports['https_port']}\r\n{origin(scheme)}\r\n"
                                  f"Content-Length: {MIB}\r\n\r\n", 0.8, False)

        def key_updates_while_it_runs(scheme):
            """During a start. The replies fill the connection, and then the client reads them, so the daemon can write again."""
            repo = state.with_name("repo")
            subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
            subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                            "--allow-empty", "-m", "x"], check=True)
            body = json.dumps({"cwd": str(repo), "adapter": "custom", "ready_timeout_ms": 10_000, "command": [sys.executable, "-c", "import time; time.sleep(60)"]})
            cpu_after_key_updates(f"POST /v1/services/run HTTP/1.1\r\nHost: {HOST}:{ports['https_port']}\r\n{origin(scheme)}\r\n"
                                  f"X-Bdev-Control-Token: {token}\r\nContent-Length: {len(body)}\r\n\r\n{body}", 1.5, True)

        failed = 0
        schemes = ("http", "https") if ssl.HAS_TLSv1_3 else ("http",)
        if not ssl.HAS_TLSv1_3:
            assert os.environ.get("CI") != "true", "this Python has no TLS 1.3"
            print("SKIP https: this Python has no TLS 1.3", flush=True)
        cases = [(scheme, case) for scheme in schemes
                 for case in (refused_first, refused_during_upload, late_body, whole_body, head, other_host)]
        cases.append(("http", late_while_suspended))
        # The last two measure the daemon, so they run alone.
        for together in (cases, *([("https", case)] for case in (key_updates, key_updates_while_it_runs) if "https" in schemes)):
            with ThreadPoolExecutor(7) as pool:
                for scheme, case, job in [(scheme, case, pool.submit(case, scheme)) for scheme, case in together]:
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
