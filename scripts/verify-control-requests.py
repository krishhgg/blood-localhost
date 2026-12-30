#!/usr/bin/env python3
"""Checks how a real daemon answers control requests over HTTP and HTTPS whose body is late, large or refused, and
that a HEAD gets no body. Every answer has to end cleanly and at once. Then clients ask for new TLS keys without reading
the replies, at every stage of a request. Takes about a minute.

Usage: verify-control-requests.py <bdev> [case ...]
"""

import _ssl
import ctypes
import fcntl
import json
import os
import select
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOST, MIB = "bdev.localhost", 1_048_576


UPLOAD = """import http.server, os, socketserver
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.headers.get("Transfer-Encoding"):
            while size := int(self.rfile.readline(), 16):
                self.rfile.read(size + 2)
        self.rfile.read(size)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
    do_POST = do_GET
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""

# Takes a WebSocket and, without any framing, sends the first five bytes back in capitals. Then it ends the connection.
ECHO = """import base64, hashlib, http.server, os, socketserver
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        key = self.headers.get("Sec-WebSocket-Key")
        self.send_response(101 if key else 200)
        if key:
            accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_header("Connection", "Upgrade")
            self.send_header("Upgrade", "websocket")
            self.send_header("Sec-WebSocket-Accept", accept)
        else:
            self.send_header("Content-Length", "0")
        self.end_headers()
        if key:
            self.wfile.write(self.rfile.read(5).upper())
            self.close_connection = True
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), App).serve_forever()
"""


def cpu_seconds(pid):
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return sum(map(int, stat.read_text().rpartition(")")[2].split()[11:13])) / os.sysconf("SC_CLK_TCK")
    used = 0.0
    for part in subprocess.run(["ps", "-o", "time=", "-p", str(pid)], text=True, capture_output=True).stdout.strip().split(":"):
        used = used * 60 + float(part)
    return used


def resident_mib(pid):
    ran = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], text=True, capture_output=True, check=True)
    return int(ran.stdout) / 1024


class Tls:
    """A TLS client that can ask for new keys, which Python's own cannot. It calls the OpenSSL that Python uses. What it
    writes stays in `out` until the daemon takes it."""

    def __init__(self, port, name):
        self.ssl = ctypes.CDLL(_ssl.__file__)
        for one in ("TLS_client_method", "SSL_CTX_new", "SSL_new", "BIO_new", "BIO_s_mem"):
            getattr(self.ssl, one).restype = ctypes.c_void_p
        context = ctypes.c_void_p(self.ssl.SSL_CTX_new(ctypes.c_void_p(self.ssl.TLS_client_method())))
        self.tls = ctypes.c_void_p(self.ssl.SSL_new(context))
        self.came, self.goes = (ctypes.c_void_p(self.ssl.BIO_new(ctypes.c_void_p(self.ssl.BIO_s_mem()))) for _ in range(2))
        self.ssl.SSL_set_bio(self.tls, self.came, self.goes)
        self.ssl.SSL_ctrl(self.tls, 55, 0, name.encode())  # The server name.
        self.out, self.said, self.done, self.spaces = b"", b"", False, 0
        self.conn = socket.socket()
        self.conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        self.conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        self.conn.connect(("127.0.0.1", port))
        self.conn.setblocking(False)
        until = time.monotonic() + 10
        while self.ssl.SSL_connect(self.tls) != 1:
            assert time.monotonic() < until, "no TLS handshake"
            self.step(0.1, True)
        self.step(0, True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.conn.close()

    def write(self, data):
        assert not data or self.ssl.SSL_write(self.tls, data, len(data)) == len(data)

    def ask_for_keys(self, wants_reply=True):
        """Changes the keys for what the client writes, and asks the daemon to do the same if it `wants_reply`."""
        assert self.ssl.SSL_key_update(self.tls, int(wants_reply)) == 1 and self.ssl.SSL_do_handshake(self.tls) == 1

    def step(self, seconds, reads):
        """Waits up to `seconds`, then sends and, if it `reads`, receives what is possible. Whether anything moved."""
        room = ctypes.create_string_buffer(65536)
        while (n := self.ssl.BIO_read(self.goes, room, len(room))) > 0:
            self.out += room.raw[:n]
        came, goes, _ = select.select([self.conn] if reads else [], [self.conn] if self.out else [], [], seconds)
        if goes:
            self.out = self.out[self.conn.send(self.out):]
        if came:
            data = self.conn.recv(65536)
            assert data or self.done, "the daemon closed the connection"
            self.ssl.BIO_write(self.came, data, len(data))
        return bool(came or goes)

    def talk(self, seconds):
        """Sends and reads until the daemon says that its answer is complete, or for `seconds`. Returns what it said."""
        until, room = time.monotonic() + seconds, ctypes.create_string_buffer(65536)
        while not self.done and time.monotonic() < until:
            self.step(0.05, True)
            while (n := self.ssl.SSL_read(self.tls, room, len(room))) > 0:
                self.said += room.raw[:n]
            self.done = bool(self.ssl.SSL_get_shutdown(self.tls) & 2)
        return self.said.decode()

    def unread(self):
        """How many bytes from the daemon wait in the client's receive buffer."""
        return struct.unpack("i", fcntl.ioctl(self.conn, termios.FIONREAD, bytes(4)))[0]

    def ask_100(self):
        """The daemon ends a connection that asks for new keys more than 32 times in a row, so a space follows every 16.
        More spaces would fill a request head, whose limit is 64 KiB, before the replies fill the connection."""
        for n in range(100):
            self.ask_for_keys()
            if n % 16 == 15 or n == 99:
                self.write(b" ")
                self.spaces += 1

    def flood(self, most, seconds, ready=0):
        """Sends what is written and asks for new keys, and reads nothing, until the daemon has taken no more for a second.
        Returns how many requests it was given, or `None` if it never stopped. `ready` of them are there already."""
        until = time.monotonic() + seconds
        for i in range(ready, most, 100):
            if time.monotonic() > until:
                return None
            while self.step(1, False) and self.out:
                pass
            if self.out:
                return i
            self.ask_100()
        return None


