#!/usr/bin/env python3
"""Checks with ordinary HTTP clients that an app's answer arrives although it comes before the upload has ended, that an app
which answers first and then stores the upload gets every byte of it, that an error of the proxy itself arrives during an
upload too, and that a stop of the app or the daemon does not wait for such uploads. Takes about 40 seconds. Needs git, and
uses curl and Node.js if they are there.

Usage: verify-early-answer.py <bdev>
"""

import collections
import hashlib
import http.client
import json
import select
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

TRIES, BODY = 20, b"x" * (8 << 20)
# Answers once it has the head, ends its side and reads the upload to its end, so it never breaks a connection itself.
APP = """
import os, socket, threading

def serve(conn):
    with conn:
        data = b""
        while b"\\r\\n\\r\\n" not in data:
            part = conn.recv(65536)
            if not part:
                return
            data += part
        status = b"200 OK" if data.startswith(b"GET") else b"413 Payload Too Large"
        conn.sendall(b"HTTP/1.1 " + status + b"\\r\\nContent-Length: 9\\r\\n\\r\\ntoo large")
        conn.shutdown(socket.SHUT_WR)
        try:
            while conn.recv(65536):
                pass
        except OSError:
            pass

listener = socket.create_server(("127.0.0.1", int(os.environ["PORT"])))
while True:
    threading.Thread(target=serve, args=(listener.accept()[0],), daemon=True).start()
"""
# Answers once it has the head, stays connected and never reads the upload.
HOLD = """
import os, socket

listener, conns = socket.create_server(("127.0.0.1", int(os.environ["PORT"]))), []
while True:
    conn = listener.accept()[0]
    conns.append(conn)
    data = b""
    while b"\\r\\n\\r\\n" not in data and (part := conn.recv(1024)):
        data += part
    conn.sendall(b"HTTP/1.1 202 Accepted\\r\\nContent-Length: 2\\r\\n\\r\\nok")
"""
# Answers once it has the head and then stores the upload. `/slow` first pauses for longer than any limit for dropping.
# A GET returns the hash of every upload that arrived whole, and how many connections are open besides its own.
STORE = """
const seen = {}
const app = require('http').createServer((req, res) => {
  if (req.method === 'GET') return app.getConnections((_, open) => res.end(JSON.stringify([seen, open - 1])))
  const hash = require('crypto').createHash('sha256')
  req.on('data', part => hash.update(part)).on('end', () => { seen[req.url] = hash.digest('hex') }).on('error', () => {})
  if (req.url.includes('slow')) { req.pause(); setTimeout(() => req.resume(), 2500) }
  res.writeHead(202, {'Content-Length': 2}); res.end('ok')
})
app.listen(process.env.PORT, '127.0.0.1')
"""
# Answers without reading the body and keeps its connection open, so it takes what is left of the body for its next request.
UNREAD = """
import http.server, os, socketserver
seen = []

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        text = " ".join(seen) if self.path == "/seen" else self.path
        if self.path != "/seen":
            seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

    do_POST = do_GET

# HTTPServer looks up its own name between bind and listen. That can outlast the readiness deadline.
http.server.HTTPServer.server_bind = socketserver.TCPServer.server_bind
http.server.ThreadingHTTPServer(("127.0.0.1", int(os.environ["PORT"])), Handler).serve_forever()
"""
# Fails in the way that its folder is named after. hangup: resets the connection once it has the head. garbage: answers with
# something that is no HTTP and reads on. `/fail` starts the other two. closed: nobody listens. full: accepts no connection.
BROKEN = """
import os, socket, struct, threading, time

kind = os.path.basename(os.getcwd())
failing = threading.Event()

def serve(conn):
    data = b""
    while b"\\r\\n\\r\\n" not in data:
        part = conn.recv(65536)
        if not part:
            conn.close()
            return
        data += part
    if data.startswith(b"GET"):
        conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok")
        if data.startswith(b"GET /fail"):
            failing.set()
    elif kind == "hangup":
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    else:
        conn.sendall(b"this is no http\\r\\n\\r\\n")
        try:
            while conn.recv(65536):
                pass
        except OSError:
            pass
    conn.close()

address = ("127.0.0.1", int(os.environ["PORT"]))
listener = socket.create_server(address)
listener.settimeout(0.05)
while not failing.is_set():
    try:
        conn = listener.accept()[0]
    except TimeoutError:
        continue
    conn.settimeout(None)
    threading.Thread(target=serve, args=(conn,), daemon=True).start()
listener.close()
if kind == "full":
    listener = socket.create_server(address, backlog=1)
threading.Event().wait()
"""
# Writes its upload in parts and has the answer long before the last one.
STREAM = """
const http = require('http'), [host, port, path, size] = process.argv.slice(1), hash = require('crypto').createHash('sha256')
const req = http.request({host: '127.0.0.1', port, path, method: 'POST', headers: {Host: host, ...(+size ? {'Content-Length': size} : {})}}, res => res.resume())
req.on('error', () => {})
;(async () => {
  for (let i = 0; i < 64; i++) { const part = Buffer.alloc(32768, 'part ' + i); hash.update(part); req.write(part); await new Promise(done => setTimeout(done, 5)) }
  req.end(() => { console.log(hash.digest('hex')); setTimeout(() => process.exit(), 200) }) })()
"""
NODE = """
require('dns').lookup = (_, how, done) => how.all ? done(null, [{address: '127.0.0.1', family: 4}]) : done(null, '127.0.0.1', 4)
const http = require('http'), [url, tries, size] = process.argv.slice(1), body = Buffer.alloc(+size, 120), seen = []
const old = () => new Promise(done => {
  const req = http.request(url, {method: 'POST', agent: false, headers: {'Content-Length': size}}, res => {
    let text = ''; res.on('data', d => text += d); res.on('end', () => done(res.statusCode + ' ' + text)); res.on('error', e => done(e.code)) })
  req.on('error', e => done(e.code)); req.end(body) })
;(async () => {
  for (let i = 0; i < tries; i++) {
    seen.push(await old())
    seen.push(await fetch(url, {method: 'POST', body}).then(async r => r.status + ' ' + await r.text()).catch(e => String(e.cause?.code)))
  }
  console.log(JSON.stringify(seen)) })()
"""


