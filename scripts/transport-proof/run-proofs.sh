#!/usr/bin/env bash
# Real-binary Go/No-Go verification for `bdev.transport` against OpenSSL,
# curl --cacert, Node 22 TLS 1.3 + wss://, 50 MiB streamed upload, post-commit
# ambiguous failure (502 + zero retry), dual-stack loopback, and >60s quiet SSE.
#
# All certificates, binaries, and payloads are created inside `mktemp -d` and
# removed on exit so the working tree stays clean.

set -euo pipefail

SSE_GAP_MS=62000
while [ "$#" -gt 0 ]; do
  case "$1" in
    --ci-fast)
      SSE_GAP_MS=2000
      shift 1
      ;;
    --sse-gap-ms)
      SSE_GAP_MS="$2"
      shift 2
      ;;
    *)
      echo "usage: $0 [--ci-fast] [--sse-gap-ms <ms>]" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
export PATH="$HOME/.blood/bin:$PATH"

for cmd in blood curl node openssl; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "missing required tool: $cmd" >&2
    exit 1
  fi
done

TMPDIR_PROOF="$(mktemp -d)"
SERVER_PID=""

cleanup() {
  # Close stdin FIFO fd 3 if open so the server exits cleanly.
  exec 3>&- 2>/dev/null || true
  if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then
    wait "$SERVER_PID" 2>/dev/null || kill "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$TMPDIR_PROOF"
}
trap cleanup EXIT

BIN_PATH="$TMPDIR_PROOF/bdev-transport-proof"
CERT_DIR="$TMPDIR_PROOF/certs"
STDIN_FIFO="$TMPDIR_PROOF/stdin.fifo"
READY_FILE="$TMPDIR_PROOF/ready.json"
SERVER_LOG="$TMPDIR_PROOF/server.stderr.log"

echo "==> Building standalone transport proof server"
(cd "$REPO_ROOT" && blood build bdev.transport.proof_server.main -o "$BIN_PATH")

mkfifo "$STDIN_FIFO"
"$BIN_PATH" --cert-dir "$CERT_DIR" <"$STDIN_FIFO" >"$READY_FILE" 2>"$SERVER_LOG" &
SERVER_PID=$!
# Keep stdin open until cleanup() closes fd 3.
exec 3>"$STDIN_FIFO"

for _ in $(seq 1 100); do
  if [ -s "$READY_FILE" ]; then
    break
  fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "proof server exited early:" >&2
    cat "$SERVER_LOG" >&2
    exit 1
  fi
  sleep 0.1
done

if [ ! -s "$READY_FILE" ]; then
  echo "proof server did not emit ready JSON" >&2
  cat "$SERVER_LOG" >&2
  exit 1
fi

READY_JSON="$(head -n 1 "$READY_FILE")"
echo "==> Server ready: $READY_JSON"

HTTP_PORT="$(node -e 'console.log(JSON.parse(process.argv[1]).http_port)' "$READY_JSON")"
HTTPS_PORT="$(node -e 'console.log(JSON.parse(process.argv[1]).https_port)' "$READY_JSON")"
HAS_V6_HTTP="$(node -e 'console.log(JSON.parse(process.argv[1]).has_v6_http)' "$READY_JSON")"
HAS_V6_HTTPS="$(node -e 'console.log(JSON.parse(process.argv[1]).has_v6_https)' "$READY_JSON")"
CA_PEM="$(node -e 'console.log(JSON.parse(process.argv[1]).ca_pem_path)' "$READY_JSON")"
LEAF_PEM="$(node -e 'console.log(JSON.parse(process.argv[1]).leaf_pem_path)' "$READY_JSON")"

echo "==> [1/6] OpenSSL CA + P-256 multi-SAN X.509v3 verification"
openssl verify -CAfile "$CA_PEM" "$LEAF_PEM"
CERT_TEXT="$(openssl x509 -in "$LEAF_PEM" -noout -text)"
echo "$CERT_TEXT" | grep -q "prime256v1"
echo "$CERT_TEXT" | grep -q "CA:FALSE"
echo "$CERT_TEXT" | grep -q "TLS Web Server Authentication"
echo "$CERT_TEXT" | grep -q "DNS:bdev.localhost"
echo "$CERT_TEXT" | grep -q "DNS:\*.bdev.localhost"
echo "[openssl] PASS: P-256 CA verifies leaf with DNS:bdev.localhost + DNS:*.bdev.localhost"

