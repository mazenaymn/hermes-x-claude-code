# Hermes × Claude Code — Claude CLI Proxy

Run [Hermes (NousResearch)](https://github.com/NousResearch/hermes-agent) using the local **Claude Code CLI** as its model backend — no API key required. Works with any Claude **Max or Team** subscription.

> **Why?** Hermes' native Anthropic provider is blocked on Team plans ("third-party apps draw from extra usage"). This proxy exposes an OpenAI-compatible endpoint locally so Hermes routes to `claude -p` instead.

---

## Architecture

```
Hermes (CLI / web / desktop / any Hermes platform)
  │  provider: custom:claude-cli → http://127.0.0.1:3333/v1
  ▼
claude_cli_proxy.py   (this repo — Python stdlib, no pip needed)
  │  spawns: claude -p --output-format stream-json --verbose
  │           --permission-mode bypassPermissions
  │           --include-partial-messages   (streaming path only)
  ▼
claude  →  Max/Team subscription (first-party, plan-funded)
```

Claude runs as a **full agent** — its own Bash/Read/Edit tools are active. Hermes acts as the front-end, multi-platform layer, and memory/cron orchestrator. Hermes' native LLM tools are dormant; Claude is the brain.

---

## Files

| File | Purpose |
|------|---------|
| `claude_cli_proxy.py` | OpenAI-compatible server on `:3333` |
| `run-claude-proxy.ps1` | Windows launcher (finds Python in Hermes venv or system) |
| `config.example.yaml` | Hermes `config.yaml` template pointing to this proxy |

---

## Requirements

- Python 3.10+ (no packages — stdlib only)
- [Claude Code CLI](https://github.com/anthropics/claude-code) installed and authenticated
- [Hermes](https://github.com/NousResearch/hermes-agent) installed

---

## Setup

### 1. Start the proxy

```powershell
# Manual (foreground)
python claude_cli_proxy.py

# Or use the launcher (handles venv detection + log redirect)
.\run-claude-proxy.ps1
```

Proxy listens on `http://127.0.0.1:3333`.

### 2. Configure Hermes

Copy `config.example.yaml` to your Hermes config location:

- **Windows**: `%LOCALAPPDATA%\hermes\config.yaml`
- **macOS/Linux**: `~/.hermes/config.yaml` (check your Hermes install docs)

The key section:
```yaml
model:
  default: sonnet
  provider: custom:claude-cli
  base_url: http://127.0.0.1:3333/v1
custom_providers:
- name: claude-cli
  base_url: http://127.0.0.1:3333/v1
  api_key: local
  api_mode: chat_completions
```

### 3. Test it

```powershell
# Direct proxy check
curl.exe -N -s --noproxy '*' http://127.0.0.1:3333/v1/chat/completions `
  -H "Content-Type: application/json" `
  --data-binary '{"model":"sonnet","stream":true,"messages":[{"role":"user","content":"say OK"}]}'

# End-to-end through Hermes
hermes -z "Reply with exactly: OK"
```

---

## Auto-start on Windows (Scheduled Task)

```powershell
$action = New-ScheduledTaskAction `
  -Execute "powershell.exe" `
  -Argument "-NonInteractive -WindowStyle Hidden -File `"$PWD\run-claude-proxy.ps1`""

$trigger = New-ScheduledTaskTrigger -AtLogOn

Register-ScheduledTask `
  -TaskName "Hermes-ClaudeProxy" `
  -Action $action `
  -Trigger $trigger `
  -RunLevel Highest `
  -Force
```

### Restarting after edits — do it this way

`Stop/Start-ScheduledTask` alone leaves the old Python holding port 3333. You must kill the listener:

```powershell
Stop-ScheduledTask -TaskName "Hermes-ClaudeProxy"
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
  Where-Object { $_.CommandLine -like '*claude_cli_proxy*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
# Confirm port is free:
Get-NetTCPConnection -LocalPort 3333 -State Listen -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName "Hermes-ClaudeProxy"
(Invoke-WebRequest "http://127.0.0.1:3333/health" -UseBasicParsing).Content  # → {"status":"ok"}
```

---

## Environment Variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `CLAUDE_PROXY_PORT` | `3333` | Port to listen on |
| `CLAUDE_PROXY_KEY` | *(none)* | Optional Bearer auth token |
| `HERMES_CLAUDE_CWD` | *(unset)* | Working directory for `claude` agent |
| `HERMES_CLAUDE_ADD_DIR` | *(unset)* | Extra directory exposed to `claude` via `--add-dir` |

Set `HERMES_CLAUDE_CWD` to a project folder if you want Claude to have context about your workspace. Otherwise it inherits the launcher's CWD.

---

## How Streaming Works

With `--include-partial-messages` the proxy receives incremental `stream_event → content_block_delta → text_delta` events and forwards each as an OpenAI delta chunk. Between tokens it emits `: keepalive` SSE comments so Hermes never times out during Claude's tool/thinking gaps.

Without streaming it waits for the `result` event and returns the full reply as a single response.

---

## Gotchas

- **`bypassPermissions`** — Claude can run commands and edit files on every message. Accepted trade-off of full-agent mode. Set `HERMES_CLAUDE_CWD` to a safe project dir.
- **Cold start** — each message spawns a fresh `claude -p` (~2–4 s). Streaming hides it by showing tokens as they arrive.
- **Windows IPv6** — use `127.0.0.1` not `localhost` in the config (Hermes/curl may resolve `localhost` to `::1`).
- **Proxy log lags** — PowerShell's `2>` redirect buffers stderr; recent entries may not be flushed immediately.
