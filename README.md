# LLM Auth Proxy

A lightweight, multi-protocol reverse proxy that adds API key authentication to local LLM backends. Supports Ollama, llama.cpp, and ComfyUI. Written in Python with zero external dependencies.

## Table of Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Usage](#usage)
- [Protocol Modes](#protocol-modes)
- [API Key Authentication](#api-key-authentication)
- [Public Endpoints](#public-endpoints)
- [WebSocket Support](#websocket-support)
- [Logging](#logging)
- [Examples](#examples)

## Requirements

- Python 3.9 or later
- No external Python packages required

## Installation

### Debian 12 (Bookworm)

Python 3.11 is included in the base Debian 12 installation. If it's missing for any reason:

```bash
sudo apt update
sudo apt install -y python3
```

Copy `ollama_proxy.py` to your preferred location:

```bash
cp ollama_proxy.py /usr/local/bin/ollama_proxy.py
chmod +x /usr/local/bin/ollama_proxy.py
```

## Usage

```
python3 ollama_proxy.py <--ollama|--llamacpp|--comfyui> <listen_port> <backend_ip:port> [api_key]
```

### Arguments

| Argument | Required | Description |
|----------|----------|-------------|
| `--ollama` | One of three | Ollama backend mode (HTTP only) |
| `--llamacpp` | One of three | llama.cpp backend mode (HTTP only) |
| `--comfyui` | One of three | ComfyUI backend mode (HTTP + WebSocket) |
| `listen_port` | Yes | Port the proxy listens on |
| `backend_ip:port` | Yes | Address of the backend server |
| `api_key` | No | API key to require from clients (omit for no auth) |

## Protocol Modes

### Ollama (`--ollama`)

HTTP-only proxying for Ollama backends. The client's `Authorization` header is **stripped** before forwarding to the backend because Ollama accepts any API key without validation. This prevents leaking client credentials to a backend that doesn't check them.

Use this mode when you need to gate access to an Ollama instance that has no real authentication.

### llama.cpp (`--llamacpp`)

HTTP-only proxying for llama.cpp server backends. The client's `Authorization` header is **passed through** to the backend because llama.cpp supports real API key authentication via its `--api-key` flag.

Use this mode when you want an additional authentication layer in front of llama.cpp, or when you want centralized logging without interfering with llama.cpp's native auth.

### ComfyUI (`--comfyui`)

HTTP and WebSocket proxying for ComfyUI backends. The client's `Authorization` header is **passed through** to the backend. WebSocket connections (used by ComfyUI for real-time execution progress) are proxied transparently via raw TCP relay.

Use this mode to add authentication to ComfyUI, which has no built-in server authentication.

## API Key Authentication

### With API key (recommended for Ollama)

When an API key is provided on the command line, clients must include it in every request as a Bearer token:

```
Authorization: Bearer <your_api_key>
```

Requests without a valid key receive a `401 Unauthorized` response:

```json
{"error":"unauthorized"}
```

Public endpoints (see below) are exempt from authentication.

### Without API key (passthrough mode)

When the API key argument is omitted, the proxy performs **no authentication**. All requests are forwarded to the backend. If a client sends an `Authorization` header anyway, it is passed through to the backend unchanged (useful when the backend itself handles auth, as with llama.cpp).

### Recommendation by backend

| Backend | API key on proxy? | Why |
|---------|-------------------|-----|
| Ollama | **Recommended** | Ollama has no real auth — accepts any key or none. The proxy is the only gate. |
| llama.cpp | Optional | llama.cpp has native `--api-key` support. The proxy adds a second layer or centralized logging. |
| ComfyUI | Optional | ComfyUI has no server auth. Use the proxy key, or handle auth in your frontend. |

## Public Endpoints

These endpoints are accessible without authentication, even when an API key is configured. They allow health checks and client compatibility without credentials.

| Mode | Public Endpoints |
|------|-----------------|
| `--ollama` | `GET /` , `GET /api/version` |
| `--llamacpp` | `GET /health` |
| `--comfyui` | `GET /` |

## WebSocket Support

WebSocket proxying is only available in `--comfyui` mode. ComfyUI uses WebSocket connections (typically at `/ws`) for real-time workflow execution updates.

The proxy detects WebSocket upgrade requests and establishes a transparent bidirectional TCP relay between the client and the backend. No WebSocket frames are inspected or modified — the connection is a raw pass-through.

In `--ollama` and `--llamacpp` modes, WebSocket upgrade requests receive a `404 Not Found` response.

## Logging

### Log file

All requests are logged to `ollama_proxy.log` in the current working directory and to stderr (console).

### Log format

The log format extends Apache2 Combined Log Format with two additional fields for the backend address and protocol:

```
<client_ip> - - [<timestamp>] "<method> <path> <http_version>" <status> <bytes> "<referer>" "<user-agent>" <backend_ip:port> <protocol>
```

Example log lines:

```
5.252.53.4 - - [12/Apr/2026:03:42:08 -0600] "POST /api/chat HTTP/1.1" 200 1547 "-" "Mozilla/5.0" 192.168.15.103:11434 ollama
10.0.0.5 - - [12/Apr/2026:04:15:22 -0600] "GET /api/tags HTTP/1.1" 401 24 "-" "curl/7.88.1" 192.168.15.103:11434 ollama
10.0.0.5 - - [12/Apr/2026:04:15:30 -0600] "WEBSOCKET /ws CONNECT" 101 - "-" "-" 192.168.1.50:8188 comfyui
10.0.0.5 - - [12/Apr/2026:04:20:01 -0600] "WEBSOCKET /ws DISCONNECT" 101 - "-" "-" 192.168.1.50:8188 comfyui
```

### Compatibility with Apache2 log analyzers

The first seven fields match Apache2 Combined format exactly. Tools like GoAccess, AWStats, or Webalizer can parse the logs directly. The two trailing fields (backend address and protocol) are ignored by most parsers or can be included via custom format strings.

For GoAccess:

```bash
goaccess ollama_proxy.log --log-format='%h - - [%d:%t %^] "%r" %s %b "%R" "%u" %^ %^' --date-format='%d/%b/%Y' --time-format='%H:%M:%S'
```

## Examples

### Ollama with authentication

Protect an Ollama instance running on a remote server:

```bash
python3 ollama_proxy.py --ollama 11434 192.168.15.103:11434 my_secret_key_here
```

Test:

```bash
# Rejected — no key
curl http://localhost:11434/api/tags

# Accepted
curl -H "Authorization: Bearer my_secret_key_here" http://localhost:11434/api/tags

# Public endpoint — always works
curl http://localhost:11434/
```

### Ollama without authentication (logging only)

Use the proxy purely for request logging without auth:

```bash
python3 ollama_proxy.py --ollama 11434 192.168.15.103:11434
```

### llama.cpp with dual authentication

Add a proxy key in front of llama.cpp's native auth:

```bash
# llama.cpp started with: llama-server --api-key backend_key --port 8080
python3 ollama_proxy.py --llamacpp 9090 localhost:8080 proxy_key
```

Clients need the proxy key. The proxy also forwards the client's `Authorization` header to llama.cpp, so if llama.cpp has its own `--api-key`, the client must send the **proxy's** key (not llama.cpp's key) since the proxy validates and then forwards the original header.

### llama.cpp passthrough

Let llama.cpp handle its own auth, use the proxy for logging:

```bash
python3 ollama_proxy.py --llamacpp 9090 localhost:8080
```

### ComfyUI with authentication

Protect a ComfyUI instance with WebSocket support:

```bash
python3 ollama_proxy.py --comfyui 8188 192.168.1.50:8188 comfy_secret
```

The proxy handles both HTTP requests and WebSocket connections. Clients connecting to the ComfyUI web UI through the proxy will need to include the Bearer token for API calls, but `GET /` (the web UI itself) is public.

### Running as a systemd service

Create `/etc/systemd/system/llm-proxy.service`:

```ini
[Unit]
Description=LLM Auth Proxy
After=network.target

[Service]
Type=simple
User=nobody
WorkingDirectory=/var/log/llm-proxy
ExecStart=/usr/bin/python3 /usr/local/bin/ollama_proxy.py --ollama 11434 192.168.15.103:11434 your_api_key
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo mkdir -p /var/log/llm-proxy
sudo systemctl daemon-reload
sudo systemctl enable --now llm-proxy
```

The log file will be written to `/var/log/llm-proxy/ollama_proxy.log`.
