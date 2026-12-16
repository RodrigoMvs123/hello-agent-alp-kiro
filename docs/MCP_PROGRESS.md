# MCP Streamable HTTP — progress (issue #1)

## Resume here

Next action (**maintainer**): test branch
`feat/mcp-streamable-http-claude-connector` locally, apply the `deploy.yml`
fix below (the GitHub App used by the agent lacks `workflows` permission, so
it could not push that one file), merge when satisfied, redeploy to Render,
and add `https://hello-agent-alp-kiro.onrender.com/mcp` as a Claude custom
connector (step 1.9). Do not run `mcp-publisher` before that live check
passes (step 2.4 is maintainer-only).

## Status

| Step | Description | Status | Date |
|---|---|---|---|
| 1.1 | Create `docs/MCP_PROGRESS.md` before any code change | done | 2026-12-16 |
| 1.2 | Re-implement `/mcp` on Streamable HTTP; negotiate `protocolVersion`; 202 for notifications; POST + GET/DELETE per spec | done | 2026-12-16 |
| 1.3 | Keep REST endpoints and Kiro localhost config working; no tool-behavior change | done | 2026-12-16 |
| 1.4 | Add CORS | done | 2026-12-16 |
| 1.5 | Tool `title` + `readOnlyHint`/`destructiveHint` from the card's `readonly` | done | 2026-12-16 |
| 1.6 | Public `/mcp` read-only by default; write tools gated by `MCP_EXPOSE_WRITE_TOOLS` (default `false`); reject local paths in `ingest_media` unless flag on | done | 2026-12-16 |
| 1.7 | Fix `deploy.yml` paths / pip install location; remove `python312.exe`; correct tool counts + Connect section if actually wrong | blocked (deploy.yml only) | 2026-12-16 |
| 1.8 | Verify locally: curl `initialize`, `tools/list`, `tools/call`; MCP Inspector | done | 2026-12-16 |
| 1.9 | After redeploy: repeat against live URL, add as Claude custom connector | blocked (maintainer) | 2026-12-16 |
| 2.1 | Read current MCP Registry publishing docs/schema | done | 2026-12-16 |
| 2.2 | Add root `server.json` (remote `streamable-http`) | done | 2026-12-16 |
| 2.3 | Validate `server.json` against the schema, record result | done | 2026-12-16 |
| 2.4 | Document exact `mcp-publisher` login/publish commands (maintainer runs them) | done | 2026-12-16 |

## Verified facts (2026-12-16, against `main` @ `5f90f3a`)

Tool counts were verified in code, not taken from the issue draft:

- Code / agent card: **13 tools** in `hello-agent-alp-kiro/agent.alp.json`,
  all 13 wired in the `TOOLS` dict in `hello-agent-alp-kiro/server.py`.
  Read-only (`readonly: true`, 9): `greet`, `echo`, `get_agent_card`, `chat`,
  `search_knowledge`, `web_search`, `recall`, `search_knowledge_db`,
  `summarize_topic_updates`.
  Write (`readonly: false`, 4): `remember`, `forget`, `research_topic`,
  `ingest_media`.
- `README.md`: the Tools table lists **all 13** tools. One stale line remains:
  the Endpoints table says "Execute any of the 11 tools".
- `AVAILABLE_TOOLS.txt`: lists **all 13** tools (1–11 in the main body,
  12 `research_topic` and 13 `summarize_topic_updates` appended after the
  first "END OF TOOLS DOCUMENTATION" marker), but the header says
  "Total Available Tools: 11" and the footer "Total Tools Documented: 11",
  and its read-only/read-write category lists omit the two topic tools.
  So the maintainer is right that every tool is listed in both files; only
  the stated totals (and the category lists) are stale. Step 1.7 corrects
  exactly those, nothing else about the listings.
- Deployment target is Render: README Live Demo
  (`https://hello-agent-alp-kiro.onrender.com`), root `Dockerfile` copies
  `hello-agent-alp-kiro/` into the image and runs `uvicorn server:app`.
  `hello-agent-alp-kiro/render.yaml` exists but is not at the repo root.
- `deploy.yml` is indeed broken as the issue says: its `paths:` filter uses
  root-level `agent.alp.json`, `server.py`, `requirements.txt` (the real
  files live under `hello-agent-alp-kiro/`), and it runs
  `pip install -r requirements.txt` at the root where no such file exists.
