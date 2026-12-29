# IPED LXC Wrapper

A lightweight API wrapper built with **FastAPI**, **Celery**, and **Redis** for on-demand orchestration and transparent reverse proxy routing of [**IPED**](https://github.com/sepinf-inc/IPED) (*Indexador e Processador de Evidências Digitais* / Digital Evidence Indexer and Processor) instances running in Linux Containers (LXC) on **Proxmox VE (PVE)**.

---

## 📌 Overview

The **IPED LXC Wrapper** simplifies and automates the lifecycle management of [IPED](https://github.com/sepinf-inc/IPED) digital forensic processing environments virtualized in Proxmox VE. 

Via a unified REST API, external client systems can provision IPED LXC containers on demand, track container startup status, and interact seamlessly with the internal IPED Web API via a transparent reverse proxy—all while leveraging automatic session inactivity timeouts (TTL) to automatically shut down containers when no longer in use, saving server compute resources.

---

## ✨ Features

- **On-Demand Orchestration (`/v1/instances`)**: Spawns pre-configured LXC containers in Proxmox VE, waits for network IP acquisition, and validates service readiness.
- **Transparent Reverse Proxy Routing (`/proxy/{session_id}/{path}`)**: Dynamically routes incoming HTTP requests to the target container's IPED Web API, automatically injecting container-specific authentication credentials (`Authorization: Bearer`).
- **Automatic Session & TTL Management**: Enforces inactivity timeouts (e.g., 2 hours) using Redis Keyspace Expiration events (`notify-keyspace-events "Ex"`) to automatically terminate idle LXC containers.
- **Development & Testing Mode (`MOCK_MODE`)**: Built-in mock engine that allows local development and unit testing without requiring a live Proxmox VE cluster.
- **Asynchronous Task Processing**: Powered by Celery workers to handle background container boot polling, health verifications, and graceful container shutdowns.
- **Authentication & Security**: Protects wrapper endpoints via configurable `X-API-Key` headers and isolates public API keys from internal container credentials.

---

## 📚 Project Documentation

Detailed technical deployment and configuration guides are available in the following repository files:

| Document | Description |
| :--- | :--- |
| 📖 [**Proxmox VE & IPED Container Setup Guide**](setup_proxmox.md) | Step-by-step instructions for Proxmox VE API role/token configuration (`VM.Audit`, `VM.PowerMgmt`), systemd IPED Web API service setup, and Nginx reverse proxy configuration inside LXC containers. |
| 🚀 [**IPED LXC Wrapper Deployment Guide**](setup_wrapper_lxc.md) | Complete guide for deploying the Wrapper API service (FastAPI, Redis, Celery Worker) inside a dedicated LXC container, including automated and manual setup options. |

### 🛠️ Automation Scripts & Configuration

- ⚙️ [`setup_wrapper_lxc.sh`](setup_wrapper_lxc.sh): Shell script for automated installation of OS packages, Redis security tuning, Python venv creation, and Systemd service installation.
- 🔄 [`update_wrapper_lxc.sh`](update_wrapper_lxc.sh): Automation script to pull the latest code updates via Git, update Python dependencies, fix permissions, and restart services.
- 📋 [`.env.example`](.env.example): Environment variable template file containing all configuration keys.

---

## 🏗️ System Architecture

```
                         +-----------------------+
                         |       API Client      |
                         +-----------+-----------+
                                     | (X-API-Key)
                                     v
                         +-----------+-----------+
                         |  IPED LXC Wrapper API |
                         |    (FastAPI / 8000)   |
                         +-----+-----------+-----+
                               |           |
            +------------------+           +------------------+
            | Async Tasks                                     | Proxy Request
            v                                                 v
  +---------+---------+                             +---------+---------+
  |   Celery Worker   |                             |   Redis Storage   |
  | (Boot verification|                             | (Sessions & TTL)  |
  +---------+---------+                             +---------+---------+
            |                                                 | (Expired Event)
            | REST API (Token)                                v
            v                                       +---------+---------+
  +---------+---------+                             | Expired Listener  |
  |    Proxmox VE     |                             +---------+---------+
  |  (Start/Stop LXC) |                                       |
  +---------+---------+                                       | Stop LXC
            |                                                 v
            +-----------------------+-------------------------+
                                    |
                                    v
                        +-----------+-----------+
                        |   LXC IPED Container  |
                        | Nginx (80) -> IPED(8080)|
                        +-----------------------+
```

---

## 🚀 Getting Started

### 1. Environment Configuration

Create a `.env` file from the provided `.env.example` template:

```bash
cp .env.example .env
```

Configure the environment variables according to your deployment target:

```env
# Client authentication key for accessing the Wrapper API
API_KEY=your-secure-wrapper-api-key

# Set to True for local development/testing; False for production Proxmox integration
MOCK_MODE=True

# Proxmox VE API Configuration (required when MOCK_MODE=False)
PROXMOX_HOST=192.168.1.100
PROXMOX_PORT=8006
PROXMOX_USER=wrapper-api@pve
PROXMOX_TOKEN_NAME=wrapper-token
PROXMOX_TOKEN_VALUE=your-token-uuid-value

# Redis Storage Configuration
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_PASSWORD=your-redis-password
SESSION_TTL=7200
```

### 2. Local Execution with Docker Compose

To launch the development stack (FastAPI App + Redis) locally using Docker Compose:

```bash
docker-compose up -d --build
```

Access interactive API documentation in your browser:
- **Swagger UI**: `http://localhost:8001/docs`
- **ReDoc**: `http://localhost:8001/redoc`

### 3. Production Deployment in LXC

To deploy the Wrapper on a dedicated LXC container in Proxmox VE, refer to the [**IPED LXC Wrapper Deployment Guide**](setup_wrapper_lxc.md) or execute the automated setup script:

```bash
chmod +x setup_wrapper_lxc.sh
sudo ./setup_wrapper_lxc.sh
```

---

## 🔗 API Endpoint Overview

### 🟢 Health Check
- `GET /ping`: Returns service operational status and active `mock_mode` state.

### 📦 Instance Orchestration (`/v1/instances`)
- `POST /v1/instances/start`: Triggers LXC container start in Proxmox and registers session state in Redis.
- `GET /v1/instances/status/{session_id}`: Polls container boot verification and IPED API readiness status.
- `POST /v1/instances/stop/{session_id}`: Manually terminates a session and requests container shutdown in Proxmox.

### 🔄 Reverse Proxy Routing (`/proxy/{token}`)
All proxy routes automatically validate the session token, refresh the sliding TTL, strip external auth headers, and inject `Authorization: Bearer <iped_api_key>` (except public health endpoints).

**MCP (Model Context Protocol — Streamable HTTP):**
- `POST /proxy/{token}/mcp`: Stateless JSON-RPC 2.0 endpoint forwarded verbatim to IPED's native `/mcp` server (supports single messages and batch arrays, `initialize`, `notifications/*`, `ping`, `tools/*`, `resources/*`, `prompts/*`).
  - Preserves HTTP status semantics: `200 OK` (including JSON-RPC errors `-32700`..`-32603` and `result.isError: true`), `202 Accepted` (empty body for notifications / notification-only batches), `401 Unauthorized`, and `403 Forbidden`.
  - Sets `Cache-Control: no-store` on `POST` responses, forwards `Accept`, `MCP-Protocol-Version`, and `Mcp-Session-Id`, and exposes `MCP-Protocol-Version` and `Mcp-Session-Id` via CORS.
  - Accepts `X-API-Key: <API_KEY>` (primary) or `Authorization: Bearer <API_KEY>` (fallback scoped to `/mcp`) at the proxy edge; read-only enforcement is delegated to IPED's native `--read-only` flag.
- `GET /proxy/{token}/mcp` & `DELETE /proxy/{token}/mcp`: Forwarded transparently to IPED (`405 Method Not Allowed` with `Allow: POST` for IPED's stateless MCP server).
- `OPTIONS /proxy/{token}/mcp`: CORS preflight / options support.

**IPED Web API v2 (Recommended):**
- **Health, Search, Batch & Facets:**
  - `GET /proxy/{token}/v2/health`: Service health and runtime status (public).
  - `POST /proxy/{token}/v2/search`: Paginated top-K search with structured filters, sorting, cursor pagination, and selective field projection.
  - `POST /proxy/{token}/v2/docs`: Multi-case batch document retrieval with DocValues-first field projection.
  - `POST /proxy/{token}/v2/facets`: DocValues facet counts, virtual fields (`bookmarks`, `selected`), and numeric/date ranges (allowed in `--read-only`).
  - `GET /proxy/{token}/v2/schema/fields`: Consolidated field schema discovery (`?sourceID=`).
  - `GET /proxy/{token}/v2/categories/tree`: Hierarchical category tree with precomputed item counts (`?sourceID=`).
  - `GET /proxy/{token}/v2/stats`: Aggregated case statistics and top leaf categories (`?topCategories=10`).
- **Document Relations & Links:**
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/children`: Paginated direct children (`PARENTID:<id>`).
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/parent`: Immediate parent via `PARENTID` DocValues.
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/ancestors`: Bottom-up ancestor chain (`[parent, ..., root]`).
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/duplicates`: Cross-case items sharing the same `hash` (`?sources=`).
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/references`: Items referenced by the document (`?sources=`).
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/referenced-by`: Items referencing the document (`?sources=`).
- **Paginated Text & Sandboxed Previews:**
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/text`: Disk-LRU-cached paginated text (`?offset=0&length=32768`) with `Accept: application/json` or `Accept: text/plain` (`X-Total-Chars`, `X-Text-Offset`, `X-Text-Length`, `X-Has-More`).
  - `GET /proxy/{token}/v2/sources/{sourceID}/docs/{doc_id}/preview`: Pre-generated preview (`iped/view` or read-only H2 `previews.mv.db`) preserving IPED's anti-XSS CSP headers.
- **Bookmarks v2 (mutating routes return `403 Forbidden` when IPED runs with `--read-only`):**
  - `GET /proxy/{token}/v2/bookmarks`: List bookmarks with global/per-source counts, comments, `inReport`, and `color`.
  - `POST /proxy/{token}/v2/bookmarks/{name}`: Create bookmark (`201 Created`).
  - `DELETE /proxy/{token}/v2/bookmarks/{name}`: Delete bookmark from all sources (`204 No Content`).
  - `PUT /proxy/{token}/v2/bookmarks/{name}/comment`: Update bookmark comment.
  - `PUT /proxy/{token}/v2/bookmarks/{name}/items`: Add/remove explicit batch of documents.
  - `POST /proxy/{token}/v2/bookmarks/{name}/apply-query`: Bulk add/remove bookmark for all items matching a query.

**IPED Web API v1 (Backward Compatibility & Media Streaming):**
- `GET /proxy/{token}/health`: Health check alias (public).
- `GET /proxy/{token}/sources`: List forensic sources.
- `GET /proxy/{token}/sources/{sourceID}/docs/{doc_id}`: Get document metadata/properties.
- `GET /proxy/{token}/sources/{sourceID}/docs/{doc_id}/content`: Stream raw binary document content.
- `GET /proxy/{token}/sources/{sourceID}/docs/{doc_id}/text`: Stream extracted text content.
- `GET /proxy/{token}/sources/{sourceID}/docs/{doc_id}/thumb`: Stream document JPEG thumbnail.
- `GET /proxy/{token}/search`: Legacy v1 search.

---

## 📑 Documentation Index

- 📄 [README.md](README.md)
- 📖 [setup_proxmox.md](setup_proxmox.md)
- 🚀 [setup_wrapper_lxc.md](setup_wrapper_lxc.md)
- ⚙️ [setup_wrapper_lxc.sh](setup_wrapper_lxc.sh)
- 🔄 [update_wrapper_lxc.sh](update_wrapper_lxc.sh)
- 📋 [.env.example](.env.example)