def one_connection(client):
    """http.client would open a new connection without a word once the old one is closed. Now it fails instead."""
    client.connect()
    client.auto_open = 0
    return client


def wait_until(what, ready):
    """Asks until it is so. The app needs a moment for it, and nothing tells when it is done."""
    until = time.monotonic() + 10
    while not ready():
        assert time.monotonic() < until, f"after 10 seconds still not so: {what}"
        time.sleep(0.02)


def refuses(address):
    try:
        socket.create_connection(address, timeout=1).close()
    except ConnectionRefusedError:
        return True
    except OSError:
        pass
    return False


def stays_out(address, waiting):
    """Takes one more place of a listener that accepts nobody. True once a connection gets none for half a second."""
    one = socket.socket()
    waiting.append(one)
    one.setblocking(False)
    one.connect_ex(address)
    return not select.select([], [one], [], 0.5)[1]


def answer_line(client):
    """The first line of the answer, however many pieces it comes in."""
    data, until = b"", time.monotonic() + 10
    while b"\r\n" not in data:
        assert time.monotonic() < until, f"no whole status line after 10 seconds, only {data}"
        part = client.recv(4096)
        assert part, f"the connection ended after {data}"
        data += part
    return data


def check_stored(cli, service, trust):
    """Every way of sending goes to the app directly and through bdev, and the hash of what the app stored has to match."""
    host, look_up = service["host"], socket.getaddrinfo
    socket.getaddrinfo = lambda name, *rest, **more: look_up("127.0.0.1" if name == host else name, *rest, **more)
    ways = {"direct": cli("inspect", service["preview_id"])["endpoint"]["port"]}
    ways |= {scheme: urlsplit(service[key]).port for scheme, key in (("http", "url"), ("https", "https_url"))}
    parts = [f"part {number} ".encode() * 4096 for number in range(64)]
    body, sent = b"".join(parts), {}

    def connect(way):
        if way == "https":
            return http.client.HTTPSConnection(host, ways[way], timeout=15, context=trust)
        return http.client.HTTPConnection(host, ways[way], timeout=15)

    def paused():
        for number, part in enumerate(parts):
            if number in (5, 40):
                time.sleep(1.3)
            yield part

    def send(way):
        # One connection for all of them where the app keeps it open: a leftover of one upload would break the next request.
        client = one_connection(connect(way))
        for name, data in (("sized", body), ("chunked", iter(parts)), ("slow", body), ("paused", paused())):
            path = f"/{name}-{way}"
            client.request("POST", path, data, {"Content-Length": str(len(body))} if data is body else {}, encode_chunked=data is not body)
            answer = client.getresponse()
            assert (answer.status, answer.read()) == (202, b"ok"), path
            sent[path] = hashlib.sha256(body).hexdigest()
        client.close()

    def stream(way, size):
        path = f"/stream{size}-{way}"
        ran = subprocess.run(["node", "-e", STREAM, "--", host, str(ways[way]), path, str(size)], text=True, capture_output=True, timeout=30)
        sent[path] = ran.stdout.strip() or ran.stderr

    jobs = [threading.Thread(target=send, args=(way,)) for way in ways]
    jobs += [threading.Thread(target=stream, args=(way, size)) for way in ("direct", "http") for size in (64 * 32768, 0)]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join()
    assert len(sent) == 4 * len(ways) + 4, "a client failed"
    until = time.monotonic() + 5
    while True:
        client = connect("direct")
        client.request("GET", "/")
        stored, still_open = json.loads(client.getresponse().read())
        client.close()
        if (stored, still_open) == (sent, 0) or time.monotonic() > until:
            break
        time.sleep(0.1)
    wrong = sorted(path for path in sent if stored.get(path) != sent[path])
    assert not wrong, f"not stored whole: {wrong}"
    assert still_open == 0, f"{still_open} connections to the app were left open"
    print(f"PASS an app that answers first and then stores the upload got every byte of all {len(sent)} uploads, and no connection to it is left open")