- `python312.exe` (26 MB) is tracked at the repo root even though
  `.gitignore` already lists it.
- Current `/mcp`: `GET` is legacy HTTP+SSE and tells the client to POST to
  `http://localhost:{PORT}/mcp?session_id=...`; `POST` hardcodes
  `protocolVersion: 2024-11-05`, returns `200 {"ok": true}` for
  notifications, and `_mcp_tools_list()` drops `readonly` and has no `title`.
  There is no CORS middleware.

## Decisions and reasons

- **Manual Streamable HTTP in the existing FastAPI app, not the `mcp` SDK /
  FastMCP.** The issue prefers FastMCP `stateless_http=True` *if it fits*.
  It does not fit cleanly here: the tool registry is data-driven from
  `agent.alp.json` (sync + async callables in one dict), the app pins
  `fastapi==0.111.0`, and adopting the SDK would force a Starlette/Pydantic
  upgrade plus lifespan/session-manager rewiring of a working server — a
  much larger Render-build risk than the transport change itself. The manual
  implementation follows the Streamable HTTP spec directly (stateless, no
  `Mcp-Session-Id` issued, which the spec permits; `DELETE` → 405) and adds
  no new dependency. Revisit if the stack is upgraded for other reasons.
- **Stateless, no session id.** Matches the issue's `stateless_http=True`
  intent. Clients that receive no `Mcp-Session-Id` simply POST each message.
- **Legacy HTTP+SSE kept on `GET /mcp`** for the existing Kiro localhost
  config (`.kiro/settings/mcp.json`, plain `url`, no `type`), with the
  `endpoint` event fixed to use the request's own base URL instead of
  hardcoded `localhost:{PORT}`, so it also works on Render. A Streamable
  HTTP client that sends `MCP-Protocol-Version` on `GET` gets `405`
  (no server-initiated stream), per spec.
- **Public default tool set = the 8 read-only tools named in the issue.**
  `recall` is `readonly: true` in the card but is *not* in the issue's
  public list, and it reads session memory written by `remember`; exposing
  it unauthenticated would leak that memory while `remember`/`forget` are
  gated. So `recall` is exposed only when `MCP_EXPOSE_WRITE_TOOLS=true`
  (full 13-tool set). REST `GET /tools` and `POST /tools/{name}` are
  unchanged and still expose all 13, as before.
- **Annotations are conservative:** `readOnlyHint` = card `readonly`;
  `destructiveHint` = `not readonly`. Titles are human-readable names
  derived from the tool name.
- **Registry schema:** current official quickstart (read 2026-12-16) uses
  `https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json`,
  remote-only servers use `remotes: [{type: "streamable-http", url}]` and
  omit `packages`; `description` is limited to 100 characters;
  `mcp-publisher login github` + `mcp-publisher publish` are the publish
  commands. The registry is still in preview.

## Dated log

- 2026-12-16 — Step 1.7 (rest): `python312.exe` deleted on this branch
  (commit `721fbd3`). The `deploy.yml` fix could **not** be pushed: GitHub
  returned `403 refusing to allow a GitHub App to create or update workflow
  .github/workflows/deploy.yml without workflows permission`. The exact
  change the maintainer still needs to apply is in Open items below.
  Everything else in 1.7 is done, so the step is marked blocked on that
  one file rather than done.
- 2026-12-16 — Steps 1.7 (partial), 2.2–2.4: fixed `deploy.yml` path filter
  to the real `hello-agent-alp-kiro/` files (+ root `Dockerfile`) and its
  `pip install` to `hello-agent-alp-kiro/requirements.txt` (YAML parses).
  Corrected only the verified-stale counts: README "11 tools" → 13 and a
  Claude custom-connector Connect section added; `AVAILABLE_TOOLS.txt`
  totals 11 → 13, topic tools added to its read-only/read-write lists, MCP
  endpoint description updated. Added root `server.json`
  (`io.github.RodrigoMvs123/hello-agent-alp-kiro`, version 2.0.0, remote
  `streamable-http` → `https://hello-agent-alp-kiro.onrender.com/mcp`,
  88-character description); validated with Python `jsonschema` against the
  official `2025-12-11/server.schema.json` fetched from
  static.modelcontextprotocol.io → **valid**. `mcp-publisher` was not run.
