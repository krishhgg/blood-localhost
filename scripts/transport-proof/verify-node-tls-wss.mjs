#!/usr/bin/env node
// Real Node 22 TLS 1.3 + wss:// loopback verification against the compiled
// Blood `bdev.transport.proof_server` binary. Uses only Node built-in modules.

import assert from "node:assert/strict";
import crypto from "node:crypto";
import fs from "node:fs";
import tls from "node:tls";

function parseArgs(argv) {
  const out = { ca: "", httpsPort: 0, httpPort: 0, skipV6: false };
  for (let i = 0; i < argv.length; i += 1) {
    const a = argv[i];
    if (a === "--ca") out.ca = argv[++i];
    else if (a === "--https-port") out.httpsPort = Number(argv[++i]);
    else if (a === "--http-port") out.httpPort = Number(argv[++i]);
    else if (a === "--skip-v6") out.skipV6 = true;
  }
  assert(out.ca, "--ca is required");
  assert(out.httpsPort > 0, "--https-port is required");
  assert(out.httpPort > 0, "--http-port is required");
  return out;
}

function parseHttpHead(buf) {
  const idx = buf.indexOf("\r\n\r\n");
  if (idx === -1) return null;
  const headText = buf.subarray(0, idx).toString("utf8");
  const lines = headText.split("\r\n");
  const statusLine = lines[0];
  const headers = [];
  for (let i = 1; i < lines.length; i += 1) {
    const colon = lines[i].indexOf(":");
    assert(colon > 0, `malformed header line: ${lines[i]}`);
    headers.push([
      lines[i].slice(0, colon).trim().toLowerCase(),
      lines[i].slice(colon + 1).trim(),
    ]);
  }
  return { statusLine, headers, bodyOffset: idx + 4 };
}

function headerValues(headers, name) {
  const lower = name.toLowerCase();
  return headers.filter(([k]) => k === lower).map(([, v]) => v);
}

function encodeClientWsFrame(opcode, payloadBuf) {
  const payload = Buffer.isBuffer(payloadBuf) ? payloadBuf : Buffer.from(payloadBuf, "utf8");
  const mask = crypto.randomBytes(4);
  let header;
  if (payload.length < 126) {
    header = Buffer.alloc(2);
    header[0] = 0x80 | (opcode & 0x0f);
    header[1] = 0x80 | payload.length;
  } else if (payload.length < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x80 | (opcode & 0x0f);
    header[1] = 0x80 | 126;
    header.writeUInt16BE(payload.length, 2);
  } else {
    throw new Error("payload too large for test helper");
  }
  const masked = Buffer.alloc(payload.length);
  for (let i = 0; i < payload.length; i += 1) {
    masked[i] = payload[i] ^ mask[i & 3];
  }
  return Buffer.concat([header, mask, masked]);
}

function decodeServerWsFrame(buf) {
  if (buf.length < 2) return null;
  const b0 = buf[0];
  const b1 = buf[1];
  const fin = (b0 & 0x80) !== 0;
  const opcode = b0 & 0x0f;
  const masked = (b1 & 0x80) !== 0;
  let len = b1 & 0x7f;
  let off = 2;
  if (len === 126) {
    if (buf.length < 4) return null;
    len = buf.readUInt16BE(2);
    off = 4;
  } else if (len === 127) {
    if (buf.length < 10) return null;
    len = Number(buf.readBigUInt64BE(2));
    off = 10;
  }
  const maskLen = masked ? 4 : 0;
  if (buf.length < off + maskLen + len) return null;
  const payload = Buffer.from(buf.subarray(off + maskLen, off + maskLen + len));
  if (masked) {
    const mask = buf.subarray(off, off + 4);
    for (let i = 0; i < payload.length; i += 1) {
      payload[i] ^= mask[i & 3];
    }
  }
  return { fin, opcode, payload, consumed: off + maskLen + len };
}