def check_unread(cli, service, trust):
    """A body holds a whole request, and the app does not read bodies. The app then handles that request, as it does without
    bdev. But its answer must not reach the client, whose next request on the connection gets the answer that belongs to it."""
    host, look_up = service["host"], socket.getaddrinfo
    socket.getaddrinfo = lambda name, *rest, **more: look_up("127.0.0.1" if name == host else name, *rest, **more)
    direct = cli("inspect", service["preview_id"])["endpoint"]["port"]
    for scheme, key in (("http", "url"), ("https", "https_url")):
        port = urlsplit(service[key]).port
        client = http.client.HTTPSConnection(host, port, timeout=10, context=trust) if scheme == "https" else http.client.HTTPConnection(host, port, timeout=10)
        one_connection(client)
        for path in (f"/{scheme}-first", f"/{scheme}-second"):
            client.request("POST", path, f"GET {path}-inner HTTP/1.1\r\nHost: x\r\n\r\n")
            got = client.getresponse().read().decode()
            assert got == path, f"{path} got the answer {got}"
        client.close()
    app = http.client.HTTPConnection("127.0.0.1", direct, timeout=10)
    app.request("POST", "/direct", "GET /direct-inner HTTP/1.1\r\nHost: x\r\n\r\n")
    assert app.getresponse().read() == b"/direct"
    app.close()
    # The app may still be at the inner requests when the outer ones have their answers.
    wanted = {f"/{name}-inner" for name in ("http-first", "http-second", "https-first", "https-second", "direct")}
    until = time.monotonic() + 10
    while True:
        app = http.client.HTTPConnection("127.0.0.1", direct, timeout=10)
        app.request("GET", "/seen")
        seen = collections.Counter(app.getresponse().read().decode().split())
        app.close()
        inner = {path for path in seen if path.endswith("-inner")}
        if inner >= wanted or time.monotonic() > until:
            break
        time.sleep(0.02)
    # Without them the case would show nothing: the app did get a second request on its connection.
    assert inner == wanted, f"the app did not handle {sorted(wanted - inner)}, but {sorted(inner - wanted)}"
    assert max(seen.values()) == 1, f"handled more than once: {seen}"
    print(f"PASS a request inside a body that the app never read: the app handled all {len(inner)}, and no answer to one reached a client")