- 2026-12-16 — Steps 1.2–1.6, 1.8: implemented stateless Streamable HTTP in
  `hello-agent-alp-kiro/server.py` (protocol negotiation for 2025-11-25 /
  2025-06-18 / 2025-03-26 / 2024-11-05, 202 for notifications, Accept
  negotiation with JSON or single-event SSE responses, `DELETE` → 405,
  legacy HTTP+SSE `GET` kept with request-derived endpoint URL, CORS,
  tool titles/annotations, read-only-by-default gating behind
  `MCP_EXPOSE_WRITE_TOOLS`, local-path rejection for `ingest_media`).
  Added `tests/test_mcp_streamable_http.py` (15 tests). Local verification
  (venv with `fastapi==0.111.0`, heavy optional deps stubbed, no API keys):
  `python -m unittest discover -s tests -v` → 15 tests OK. Against a real
  `uvicorn` process on 127.0.0.1:8765, curl `initialize` (2025-06-18
  negotiated) → 200, `notifications/initialized` → 202,
  `tools/list` → the 8 read-only tools with titles/annotations,
  `tools/call greet` → greeting + `structuredContent`, legacy SSE `GET` →
  `endpoint` event with the request's own URL, `DELETE` → 405,
  `GET /health` → ok, REST `GET /tools` → all 13 tools. MCP Inspector CLI
  (`npx @modelcontextprotocol/inspector --cli ... --transport http`):
  `tools/list` and `tools/call echo` both succeeded over Streamable HTTP.
- 2026-12-16 — Step 1.1: created this file before any code change, on branch
  `feat/mcp-streamable-http-claude-connector` from `main` @ `5f90f3a`.
  Verified tool counts, deployment target, `deploy.yml`, and `python312.exe`
  as recorded above. Step 2.1: read the official MCP Registry quickstart and
  the 2025-12-11 `server.schema.json`.

## Publishing to the MCP Registry (maintainer only, step 2.4)

Run these only after step 1.9 passes on the live URL. From the repository
root (where `server.json` lives):

```bash
# Install mcp-publisher (pre-built binary; or: brew install mcp-publisher)
curl -L "https://github.com/modelcontextprotocol/registry/releases/latest/download/mcp-publisher_$(uname -s | tr '[:upper:]' '[:lower:]')_$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/').tar.gz" | tar xz mcp-publisher && sudo mv mcp-publisher /usr/local/bin/
mcp-publisher --help
mcp-publisher validate
mcp-publisher login github
mcp-publisher publish
curl "https://registry.modelcontextprotocol.io/v0.1/servers?search=io.github.RodrigoMvs123/hello-agent-alp-kiro"
```

`login github` prints a device code to enter at
https://github.com/login/device. GitHub auth is what authorizes the
`io.github.RodrigoMvs123/*` namespace. The registry is in preview; a
published version is immutable, so bump `version` in `server.json` for any
later update.

## Open items and blockers

- `deploy.yml` fix — **maintainer** (GitHub App lacks `workflows`
  permission). In `.github/workflows/deploy.yml`, change the push `paths:`
  filter from `agent.alp.json` / `server.py` / `requirements.txt` to
  `hello-agent-alp-kiro/agent.alp.json`, `hello-agent-alp-kiro/server.py`,
  `hello-agent-alp-kiro/requirements.txt`,
  `hello-agent-alp-kiro/render.yaml`, `Dockerfile`; and change
  `pip install -r requirements.txt` to
  `pip install -r hello-agent-alp-kiro/requirements.txt`. Until then the
  workflow only runs via manual `workflow_dispatch`, so merging this PR
  will not auto-trigger a Render deploy from the path filter.

- 1.9 live verification — **maintainer**: test this branch, merge, redeploy
  to Render (agent must not redeploy), then add the live `/mcp` URL as a
  Claude custom connector and confirm the 8 read-only tools list.
- 2.4 registry publish — **maintainer**: run the documented
  `mcp-publisher` commands only after 1.9 passes (agent must not run them).
- No OAuth in this issue (out of scope); the public endpoint stays authless
  and read-only by default. Setting `MCP_EXPOSE_WRITE_TOOLS=true` on the
  public Render service would expose write tools unauthenticated — do not
  do that without adding auth first.