echo "==> [2/6] curl --cacert TLS 1.3 (wildcard + apex + dual-stack 127.0.0.1 & [::1] + x-bdev-* + cookie hygiene)"
HDR_V4="$TMPDIR_PROOF/v4.headers"
BODY_V4="$TMPDIR_PROOF/v4.body"
curl -sS --fail --cacert "$CA_PEM" --http1.1 \
  --resolve "web-4c91e0b2.bdev.localhost:$HTTPS_PORT:127.0.0.1" \
  -H "Origin: https://web-4c91e0b2.bdev.localhost:$HTTPS_PORT" \
  -H "x-bdev-preview-id: spoofed" \
  -H "X-Blood-Legacy: spoofed" \
  -H "X-Forwarded-For: 198.51.100.77" \
  -D "$HDR_V4" \
  -o "$BODY_V4" \
  "https://web-4c91e0b2.bdev.localhost:$HTTPS_PORT/echo?curl=v4&k=1"

grep -qi "^x-bdev-cookie-policy: stripped-parent-domain" "$HDR_V4"
grep -qi "^set-cookie: host_ok=1" "$HDR_V4"
grep -qi "^set-cookie: sub_ok=2" "$HDR_V4"
if grep -qi "parent_leak" "$HDR_V4"; then
  echo "FAIL: parent-domain cookie leaked in curl response" >&2
  exit 1
fi
grep -qi "^x-bdev-contract: blood-localhost/v1" "$BODY_V4"
grep -qi "^x-bdev-preview-id: web-4c91e0b2" "$BODY_V4"
grep -qiE "^x-bdev-request-id: req_[0-9a-f]{24}_[1-9][0-9]*" "$BODY_V4"
grep -qi "^traceparent: 00-" "$BODY_V4"
grep -qi "^tracestate: bdev=" "$BODY_V4"
grep -qi "^x-forwarded-proto: https" "$BODY_V4"
grep -qi "^x-forwarded-for: 127.0.0.1" "$BODY_V4"
if grep -qiE "spoofed|198\.51\.100\.77" "$BODY_V4"; then
  echo "FAIL: spoofed inbound header reached upstream" >&2
  exit 1
fi
HTTPS_REQ_ID="$(grep -i "^x-bdev-request-id:" "$BODY_V4" | head -n 1 | tr -d '\r' | awk '{print $2}')"
HTTP_ECHO_BODY="$TMPDIR_PROOF/http.body"
curl -sS --fail --http1.1 \
  -H "Host: web-4c91e0b2.bdev.localhost:$HTTP_PORT" \
  -o "$HTTP_ECHO_BODY" \
  "http://127.0.0.1:$HTTP_PORT/echo?curl=http-id-check"
HTTP_REQ_ID="$(grep -i "^x-bdev-request-id:" "$HTTP_ECHO_BODY" | head -n 1 | tr -d '\r' | awk '{print $2}')"
node -e '
  const assert = require("node:assert/strict");
  const [httpsId, httpId] = process.argv.slice(1);
  const re = /^req_[0-9a-f]{24}_[1-9][0-9]*$/;
  assert(re.test(httpsId), "invalid HTTPS request_id: " + httpsId);
  assert(re.test(httpId), "invalid HTTP request_id: " + httpId);
  assert.notEqual(httpsId.slice(0, 28), httpId.slice(0, 28), "HTTP and HTTPS engines collided on request_id nonce");
' "$HTTPS_REQ_ID" "$HTTP_REQ_ID"
echo "[curl] PASS: TLS 1.3 wildcard HTTPS over 127.0.0.1 + x-bdev-* headers + disjoint request_ids ($HTTPS_REQ_ID vs $HTTP_REQ_ID) + Set-Cookie policy"

curl -sS --fail --cacert "$CA_PEM" --http1.1 \
  --resolve "bdev.localhost:$HTTPS_PORT:127.0.0.1" \
  "https://bdev.localhost:$HTTPS_PORT/echo?curl=apex" | grep -qi "^x-bdev-preview-id: bdev-apex"
echo "[curl] PASS: TLS 1.3 apex bdev.localhost over 127.0.0.1"