function tlsConnect({ host, port, servername, ca }) {
  return new Promise((resolve, reject) => {
    const sock = tls.connect({
      host,
      port,
      servername,
      ca,
      rejectUnauthorized: true,
      ALPNProtocols: ["http/1.1"],
      minVersion: "TLSv1.3",
    });
    sock.setTimeout(15000, () => {
      sock.destroy(new Error(`TLS timeout connecting to ${host}:${port} (${servername})`));
    });
    sock.once("secureConnect", () => {
      sock.setTimeout(0);
      resolve(sock);
    });
    sock.once("error", reject);
  });
}

function readAll(sock) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    sock.on("data", (c) => chunks.push(c));
    sock.once("end", () => resolve(Buffer.concat(chunks)));
    sock.once("error", reject);
  });
}

async function verifyHttpsEcho({ host, port, servername, ca, expectedPreviewId, expectedXff }) {
  const sock = await tlsConnect({ host, port, servername, ca });
  assert.equal(sock.authorized, true, `expected authorized cert for ${servername}`);
  assert.equal(sock.getProtocol(), "TLSv1.3", `expected TLSv1.3 for ${servername}`);
  assert.equal(sock.alpnProtocol, "http/1.1", `expected ALPN http/1.1 for ${servername}`);
  const peer = sock.getPeerCertificate();
  assert(
    peer.subjectaltname &&
      peer.subjectaltname.includes("DNS:bdev.localhost") &&
      peer.subjectaltname.includes("DNS:*.bdev.localhost"),
    `unexpected peer SAN: ${peer.subjectaltname}`,
  );

  const req = [
    `GET /echo?src=node&host=${servername} HTTP/1.1`,
    `Host: ${servername}:${port}`,
    `Origin: https://${servername}:${port}`,
    "X-Bdev-Preview-Id: spoofed-preview",
    "X-Bdev-Run-Id: spoofed-run",
    "X-Blood-Legacy: spoofed-legacy",
    "X-Forwarded-For: 203.0.113.9",
    "X-Forwarded-Proto: http",
    "Connection: close",
    "",
    "",
  ].join("\r\n");

  const done = readAll(sock);
  sock.write(req);
  const raw = await done;

  const parsed = parseHttpHead(raw);
  assert(parsed, "expected complete HTTP response head");
  assert.equal(parsed.statusLine, "HTTP/1.1 200 OK");

  const cookies = headerValues(parsed.headers, "set-cookie");
  assert.equal(cookies.length, 2, `expected 2 safe Set-Cookie headers, got: ${JSON.stringify(cookies)}`);
  assert(cookies.some((c) => c.startsWith("host_ok=1")), "missing host_ok cookie");
  assert(cookies.some((c) => c.startsWith("sub_ok=2")), "missing sub_ok cookie");
  assert(!cookies.some((c) => c.includes("parent_leak")), "parent-domain cookie leaked!");
  assert.deepEqual(headerValues(parsed.headers, "x-bdev-cookie-policy"), ["stripped-parent-domain"]);

  const echoedHead = raw.subarray(parsed.bodyOffset).toString("utf8");
  const lowerEcho = echoedHead.toLowerCase();
  assert(echoedHead.startsWith(`GET /echo?src=node&host=${servername} HTTP/1.1\r\n`));
  assert(lowerEcho.includes(`host: ${servername}:${port}\r\n`), "Host not preserved");
  assert(lowerEcho.includes(`origin: https://${servername}:${port}\r\n`), "Origin not preserved");
  assert(lowerEcho.includes("x-bdev-contract: blood-localhost/v1\r\n"));
  assert(lowerEcho.includes(`x-bdev-preview-id: ${expectedPreviewId}\r\n`));
  assert(lowerEcho.includes("x-bdev-project-id: proj-proof\r\n"));
  assert(lowerEcho.includes("x-bdev-worktree-id: wt-proof\r\n"));
  assert(lowerEcho.includes("x-bdev-group-id: grp-proof\r\n"));
  assert(lowerEcho.includes("x-bdev-run-id: run-proof\r\n"));
  assert(lowerEcho.includes("x-bdev-process-run-id: proc-proof\r\n"));
  assert(lowerEcho.includes("x-bdev-generation: 1\r\n"));
  assert(/x-bdev-request-id: req_[0-9a-f]{24}_[1-9][0-9]*\r\n/.test(lowerEcho), "missing OpaqueId x-bdev-request-id");
  assert(/traceparent: 00-[0-9a-f]{32}-[0-9a-f]{16}-01\r\n/.test(lowerEcho), "missing valid W3C traceparent");
  assert(lowerEcho.includes("tracestate: bdev="), "missing W3C tracestate");
  assert(lowerEcho.includes("x-forwarded-proto: https\r\n"));
  assert(lowerEcho.includes(`x-forwarded-host: ${servername}:${port}\r\n`));
  assert(lowerEcho.includes(`x-forwarded-port: ${port}\r\n`));
  assert(lowerEcho.includes(`x-forwarded-for: ${expectedXff}\r\n`));
  assert(!lowerEcho.includes("spoofed-preview"), "spoofed x-bdev-preview-id leaked");
  assert(!lowerEcho.includes("spoofed-run"), "spoofed x-bdev-run-id leaked");
  assert(!lowerEcho.includes("x-blood-legacy"), "spoofed x-blood-* leaked");
  assert(!lowerEcho.includes("203.0.113.9"), "spoofed x-forwarded-for leaked");
}

