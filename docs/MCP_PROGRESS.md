# MCP Streamable HTTP — progress (issue #1)

## Resume here

Next action (**maintainer**): test branch
`feat/mcp-streamable-http-claude-connector` locally, apply the `deploy.yml`
fix below (the GitHub App used by the agent lacks `workflows` permission, so
it could not push that one file), then set the owner-auth env vars on Render
(`MCP_PRIVATE_TOKEN` and/or the WorkOS OAuth vars — exact steps in README
"Connect as a Claude custom connector"), merge when satisfied, redeploy, and
add `https://hello-agent-alp-kiro.onrender.com/mcp/full` as a Claude custom
connector to sign in and confirm all 13 tools (step 1.9; the public `/mcp`
URL still gives anyone the 8 read-only tools). Do not run `mcp-publisher`
before that live check passes (step 2.4 is maintainer-only). Never paste
the token or provider secrets in chat — Render dashboard only.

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
| 3.1 | Owner auth design: public `/mcp` (8) + authenticated `/mcp/full` (13), 401 challenge so Claude starts OAuth (maintainer asked 2026-12-16 for BOTH token and OAuth, superseding issue #1's OAuth-out-of-scope) | done | 2026-12-16 |
| 3.2 | Private token unlock (`MCP_PRIVATE_TOKEN`; Bearer / `X-API-Key` / `X-Auth-Token` / `X-MCP-Token`, constant-time compare) | done | 2026-12-16 |
| 3.3 | OAuth resource server (`MCP_OAUTH_ISSUER`, RFC 9728 metadata, JWKS JWT validation, subject/email allowlist) | done (code + tests) | 2026-12-16 |
| 3.4 | Auth tests + live local curl check of both endpoints | done | 2026-12-16 |
| 3.5 | Provider account (WorkOS), Render env vars, live Claude sign-in test | blocked (maintainer) | 2026-12-16 |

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

- **Owner auth = separate `/mcp/full` endpoint, not step-up on `/mcp`.**
  Claude starts OAuth sign-in only on a real `401` and ignores a
  `WWW-Authenticate` header on a `200` (Anthropic connector-auth docs, read
  2026-12-16), so an endpoint that answers `200` with 8 tools would never
  trigger sign-in. `/mcp/full` therefore 401s unauthenticated requests with
  `WWW-Authenticate: Bearer resource_metadata=".../.well-known/oauth-protected-resource/mcp/full", scope="openid profile email"`
  and exposes all 13 tools once authenticated. The public `/mcp` is
  unchanged for anonymous callers (8 tools), and a valid credential sent
  there also unlocks 13 (static-header clients can use either URL); an
  invalid credential there still gets the public 8 rather than a 401 whose
  metadata `resource` would not match the requested URL.
- **Both unlock methods, either sufficient.** Private token
  (`MCP_PRIVATE_TOKEN`, unset = disabled) via `Authorization: Bearer`,
  `X-API-Key` or `X-Auth-Token` (the header names Claude `static_headers`
  supports) plus `X-MCP-Token` for other clients, compared with
  `hmac.compare_digest`. OAuth via env-configured issuer, no hardcoded
  provider: `MCP_OAUTH_ISSUER`, `MCP_OAUTH_AUDIENCE` (default
  `<MCP_PUBLIC_BASE_URL>/mcp/full`), `MCP_OAUTH_JWKS_URL` (default
  discovered from RFC 8414/OIDC metadata, issuer verified),
  `MCP_OAUTH_ALLOWED_SUBJECTS` / `MCP_OAUTH_ALLOWED_EMAILS` allowlists so
  only the maintainer's account unlocks write tools. JWT validation checks
  signature (JWKS, cached 1 h, refetch once on kid miss), `iss`, `aud`,
  `exp`; asymmetric algorithms only. RFC 9728 metadata is served at both
  `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-protected-resource/mcp/full`, only when OAuth is
  configured (404 otherwise). Recommended provider: WorkOS AuthKit (CIMD +
  DCR toggles, resource indicators); exact maintainer steps in README.
- **New dependency `PyJWT[crypto]==2.15.1`** for JWT/JWKS verification —
  hand-rolling RSA/ECDSA verification would be a security liability. Import
  is optional at runtime: if missing, OAuth fails closed while the public
  endpoint and private token keep working.

## Dated log

- 2026-12-16 — Steps 3.1–3.4 (maintainer chose BOTH private token and
  OAuth, superseding issue #1's OAuth-out-of-scope): implemented
  `/mcp/full` with 401 + RFC 9728 challenge, private-token header auth, and
  OAuth resource-server JWT validation in `hello-agent-alp-kiro/server.py`;
  README Connect section rewritten with the shortest token and WorkOS
  AuthKit setups; `.env.example` documents every new env var;
  `PyJWT[crypto]==2.15.1` added to requirements. Added
  `tests/test_mcp_auth.py` (18 tests: endpoint split, 401 challenge, PRM
  shape/404, token via all four headers, wrong-token behavior, OAuth
  valid/discovery/bad-signature/expired/wrong-aud/wrong-iss, subject and
  email allowlists, JWKS kid-miss refetch) using a locally generated RSA
  keypair with stubbed JWKS. Full suite: `python -m unittest discover -s
  tests` → **33 tests OK** (15 transport + 18 auth). Live curl check
  against uvicorn with token + OAuth env set: public `/mcp` tools/list → 8;
  `/mcp/full` unauthenticated → 401 with `resource_metadata` challenge;
  `/mcp/full` with `X-API-Key` → 13; wrong token → 401; PRM document
  correct; `/health` ok. No provider account created, no secrets set, no
  redeploy, `mcp-publisher` not run.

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

- 1.9 / 3.5 live verification — **maintainer**: test this branch; generate
  the private token (`openssl rand -hex 32`) and/or create the WorkOS
  AuthKit project (enable CIMD + DCR, add resource indicator
  `https://hello-agent-alp-kiro.onrender.com/mcp/full` as default, create
  your user); set `MCP_PRIVATE_TOKEN` / `MCP_OAUTH_ISSUER` /
  `MCP_PUBLIC_BASE_URL` / `MCP_OAUTH_ALLOWED_EMAILS` in the Render
  dashboard (never in chat or git); merge, redeploy to Render (agent must
  not redeploy), then add the live `/mcp/full` URL as a Claude custom
  connector, sign in (or enter the static token header), and confirm all
  13 tools list; confirm the public `/mcp` URL still lists only 8.
- 2.4 registry publish — **maintainer**: run the documented
  `mcp-publisher` commands only after 1.9 passes (agent must not run them).
  `server.json` still points at the public `/mcp` URL (8 read-only tools),
  which is the right listing for other people.
- Setting `MCP_EXPOSE_WRITE_TOOLS=true` on the public Render service would
  expose write tools unauthenticated — do not do that; use `/mcp/full`
  with the token/OAuth instead.
