#!/usr/bin/env python3
"""
OpenAI-compatible proxy for Claude CLI.
Translates /v1/chat/completions -> claude -p --output-format stream-json
Runs on localhost:3333 (configurable via CLAUDE_PROXY_PORT env var)

Design notes:
- ThreadingHTTPServer: each request runs on its own thread, so a long chat
  (claude running its own agentic loop for tens of seconds) never blocks the
  /health, /v1/models, or concurrent chat/title-generation requests Hermes
  fires alongside it. (A single-threaded server gets "connection refused" while
  busy, which looks exactly like the proxy being down.)
- True incremental streaming: for stream=True we forward each claude stream-json
  event as it arrives (text deltas as OpenAI chunks, plus an SSE keepalive
  comment on every other event) instead of buffering the whole reply and dumping
  it at the end. This keeps bytes flowing so Hermes never hits its stale-stream /
  connection timeout during a long claude turn.
"""

import json
import os
import sys
import subprocess
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
import uuid
from datetime import datetime

# Configuration
PORT = int(os.getenv("CLAUDE_PROXY_PORT", "3333"))
BEARER_KEY = os.getenv("CLAUDE_PROXY_KEY", None)  # Optional auth gate

# Working directory for the spawned `claude` agent. The Scheduled Task launches the
# proxy from C:\WINDOWS\system32, which is the wrong/risky root for full-agent work
# (see README "Gotchas"). Default Claude to the second-brain vault and grant access
# to the whole llm-wiki repo via --add-dir. Both overridable by env.
CLAUDE_CWD = os.getenv("HERMES_CLAUDE_CWD", r"Z:\batsync\llm-wiki\brain")
CLAUDE_ADD_DIR = os.getenv("HERMES_CLAUDE_ADD_DIR", r"Z:\batsync\llm-wiki")

# Model mapping: translate known IDs to claude --model flags
MODEL_MAPPING = {
    "claude-code": None,  # sentinel -> let claude pick default
    "claude-cli": None,
    "custom": None,
    "opus": None,
    "sonnet": None,
    "haiku": None,
    "fable": None,
    # Latest versions (pass as-is)
    "claude-opus-4-8": "claude-opus-4-8",
    "claude-sonnet-4-5": "claude-sonnet-4-5",
    "claude-haiku-4-5": "claude-haiku-4-5",
    "claude-fable-5": "claude-fable-5",
}

MODEL_IDS = [
    "claude-code",
    "opus", "sonnet", "haiku", "fable",
    "claude-opus-4-8", "claude-sonnet-4-5",
    "claude-haiku-4-5", "claude-fable-5",
]


def log(msg, level="INFO"):
    """Log with timestamp (ASCII only -> safe on a cp1252 console)."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] [{level}] {msg}", file=sys.stderr, flush=True)


def _text_of(content):
    """Normalize an OpenAI message 'content' (str or list of parts) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                parts.append(p.get("text", "") or "")
            else:
                parts.append(str(p))
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


class ProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        """Suppress default HTTP logging."""
        pass

    # --- helpers ---------------------------------------------------------
    def _json(self, status, obj):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _sse(self, obj):
        """Write one SSE 'data:' event and flush immediately."""
        self.wfile.write(("data: " + json.dumps(obj) + "\n\n").encode("utf-8"))
        self.wfile.flush()

    def _sse_raw(self, line):
        self.wfile.write((line + "\n\n").encode("utf-8"))
        self.wfile.flush()

    @staticmethod
    def _chunk(cid, created, model, delta, finish_reason):
        return {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }

    # --- routing ---------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/v1/models":
            self._json(200, {
                "object": "list",
                "data": [{"id": m, "object": "model", "owned_by": "claude"} for m in MODEL_IDS],
            })
            log("GET /v1/models -> 200 OK (9 models)")
        elif path == "/health":
            self._json(200, {"status": "ok", "backend": "claude / claude.CMD", "port": PORT})
            log("GET /health -> 200 OK")
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        # Auth gate
        auth_header = self.headers.get("Authorization", "")
        if BEARER_KEY and not auth_header.startswith(f"Bearer {BEARER_KEY}"):
            self._json(401, {"error": "unauthorized"})
            log(f"POST {self.path} -> 401 Unauthorized", "WARN")
            return

        path = urlparse(self.path).path
        if path != "/v1/chat/completions":
            self._json(404, {"error": "not found"})
            return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(content_length).decode("utf-8")
            req = json.loads(body)

            model = req.get("model", "claude-code")
            messages = req.get("messages", [])
            stream = req.get("stream", False)
            log(f"POST /v1/chat/completions: model={model}, stream={stream}, {len(messages)} messages")

            # Build system + transcript for stdin (never argv -> ENAMETOOLONG)
            system_msg = None
            user_messages = []
            for msg in messages:
                role = msg.get("role")
                content = _text_of(msg.get("content"))
                if role == "system":
                    system_msg = content
                elif role in ("user", "assistant"):
                    user_messages.append(f"{role.upper()}: {content}")

            if system_msg:
                prompt = f"<system_instructions>{system_msg}</system_instructions>\n\n" + "\n\n".join(user_messages)
            else:
                prompt = "\n\n".join(user_messages)

            # Build claude command.
            # --permission-mode bypassPermissions: headless claude can't show
            #   permission prompts, so a tool that needs approval would otherwise
            #   stall or retry-storm. Bypassing lets the agent's tools run.
            cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose",
                   "--permission-mode", "bypassPermissions"]
            # Make the brain/repo reachable regardless of the process CWD.
            if CLAUDE_ADD_DIR and os.path.isdir(CLAUDE_ADD_DIR):
                cmd.extend(["--add-dir", CLAUDE_ADD_DIR])
            if model in MODEL_MAPPING and MODEL_MAPPING[model]:
                cmd.extend(["--model", MODEL_MAPPING[model]])
            elif model not in MODEL_MAPPING:
                cmd.extend(["--model", model])  # unknown -> pass as-is; claude validates
            # --include-partial-messages: emit incremental text_delta events so
            #   bytes flow within ~2s and keep flowing during claude's thinking /
            #   tool gaps -> real token streaming, no mid-stream client disconnect.
            #   Streaming path only; the non-stream (title-gen) path stays quiet.
            if stream:
                cmd.append("--include-partial-messages")

            # Spawn claude. utf-8/replace stops a cp1252 decode crash on non-ASCII.
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,  # line-buffered: events surface as claude emits them
                    cwd=CLAUDE_CWD if os.path.isdir(CLAUDE_CWD) else None,
                )
            except Exception as e:
                self._json(500, {"error": f"failed to spawn claude: {e}"})
                log(f"Failed to spawn claude: {e}", "ERROR")
                return

            if stream:
                self._handle_stream(proc, prompt, model)
            else:
                self._handle_nonstream(proc, prompt, model)

        except Exception as e:
            log(f"Error: {e}", "ERROR")
            try:
                self._json(500, {"error": str(e)})
            except Exception:
                pass

    # --- streaming path --------------------------------------------------
    def _handle_stream(self, proc, prompt, model):
        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(datetime.now().timestamp())

        # Feed the prompt, then close stdin so claude starts producing.
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except Exception:
            pass

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()

        # Prime with a role delta so clients open the message immediately.
        try:
            self._sse(self._chunk(cid, created, model, {"role": "assistant", "content": ""}, None))
        except Exception:
            proc.kill()
            return

        stop_reason = "end_turn"
        total = 0
        result_text = ""  # final-answer fallback if no deltas ever streamed
        client_gone = False
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = evt.get("type")
                emitted_text = False
                if etype == "stream_event":
                    # --include-partial-messages: forward incremental text tokens.
                    inner = evt.get("event", {})
                    if inner.get("type") == "content_block_delta":
                        delta = inner.get("delta", {})
                        if delta.get("type") == "text_delta":
                            txt = delta.get("text", "")
                            if txt:
                                self._sse(self._chunk(cid, created, model, {"content": txt}, None))
                                total += len(txt)
                                emitted_text = True
                elif etype == "result":
                    stop_reason = evt.get("stop_reason", "end_turn") or "end_turn"
                    result_text = evt.get("result", "") or ""
                # type == "assistant" is the full per-turn message; we already
                # streamed its text via text_delta, so ignore it here to avoid
                # duplicate output. Everything non-text -> keepalive so bytes keep
                # flowing during claude's tool/thinking gaps (clients ignore ':').
                if not emitted_text:
                    self._sse_raw(": keepalive")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            client_gone = True
        finally:
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()

        if client_gone:
            log("Client disconnected mid-stream; killed claude", "WARN")
            return

        # Fallback: a turn that produced no text_delta (rare) still has its final
        # answer in the result event -> emit it once so the reply isn't empty.
        if total == 0 and result_text:
            try:
                self._sse(self._chunk(cid, created, model, {"content": result_text}, None))
                total = len(result_text)
            except Exception:
                pass

        if proc.returncode not in (0, None):
            try:
                err = (proc.stderr.read() or "")[:200]
            except Exception:
                err = ""
            log(f"Claude exited {proc.returncode}: {err}", "WARN")

        try:
            self._sse(self._chunk(cid, created, model, {}, stop_reason))
            self._sse_raw("data: [DONE]")
        except Exception:
            pass
        log(f"Streamed response ({total} chars), stop_reason={stop_reason}")

    # --- non-streaming path ---------------------------------------------
    def _handle_nonstream(self, proc, prompt, model):
        try:
            stdout, stderr = proc.communicate(input=prompt, timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            self._json(504, {"error": "claude timeout"})
            log("Claude timeout", "ERROR")
            return

        texts = []
        stop_reason = "end_turn"
        if stdout:
            for line in stdout.strip().split("\n"):
                if not line:
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if evt.get("type") == "assistant":
                    content = evt.get("message", {}).get("content", {})
                    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
                    for block in blocks:
                        if isinstance(block, dict) and block.get("type") == "text":
                            texts.append(block.get("text", ""))
                elif evt.get("type") == "result":
                    stop_reason = evt.get("stop_reason", "end_turn") or "end_turn"

        text_content = "".join(texts)
        if proc.returncode != 0:
            log(f"Claude exited {proc.returncode}: {(stderr or '')[:200]}", "WARN")

        self._json(200, {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(datetime.now().timestamp()),
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": text_content},
                "finish_reason": stop_reason,
            }],
            "usage": {
                "prompt_tokens": len(prompt.split()),
                "completion_tokens": len(text_content.split()),
                "total_tokens": len(prompt.split()) + len(text_content.split()),
            },
        })
        log(f"Response ({len(text_content)} chars), stop_reason={stop_reason}")


def run_server():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), ProxyHandler)
    server.daemon_threads = True
    log(f"Claude CLI Proxy listening on http://127.0.0.1:{PORT}")
    log(f"Bearer auth: {'enabled' if BEARER_KEY else 'disabled'}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Shutting down...")
        server.shutdown()


if __name__ == "__main__":
    run_server()