async function verifyHostnameMismatchRejected({ port, ca }) {
  let rejectedCode = "";
  try {
    const sock = await tlsConnect({
      host: "127.0.0.1",
      port,
      servername: "evil.example.com",
      ca,
    });
    sock.destroy();
  } catch (err) {
    rejectedCode = err?.code || String(err);
  }
  assert.equal(
    rejectedCode,
    "ERR_TLS_CERT_ALTNAME_INVALID",
    `expected ERR_TLS_CERT_ALTNAME_INVALID, got: ${rejectedCode}`,
  );
}

async function verifyWssUpgrade({ port, ca }) {
  const servername = "web-4c91e0b2.bdev.localhost";
  const sock = await tlsConnect({ host: "127.0.0.1", port, servername, ca });
  assert.equal(sock.getProtocol(), "TLSv1.3");
  assert.equal(sock.alpnProtocol, "http/1.1");

  const wsKey = crypto.randomBytes(16).toString("base64");
  const expectedAccept = crypto
    .createHash("sha1")
    .update(`${wsKey}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
    .digest("base64");

  const handshake = Buffer.from(
    [
      "GET /ws/hmr HTTP/1.1",
      `Host: ${servername}:${port}`,
      `Origin: https://${servername}:${port}`,
      "Upgrade: websocket",
      "Connection: Upgrade",
      `Sec-WebSocket-Key: ${wsKey}`,
      "Sec-WebSocket-Version: 13",
      "Sec-WebSocket-Protocol: vite-hmr",
      "",
      "",
    ].join("\r\n"),
    "utf8",
  );
  // Pipeline a client WebSocket frame right behind the upgrade request to prove
  // the proxy preserves unread client bytes across the 101 switch boundary.
  const pipelined = encodeClientWsFrame(1, "client-pipelined");

  let rx = Buffer.alloc(0);
  let headParsed = null;
  const receivedFrames = [];
  let sentSecond = false;
  let sentClose = false;

  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      sock.destroy();
      reject(new Error(`wss:// test timed out; received=${JSON.stringify(receivedFrames)}`));
    }, 15000);

    sock.on("data", (chunk) => {
      rx = Buffer.concat([rx, chunk]);
      if (!headParsed) {
        const parsed = parseHttpHead(rx);
        if (!parsed) return;
        headParsed = parsed;
        rx = rx.subarray(parsed.bodyOffset);
        try {
          assert.equal(parsed.statusLine, "HTTP/1.1 101 Switching Protocols");
          assert.deepEqual(headerValues(parsed.headers, "sec-websocket-accept"), [expectedAccept]);
          assert.deepEqual(headerValues(parsed.headers, "sec-websocket-protocol"), ["vite-hmr"]);
        } catch (err) {
          clearTimeout(timer);
          sock.destroy();
          reject(err);
          return;
        }
      }

      while (true) {
        const f = decodeServerWsFrame(rx);
        if (!f) break;
        rx = rx.subarray(f.consumed);
        if (f.opcode === 1) {
          receivedFrames.push(f.payload.toString("utf8"));
          if (!sentSecond && receivedFrames.includes("server-trailing") && receivedFrames.includes("client-pipelined")) {
            sentSecond = true;
            sock.write(encodeClientWsFrame(1, "hello-wss-tls13"));
          } else if (!sentClose && receivedFrames.includes("hello-wss-tls13")) {
            sentClose = true;
            sock.write(encodeClientWsFrame(8, Buffer.from([0x03, 0xe8])));
          }
        } else if (f.opcode === 8) {
          clearTimeout(timer);
          sock.end();
          resolve();
          return;
        }
      }
    });

    sock.once("error", (err) => {
      clearTimeout(timer);
      reject(err);
    });

    sock.write(Buffer.concat([handshake, pipelined]));
  });

  assert(receivedFrames.includes("server-trailing"), "missing upstream post-101 trailing frame");
  assert(receivedFrames.includes("client-pipelined"), "missing echoed pipelined client frame");
  assert(receivedFrames.includes("hello-wss-tls13"), "missing echoed wss:// bidirectional frame");
}