def main(bdev, state):
    def cli(*args, at=state):
        more = ("--state-dir", at, "--json") if at else ()
        ran = subprocess.run([bdev, *args, *more], text=True, capture_output=True, timeout=60)
        assert ran.returncode == 0, ran.stderr
        return json.loads(ran.stdout)

    def health(at):
        with socket.socket(socket.AF_UNIX) as control:
            control.settimeout(10)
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
            the rest too late. When it wakes it finds the whole body and still does nothing with it. A second request comes as
            a whole meanwhile. Its time begins only when the daemon reads it, so it is carried out. This needs a daemon of its
            own."""
            own = state.with_name("suspended")
            cli("daemon", "start", at=own)
            try:
                pid, port = json.loads((own / "daemon.lock").read_text())["pid"], health(own)["http_port"]
                with (socket.create_connection(("127.0.0.1", port), timeout=20) as conn,
                      socket.create_connection(("127.0.0.1", port), timeout=20) as other):
                    begin = "\r\n".join([
                        "POST /v1/services/stop HTTP/1.1", f"Host: {HOST}:{port}", f"Origin: http://{HOST}:{port}",
                        f"X-Bdev-Control-Token: {(own / 'control.token').read_text().strip()}", "Content-Length: 17", "", '{"target":',
                    ]).encode()
                    conn.sendall(begin)
                    time.sleep(0.5)
                    os.kill(pid, signal.SIGSTOP)
                    try:
                        other.sendall(begin + b'"none"}')
                        conn.sendall(b'"no')
                        time.sleep(10)
                        conn.sendall(b'ne"}')
                    finally:
                        os.kill(pid, signal.SIGCONT)
                    text, whole = (one.makefile("rb").read().decode() for one in (conn, other))
                assert " 408 " in text and "REQUEST_BODY_TIMEOUT" in text, text
                assert " 404 " in whole and "TARGET_NOT_FOUND" in whole, whole
            finally:
                cli("daemon", "stop", at=own)

        def daemon_pid():
            return json.loads((state / "daemon.lock").read_text())["pid"]

        def quiet(what, seconds=0.8):
            """The daemon has nothing to do now."""
            before = cpu_seconds(daemon_pid())
            time.sleep(seconds)
            used = cpu_seconds(daemon_pid()) - before
            print(f"     {what}: {used / seconds * 100:.0f} % of a core", flush=True)
            assert used < seconds / 2, f"{what}: the daemon used {used:.2f} s of CPU time in {seconds} s"

        def repo(name):
            path = state.with_name(name)
            subprocess.run(["git", "init", "-q", "-b", "main", path], check=True)
            subprocess.run(["git", "-C", path, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                            "--allow-empty", "-m", "x"], check=True)
            return path

        def head_of(method, path, *more, host=HOST):
            return "\r\n".join([f"{method} {path} HTTP/1.1", f"Host: {host}:{ports['https_port']}", *more, "", ""]).encode()

        def fill(what, client, first):
            """The client sends `first`, asks for new keys and reads no reply until the daemon stops reading. Proves that the
            replies fill the connection, and that this alone stopped it. Returns when the request began."""
            # Making them takes most of the time on a busy machine, so it happens before the request begins.
            ready = 60_000 if sys.platform == "linux" else 30_000
            client.write(first)
            for _ in range(ready // 100):
                client.ask_100()
            before = resident_mib(daemon_pid())
            began = time.monotonic()
            # The body has to be there after 10 s and the start answers after 12 s, so the flood ends before.
            taken = client.flood(MIB - 100, 6, ready)
            took, grown = time.monotonic() - began, resident_mib(daemon_pid()) - before
            print(f"     {what}: {taken} key updates taken in {took:.1f} s, {grown:.1f} MiB more memory", flush=True)
            assert taken is not None, f"the daemon still took key updates when the {took:.1f} s of the flood were over"
            assert len(first) + client.spaces < 60_000, f"{client.spaces} bytes sent, so a size limit may have stopped it"
            unread = client.unread()
            assert unread > 1000, f"the daemon stopped, but only {unread} bytes of its replies wait to be read"
            assert grown < 8, f"{grown:.1f} MiB more memory"
            quiet(f"{what}, no reply read")
            # Nothing moved in that time.
            assert not client.step(0, False) and client.out and client.unread() == unread, "the connection was not stuck"
            return began

        def key_updates(scheme):
            """A client asks for new keys and reads no reply, at each stage of a request. The daemon stops reading, so neither
            its memory nor its CPU time grows. Once the client reads again its request goes on."""
            allowed = (origin(scheme), f"X-Bdev-Control-Token: {token}")
            start = json.dumps({"cwd": str(repo("repo")), "adapter": "custom", "ready_timeout_ms": 12_000,
                                "command": [sys.executable, "-c", "import time; time.sleep(60)"]}).encode()
            # An app that reads a whole upload and then answers.
            app = cli("run", "--cwd", str(repo("upload")), "--adapter", "custom", "--state-dir", str(state), "--json", "--",
                      sys.executable, "-c", UPLOAD, at=None)["host"]
            size = f"Content-Length: {MIB}"
            stages = {
                "head": (head_of("GET", "/v1/health")[:-2] + b"X-Pad: ", b"\r\n\r\n", " 200 "),
                "body": (head_of("POST", "/v1/services/stop", *allowed, size) + b'{"target":"none"}', MIB - 17, " 404 "),
                "upload": (head_of("POST", "/", size, "Connection: close", host=app), MIB, " 200 "),
                # One chunk of a MiB.
                "chunked": (head_of("POST", "/", "Transfer-Encoding: chunked", "Connection: close", host=app) + b"100000\r\n", MIB, " 200 "),
                "start": (head_of("POST", "/v1/services/run", *allowed, f"Content-Length: {len(start)}") + start, b"", " 503 "),
            }
            bad = []
            for stage, (first, rest, want) in stages.items():
                with Tls(ports["https_port"], HOST) as client:
                    try:
                        began = fill(stage, client, first)
                        # The time limits of the body and the start were still running.
                        assert time.monotonic() - began < 10, "too slow: the time limit of the request was over"
                        client.talk(0.5)
                        assert not client.said, f"answered before the request was over: {client.said[:200]}"
                        quiet(f"{stage}, replies read")
                        client.write(b" " * (rest - client.spaces) if isinstance(rest, int) else rest)
                        client.write(b"\r\n0\r\n\r\n" if stage == "chunked" else b"")
                        assert want in client.talk(15).partition("\r\n")[0], client.said[:200]
                    except (AssertionError, OSError) as err:
                        bad.append(f"{stage}: {type(err).__name__} {err}")
            assert not bad, "; ".join(bad)

        def key_update_with_data(scheme):
            """New keys come in the middle of a request, with and without a wish for a reply, in one packet with the rest of it.
            Nothing comes after that."""
            app, echo = (cli("run", "--cwd", str(repo(name)), "--adapter", "custom", "--state-dir", str(state), "--json", "--",
                             sys.executable, "-c", program, at=None)["host"] for name, program in (("packet", UPLOAD), ("echo", ECHO)))
            close, bad = "Connection: close", []
            for stage, first, rest, want in (
                ("head", head_of("GET", "/v1/health", close)[:-2], b"\r\n", " 200 "),
                ("body", head_of("POST", "/v1/services/stop", origin(scheme), f"X-Bdev-Control-Token: {token}", close,
                                 "Content-Length: 17"), b'{"target":"none"}', " 404 "),
                ("upload", head_of("POST", "/", close, "Content-Length: 5", host=app), b"hello", " 200 "),
                ("chunked", head_of("POST", "/", close, "Transfer-Encoding: chunked", host=app), b"5\r\nhello\r\n0\r\n\r\n", " 200 "),
                ("tunnel", head_of("GET", "/", "Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Version: 13",
                                   "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", host=echo), b"hello", "HELLO"),
            ):
                for wants_reply in (True, False):
                    with Tls(ports["https_port"], HOST) as client:
                        client.write(first)
                        client.talk(.5)
                        client.ask_for_keys(wants_reply)
                        client.write(rest)
                        said = client.talk(5)
                        if want not in (said if stage == "tunnel" else said.partition("\r\n")[0]):
                            bad.append(f"{stage}, reply {wants_reply}: {client.said[:100]}")
            # The same with the end of the client's side instead of the rest.
            for wants_reply in (True, False):
                with Tls(ports["https_port"], HOST) as client:
                    client.write(head_of("POST", "/", close, "Transfer-Encoding: chunked", host=app) + b"5\r\nhello\r\n")
                    client.talk(.5)
                    client.ask_for_keys(wants_reply)
                    client.ssl.SSL_shutdown(client.tls)
                    client.step(0, False)
                    client.conn.setblocking(True)
                    client.conn.settimeout(4)
                    try:
                        while client.conn.recv(65536):
                            pass
                    except TimeoutError:
                        bad.append(f"chunked and the end, reply {wants_reply}: still open after 4 s")
            assert not bad, "; ".join(bad)

        def key_updates_after_refusal(scheme):
            """The same during an upload that was refused. The daemon drops what comes, for a while."""
            with Tls(ports["https_port"], HOST) as client:
                client.write(head_of("POST", "/v1/services/stop", origin(scheme), f"Content-Length: {MIB}"))
                try:
                    client.flood(400_000, 0.8)
                except OSError:  # The daemon let go of it.
                    pass
                quiet("refused")

        def end_while_waiting(scheme):
            """A client ends its side in the same write as its start, or a second later behind a byte too many. It is let go at
            once, while the start still runs."""
            for later in (False, True):
                start = json.dumps({"cwd": str(repo(f"left-{later}")), "adapter": "custom", "ready_timeout_ms": 8_000,
                                    "command": [sys.executable, "-c", "import time; time.sleep(60)"]}).encode()
                with Tls(ports["https_port"], HOST) as client:
                    client.write(head_of("POST", "/v1/services/run", origin(scheme), f"X-Bdev-Control-Token: {token}",
                                         f"Content-Length: {len(start)}") + start)
                    if later:
                        client.step(0, False)
                        time.sleep(1)
                        client.write(b" ")
                    client.ssl.SSL_shutdown(client.tls)
                    client.step(0, False)
                    began = time.monotonic()
                    client.conn.setblocking(True)
                    client.conn.settimeout(4)
                    while client.conn.recv(65536):  # The end of the connection is what we wait for.
                        pass
                    assert time.monotonic() - began < 2, f"later: {later}"

        def key_updates_before_connect(_scheme):
            """The replies fill the connection before the request goes to an app that takes no connection. The client reads
            them while the daemon still connects."""
            app = ("import http.server, os, pathlib, socketserver, sys, time\n"
                   "class App(http.server.BaseHTTPRequestHandler):\n"
                   "    def do_GET(self):\n"
                   "        self.send_response(200)\n"
                   "        self.send_header('Content-Length', '0')\n"
                   "        self.end_headers()\n"
                   "http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind\n"
                   "http.server.HTTPServer.request_queue_size = 1\n"
                   "server = http.server.HTTPServer(('127.0.0.1', int(os.environ['PORT'])), App)\n"
                   "pathlib.Path(sys.argv[1] + '.port').write_text(os.environ['PORT'])\n"
                   "while True:\n"
                   "    if not pathlib.Path(sys.argv[1]).exists(): server.handle_request()\n"
                   "    else: time.sleep(.1)\n")
            deaf = state.with_name("deaf")
            made = cli("run", "--cwd", str(repo("deaf-app")), "--adapter", "custom", "--state-dir", str(state), "--json", "--",
                       sys.executable, "-c", app, str(deaf), at=None)
            deaf.touch()
            waiting = []
            try:
                for _ in range(8):  # One of them ends the app's wait for a request, the others fill its queue.
                    one = socket.socket()
                    one.setblocking(False)
                    one.connect_ex(("127.0.0.1", int(deaf.with_suffix(".port").read_text())))
                    waiting.append(one)
                time.sleep(0.5)
                with Tls(ports["https_port"], made["host"]) as client:
                    fill("before connecting", client, head_of("GET", "/", host=made["host"])[:-2] + b"X-Pad: ")
                    client.write(b"\r\n\r\n")
                    client.talk(1)
                    quiet("connecting")
                    assert " 504 " in client.talk(10).partition("\r\n")[0], client.said[:200]
            finally:
                for one in waiting:
                    one.close()

        failed = 0
        schemes = ("http", "https") if ssl.HAS_TLSv1_3 else ("http",)
        if not ssl.HAS_TLSv1_3:
            assert os.environ.get("CI") != "true", "this Python has no TLS 1.3"
            print("SKIP https: this Python has no TLS 1.3", flush=True)
        cases = [(scheme, case) for scheme in schemes
                 for case in (refused_first, refused_during_upload, late_body, whole_body, head, other_host)]
        cases.append(("http", late_while_suspended))
        # The last ones measure the daemon, so they run alone.
        alone = (end_while_waiting, key_update_with_data, key_updates, key_updates_after_refusal, key_updates_before_connect)
        for together in (cases, *([("https", case)] for case in alone if "https" in schemes)):
            chosen = [one for one in together if len(sys.argv) < 3 or one[1].__name__ in sys.argv[2:]]
            with ThreadPoolExecutor(7) as pool:
                for scheme, case, job in [(scheme, case, pool.submit(case, scheme)) for scheme, case in chosen]:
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