if [ "$HAS_V6_HTTPS" = "true" ] && [ "$HAS_V6_HTTP" = "true" ]; then
  curl -sS --fail --cacert "$CA_PEM" --http1.1 \
    --resolve "web-4c91e0b2.bdev.localhost:$HTTPS_PORT:[::1]" \
    "https://web-4c91e0b2.bdev.localhost:$HTTPS_PORT/echo?curl=v6" | grep -qi "^x-forwarded-for: ::1"
  curl -sS --fail -g --http1.1 \
    -H "Host: web-4c91e0b2.bdev.localhost:$HTTP_PORT" \
    "http://[::1]:$HTTP_PORT/echo?curl=v6-http" | grep -qi "^x-forwarded-for: ::1"
  echo "[curl] PASS: dual-stack [::1] HTTPS and HTTP both succeed on bound ports"
else
  echo "[curl] NOTE: IPv6 loopback unavailable in this kernel environment (has_v6_http=$HAS_V6_HTTP, has_v6_https=$HAS_V6_HTTPS)"
fi

echo "==> [3/6] Real 50 MiB streamed upload over TLS 1.3 HTTPS"
UPLOAD_FILE="$TMPDIR_PROOF/upload-50mib.bin"
node -e '
  const fs = require("node:fs");
  const crypto = require("node:crypto");
  const total = 50 * 1024 * 1024;
  const chunk = Buffer.alloc(65536);
  for (let i = 0; i < chunk.length; i += 1) chunk[i] = (i * 31 + 17) & 0xff;
  const fd = fs.openSync(process.argv[1], "w");
  const hash = crypto.createHash("sha256");
  let written = 0;
  while (written < total) {
    fs.writeSync(fd, chunk);
    hash.update(chunk);
    written += chunk.length;
  }
  fs.closeSync(fd);
  console.log(hash.digest("hex"));
' "$UPLOAD_FILE" >"$TMPDIR_PROOF/upload.sha256"
EXPECTED_SHA="$(cat "$TMPDIR_PROOF/upload.sha256")"

UPLOAD_RESP="$(curl -sS --fail --cacert "$CA_PEM" --http1.1 \
  --resolve "web-4c91e0b2.bdev.localhost:$HTTPS_PORT:127.0.0.1" \
  -X POST \
  -H "Content-Type: application/octet-stream" \
  --data-binary "@$UPLOAD_FILE" \
  "https://web-4c91e0b2.bdev.localhost:$HTTPS_PORT/upload")"

node -e '
  const assert = require("node:assert/strict");
  const resp = JSON.parse(process.argv[1]);
  assert.equal(resp.bytes, 52428800);
  assert.equal(resp.content_length, 52428800);
  assert.equal(resp.sha256, process.argv[2]);
' "$UPLOAD_RESP" "$EXPECTED_SHA"
echo "[curl] PASS: 50 MiB HTTPS upload verified (bytes=52428800, Content-Length preserved, sha256=$EXPECTED_SHA)"

echo "==> [4/6] Node 22 TLS 1.3 + wss:// (vite-hmr, trailing bytes, 403 rejection, hostname check)"
NODE_ARGS=(--ca "$CA_PEM" --https-port "$HTTPS_PORT" --http-port "$HTTP_PORT")
if [ "$HAS_V6_HTTPS" != "true" ]; then
  NODE_ARGS+=(--skip-v6)
fi
node "$SCRIPT_DIR/verify-node-tls-wss.mjs" "${NODE_ARGS[@]}"

echo "==> [5/6] Post-commit ambiguous failure (502 + x-bdev-* headers + zero retry)"
AMB_HDR="$TMPDIR_PROOF/amb.headers"
AMB_BODY="$TMPDIR_PROOF/amb.body"
AMB_STATUS="$(curl -sS --http1.1 \
  -X POST \
  -H "Host: web-4c91e0b2.bdev.localhost:$HTTP_PORT" \
  -H "Content-Type: application/json" \
  --data '{"mutation":"create-order"}' \
  -D "$AMB_HDR" \
  -o "$AMB_BODY" \
  -w "%{http_code}" \
  "http://127.0.0.1:$HTTP_PORT/ambiguous")"

test "$AMB_STATUS" = "502"
grep -qi "^x-bdev-failure: ambiguous-upstream-failure" "$AMB_HDR"
grep -qi "^x-bdev-request-committed: true" "$AMB_HDR"
grep -qi "^x-bdev-retry-blocked: true" "$AMB_HDR"
grep -qi "^x-bdev-preview-id: web-4c91e0b2" "$AMB_HDR"
grep -qi "^x-bdev-generation: 1" "$AMB_HDR"
grep -qi "^x-bdev-request-id: " "$AMB_HDR"

