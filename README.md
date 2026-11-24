# TaskMate AI

TaskMate AI turns chat requests and meeting notes into proposed Plane Work Items. The intended flow is Agent → Plane
READ → F07 validation → F06 human approval → F07 revalidation → isolated F08 WRITE → read-back/reconciliation.
The project is an integration prototype; completing an offline test suite does not mean the live Plane Gates passed.

## Run the mock UI

From the repository root on Windows:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r ui\requirements.txt
streamlit run ui\app.py
```

The default UI backend is the demo mock. It does not call an LLM or write to Plane.

## Run against Plane Cloud

For live READ, install Node.js >= 18, npx and the Python dependencies in `plane\requirements-live.txt`. Configure the
Plane Cloud URL, workspace slug, READ token, pinned `PLANE_MCP_SERVER_VERSION`, `LLM_API_KEY`, and a local
`TASKMATE_UI_ACTORS_FILE` mapping actors to Plane project/member IDs. Then run:

```powershell
python -m ui.live_review --project-id "<plane-project-uuid>"
```

See [docs/10_PLANE_SETUP.md](./docs/10_PLANE_SETUP.md) for the actor-file format, required values, Gate checks, and
the separate F08 live-WRITE procedure. The live UI still uses a configured actor allowlist, not production
authentication. Never put `PLANE_WRITE_TOKEN` in the shared `.env`.

## Tests

```powershell
python -m pip install -r ui\requirements.txt
python -m pip install -r plane\requirements-live.txt
python -m pytest -q tests ui\tests
```

Tests use mocks/fake transports and must not be reported as live Plane verification. See
[docs/08_TEST_RESULTS.md](./docs/08_TEST_RESULTS.md) for dated Gate evidence and remaining checks.
