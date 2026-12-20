# Phase 2 read-only API

The v1.3 backend work currently covers health, metadata, the Results log, its
chart and summary, and Combo Research. The service imports shared Python
builders without starting Streamlit or any workers.

From the repository root, install `requirements-api.txt` and start
`uvicorn sports_api.main:app`. Set these variables in the API environment.

| Variable | Value |
|---|---|
| `TURSO_DATABASE_URL` | Turso database URL |
| `TURSO_READ_ONLY_TOKEN` | Turso read-only database token |
| `API_SECRET` | Current bearer token |
| `API_SECRET_PREV` | Optional previous bearer token during rotation |
| `HF_COMMIT_SHA` | Deployed source commit injected by the deployment |

The current metadata config fingerprint covers the public filter values.
Expand its input alongside the read-only Settings payload. Credentials and
tokens are excluded because the fingerprint takes an explicit public payload.

The remaining v1.3 work includes Plays and Combos serving, Settings and its
panels and tools, the Next.js app and proxy, frozen contract schemas, and live
parity checks. Per-pick detail depends on the four research-tab builders. Manual
PrizePicks imports stay in the existing Streamlit workflow for this phase.