def check_own_errors(cli, home, trust):
    """The proxy answers these uploads itself. Each client must get that answer whole although it still sends."""
    look_up, local, body = socket.getaddrinfo, set(), home / "upload"
    socket.getaddrinfo = lambda name, *rest, **more: look_up("127.0.0.1" if name in local else name, *rest, **more)

    def python_client(url, chunked):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=trust))
        data = (BODY[at:at + 65536] for at in range(0, len(BODY), 65536)) if chunked else BODY
        try:
            return str(opener.open(urllib.request.Request(url, data=data, method="POST"), timeout=15).status)
        except urllib.error.HTTPError as err:
            try:
                return f"{err.code} {'whole' if json.loads(err.read()) else 'empty'}"
            except (OSError, ValueError, http.client.HTTPException):
                return f"{err.code} cut off"
        except (OSError, http.client.HTTPException) as err:
            return f"lost: {getattr(err, 'reason', err)}"

    def curl(url):
        ran = subprocess.run([
            "curl", "-s", "--noproxy", "*", "--resolve", f"{urlsplit(url).hostname}:{urlsplit(url).port}:127.0.0.1", "--cacert",
            home / "state" / "tls" / "ca.pem", "--max-time", "15", "-H", "Expect:", "--data-binary", f"@{body}", "-w", "|%{http_code}", url,
        ], text=True, capture_output=True)
        text, code = ran.stdout.rsplit("|", 1)
        try:
            return f"{code} {'whole' if json.loads(text) else 'empty'}"
        except ValueError:
            return f"lost: curl ended with {ran.returncode}, status {code}"

    clients = {"sized": lambda url: python_client(url, False), "chunked": lambda url: python_client(url, True)}
    if shutil.which("curl"):
        clients["curl"] = curl
    # Without a listener the daemon answers before it opens a connection.
    for kind, status in (("hangup", 502), ("garbage", 502), ("closed", 503), ("full", 504)):
        app = home / kind
        app.mkdir()
        (app / "app.py").write_text(BROKEN)
        subprocess.run(["git", "init", "-qb", kind], cwd=app, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "fixture", "--allow-empty"], cwd=app, check=True)
        service = cli("run", "--cwd", app, "--adapter", "custom", command=("--", sys.executable, "app.py"))
        local.add(service["host"])
        inner, waiting = ("127.0.0.1", cli("inspect", service["preview_id"])["endpoint"]["port"]), []
        if kind in ("closed", "full"):
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://{inner[0]}:{inner[1]}/fail", timeout=5).read()
        if kind == "closed":
            wait_until("nobody listens on the port of the app", lambda: refuses(inner))
        if kind == "full":
            # These take the few places that the system keeps for connections nobody accepted yet.
            wait_until("the app has no place for another connection", lambda: stays_out(inner, waiting))
        jobs = {f"{name} over {key.removesuffix('url').rstrip('_') or 'http'}": (client, f"{service[key].rstrip('/')}/{kind}")
                for key in ("url", "https_url") for name, client in clients.items()}
        got = {name: [] for name in jobs}
        if kind == "full":
            # Each of them waits for the whole limit of a connection, so they wait together.
            threads = [threading.Thread(target=lambda name=name: got[name].append(jobs[name][0](jobs[name][1]))) for name in jobs for _ in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        else:
            for name, (client, url) in jobs.items():
                got[name] = [client(url) for _ in range(TRIES)]
        for one in waiting:
            one.close()
        tries = 5 if kind == "full" else TRIES
        print(f"     {kind}: {({name: dict(collections.Counter(answers)) for name, answers in got.items()})}")
        assert all(answers == [f"{status} whole"] * tries for answers in got.values()), f"{kind}: a client did not get {status} whole"
        cli("stop", service["preview_id"])
    print("PASS an error of the proxy itself reaches every client that still uploads")


def main(bdev, home):
    state = home / "state"

    def cli(*args, command=()):
        ran = subprocess.run([bdev, *args, "--state-dir", state, "--json", *command], text=True, capture_output=True, timeout=60)
        # With --json the error is on stdout.
        assert ran.returncode == 0, ran.stdout + ran.stderr
        return json.loads(ran.stdout)

    def fixture(name, code, file="app.py"):
        (home / name).mkdir()
        (home / name / file).write_text(code)
        subprocess.run(["git", "init", "-qb", "main"], cwd=home / name, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "fixture", "--allow-empty"], cwd=home / name, check=True)
        return cli("run", "--cwd", home / name, "--adapter", "custom", command=("--", "node" if file.endswith(".js") else sys.executable, file))

    running = False
    try:
        (home / "upload").write_bytes(BODY)
        cli("tls", "init")
        running = True
        cli("daemon", "start", "--tls")
        service = fixture("app", APP)
        trust = ssl.create_default_context(cafile=str(state / "tls" / "ca.pem"))
        host = service["host"]
        # Not every system knows that names below localhost are local.
        look_up = socket.getaddrinfo
        socket.getaddrinfo = lambda name, *rest, **more: look_up("127.0.0.1" if name == host else name, *rest, **more)
        ports = {scheme: urlsplit(service[key]).port for scheme, key in (("http", "url"), ("https", "https_url"))}

        def python_client(scheme):
            # Sends the whole body before it looks for an answer, and gives up if that fails.
            url = f"{scheme}://{host}:{ports[scheme]}/upload"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=trust))
            try:
                return f"{opener.open(url, data=BODY, timeout=10).status}"
            except urllib.error.HTTPError as err:
                return f"{err.code} {err.read().decode()}"
            except (OSError, http.client.HTTPException) as err:
                return str(getattr(err, "reason", err))

        def check(name, answers, wanted=TRIES):
            seen = collections.Counter(answers)
            print(f"     {name}: {dict(seen)}")
            assert seen == {"413 too large": wanted}, f"{name} lost an answer, {wanted} were asked for"

        for scheme in ports:
            check(f"Python over {scheme}", [python_client(scheme) for _ in range(TRIES)])
            if shutil.which("curl"):
                check(f"curl over {scheme}", [" ".join(reversed(subprocess.run([
                    "curl", "-s", "--noproxy", "*", "--cacert", state / "tls" / "ca.pem", "--max-time", "10", "-H", "Expect:", "--data-binary",
                    f"@{home / 'upload'}", "-w", "|%{http_code}", f"{scheme}://{host}:{ports[scheme]}/upload",
                ], text=True, capture_output=True).stdout.split("|"))) for _ in range(TRIES)])
        if shutil.which("node"):
            ran = subprocess.run(["node", "-e", NODE, "--", f"http://{host}:{ports['http']}/upload", str(TRIES), str(len(BODY))], text=True, capture_output=True, timeout=60)
            assert ran.returncode == 0, ran.stderr
            check("Node.js, two clients", json.loads(ran.stdout), 2 * TRIES)
        print("PASS every client gets the answer that comes before its upload has ended")

        if shutil.which("node"):
            check_stored(cli, fixture("store", STORE, "app.js"), trust)
        else:
            print("     no Node.js, so storing after the answer was not checked")
        check_unread(cli, fixture("unread", UNREAD), trust)
        check_own_errors(cli, home, trust)

        holds = fixture("hold", HOLD)
        held_host = holds["host"]

        def keep_uploading(answered):
            with socket.create_connection(("127.0.0.1", ports["http"]), timeout=10) as client:
                client.sendall(f"POST /upload HTTP/1.1\r\nHost: {host}:{ports['http']}\r\nContent-Length: 99999999\r\n\r\n".encode())
                assert answer_line(client).startswith(b"HTTP/1.1 413 ")
                answered.set()
                try:
                    while True:
                        client.sendall(b"x")
                        time.sleep(0.05)
                except OSError:
                    pass

        def blocked_upload(blocked):
            """Has its answer and sends until nobody has taken anything for half a second. Then it waits to be cut."""
            with socket.create_connection(("127.0.0.1", ports["http"]), timeout=10) as client:
                client.sendall(f"POST /upload HTTP/1.1\r\nHost: {held_host}:{ports['http']}\r\nContent-Length: 99999999\r\n\r\n".encode())
                assert answer_line(client).startswith(b"HTTP/1.1 202 ")
                client.settimeout(0.5)
                try:
                    while True:
                        client.send(BODY[:65536])
                except TimeoutError:
                    blocked.set()
                client.settimeout(10)
                try:
                    while client.send(BODY[:65536]):
                        pass
                except TimeoutError:
                    failed.append("a blocked upload was never cut")
                except OSError:
                    pass

        failed = []
        for name, args in (("the apps", ("stop",)), ("the daemon", ("daemon", "stop"))):
            both = (service["preview_id"], holds["preview_id"])
            if name == "the daemon":
                for one in both:
                    cli("start", one)
            ready = [threading.Event() for _ in range(10)]
            clients = [threading.Thread(target=keep_uploading if number < 6 else blocked_upload, args=(event,)) for number, event in enumerate(ready)]
            for client in clients:
                client.start()
            assert all(event.wait(20) for event in ready), "no answer, or an upload that never blocked"
            took = []
            for one in both if name == "the apps" else (None,):
                began = time.monotonic()
                cli(*args, *([one] if one else []))
                took.append(time.monotonic() - began)
            running = name == "the apps"
            began = time.monotonic()
            for client in clients:
                client.join(12)
            print(f"     stopping {name} took {' and '.join(f'{one:.1f}' for one in took)} s, the last upload was cut {time.monotonic() - began:.1f} s later")
            assert max(took) < 1.5, "a stop waited for the uploads"
            assert not failed and not any(client.is_alive() for client in clients), "an upload was never cut"
        print("PASS a stop does not wait for an upload whose answer is out, also if the app takes no more of it")
    finally:
        if running:
            ran = subprocess.run([bdev, "daemon", "stop", "--state-dir", state, "--json"], text=True, capture_output=True, timeout=60)
            assert ran.returncode == 0, f"the daemon did not stop: {ran.stdout} {ran.stderr}"


if __name__ == "__main__":
    assert len(sys.argv) == 2, __doc__
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("ended from outside"))
    with tempfile.TemporaryDirectory(prefix="bdev-early-", dir="/tmp") as folder:
        main(str(Path(sys.argv[1]).resolve()), Path(folder).resolve())