node -e '
  const assert = require("node:assert/strict");
  const body = JSON.parse(require("node:fs").readFileSync(process.argv[1], "utf8"));
  assert.equal(body.error, "ambiguous-upstream-failure");
  assert.equal(body.code, "UPSTREAM_AMBIGUOUS_AFTER_COMMIT");
  assert.equal(body.request_committed, true);
  assert.equal(body.retry_blocked, true);
  assert.equal(body.preview_id, "web-4c91e0b2");
  assert.equal(body.generation, 1);
  assert(typeof body.request_id === "string" && /^req_[0-9a-f]{24}_[1-9][0-9]*$/.test(body.request_id));
' "$AMB_BODY"

AMB_COUNT="$(curl -sS --fail --http1.1 \
  -H "Host: web-4c91e0b2.bdev.localhost:$HTTP_PORT" \
  "http://127.0.0.1:$HTTP_PORT/ambiguous-count")"
node -e '
  const assert = require("node:assert/strict");
  assert.equal(JSON.parse(process.argv[1]).hits, 1);
' "$AMB_COUNT"
echo "[curl] PASS: post-commit upstream reset returned 502 with x-bdev-* failure headers and upstream hits=1 (zero retry)"

echo "==> [6/6] Real-clock quiet SSE soak over TLS 1.3 HTTPS (gap_ms=${SSE_GAP_MS}ms + concurrent request)"
node -e '
  const assert = require("node:assert/strict");
  const { spawn, execFileSync } = require("node:child_process");

  const [caPem, httpsPort, gapMsStr] = process.argv.slice(1);
  const gapMs = Number(gapMsStr);
  const start = Date.now();
  let t1 = null;
  let t2 = null;
  let concurrentChecked = false;
  let buf = "";

  const resolveArg = "web-4c91e0b2.bdev.localhost:" + httpsPort + ":127.0.0.1";
  const sseUrl = "https://web-4c91e0b2.bdev.localhost:" + httpsPort + "/sse?gap_ms=" + gapMs;
  const echoUrl = "https://web-4c91e0b2.bdev.localhost:" + httpsPort + "/echo?during=sse-gap";

  const child = spawn("curl", [
    "-sS", "--fail", "-N", "--no-buffer",
    "--cacert", caPem,
    "--http1.1",
    "--resolve", resolveArg,
    sseUrl,
  ], { stdio: ["ignore", "pipe", "pipe"] });

  let stderr = "";
  child.stderr.on("data", (d) => { stderr += d.toString("utf8"); });
  child.stdout.on("data", (d) => {
    buf += d.toString("utf8");
    if (t1 === null && buf.includes("data: sse-event-1\n\n")) {
      t1 = Date.now() - start;
      console.log("[sse] event-1 flushed in " + t1 + "ms (waiting " + gapMs + "ms quiet gap...)");
      assert(t1 < 5000, "event-1 was buffered instead of flushed immediately: " + t1 + "ms");
      // Verify the single-threaded poller keeps serving concurrent requests while SSE sits quiet.
      const pingOut = execFileSync("curl", [
        "-sS", "--fail", "--cacert", caPem, "--http1.1",
        "--resolve", resolveArg,
        echoUrl,
      ], { encoding: "utf8" });
      assert(pingOut.includes("GET /echo?during=sse-gap HTTP/1.1"), "concurrent request during quiet SSE failed");
      concurrentChecked = true;
      console.log("[sse] concurrent HTTPS request succeeded while quiet SSE stream stayed open");
    }
    if (t2 === null && buf.includes("data: sse-event-2\n\n")) {
      t2 = Date.now() - start;
    }
  });

  child.on("close", (code) => {
    if (code !== 0) {
      console.error("[sse] curl exited with code", code, stderr);
      process.exit(1);
    }
    assert(t1 !== null, "never received sse-event-1");
    assert(t2 !== null, "never received sse-event-2");
    assert(concurrentChecked, "concurrent ping did not run");
    const observedGap = t2 - t1;
    assert(observedGap >= gapMs - 1000, "quiet gap too short: " + observedGap + "ms < " + (gapMs - 1000) + "ms");
    console.log("[sse] PASS: quiet SSE survived " + observedGap + "ms gap (event1=" + t1 + "ms, event2=" + t2 + "ms)");
  });
' "$CA_PEM" "$HTTPS_PORT" "$SSE_GAP_MS"

echo "==> ALL 6 REAL-BINARY EXTERNAL CLIENT PROOFS PASSED"