async function verifyWssRejection({ port, ca }) {
  const servername = "web-4c91e0b2.bdev.localhost";
  const sock = await tlsConnect({ host: "127.0.0.1", port, servername, ca });
  const wsKey = crypto.randomBytes(16).toString("base64");
  const req = [
    "GET /ws/reject HTTP/1.1",
    `Host: ${servername}:${port}`,
    "Origin: https://evil.example.com",
    "Upgrade: websocket",
    "Connection: Upgrade",
    `Sec-WebSocket-Key: ${wsKey}`,
    "Sec-WebSocket-Version: 13",
    "Sec-WebSocket-Protocol: vite-hmr",
    "",
    "",
  ].join("\r\n");

  const done = readAll(sock);
  sock.write(req);
  const raw = await done;
  const parsed = parseHttpHead(raw);
  assert(parsed, "expected complete 403 rejection head");
  assert.equal(parsed.statusLine, "HTTP/1.1 403 Forbidden");
  assert.deepEqual(headerValues(parsed.headers, "x-upstream-reject"), ["forbidden-origin"]);
  const body = raw.subarray(parsed.bodyOffset).toString("utf8");
  assert.equal(body, '{"error":"origin_denied"}');
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const ca = fs.readFileSync(opts.ca);

  await verifyHttpsEcho({
    host: "127.0.0.1",
    port: opts.httpsPort,
    servername: "web-4c91e0b2.bdev.localhost",
    ca,
    expectedPreviewId: "web-4c91e0b2",
    expectedXff: "127.0.0.1",
  });
  console.log("[node] PASS: TLS 1.3 HTTPS wildcard SAN over 127.0.0.1 + x-bdev-* headers + cookie policy");

  if (!opts.skipV6) {
    await verifyHttpsEcho({
      host: "::1",
      port: opts.httpsPort,
      servername: "bdev.localhost",
      ca,
      expectedPreviewId: "bdev-apex",
      expectedXff: "::1",
    });
    console.log("[node] PASS: TLS 1.3 HTTPS apex SAN over [::1] (dual-stack)");
  }

  await verifyHostnameMismatchRejected({ port: opts.httpsPort, ca });
  console.log("[node] PASS: TLS hostname mismatch (evil.example.com) rejected with ERR_TLS_CERT_ALTNAME_INVALID");

  await verifyWssUpgrade({ port: opts.httpsPort, ca });
  console.log("[node] PASS: wss:// TLS 1.3 upgrade (vite-hmr, pipelined client + post-101 server trailing bytes, echo, close)");

  await verifyWssRejection({ port: opts.httpsPort, ca });
  console.log("[node] PASS: wss:// upstream 403 Forbidden rejection relayed verbatim (no synthetic 101)");
}

main().catch((err) => {
  console.error("[node] FAIL:", err);
  process.exit(1);
});
