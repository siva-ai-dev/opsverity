# OpsVerity

OpsVerity watches applications that run in Docker Compose. When one breaks, it finds what changed, tests a fix in a **Replica Sandbox** (a temporary, isolated copy with empty storage), and asks a person before changing the running application.

**A fix is called "proven" only if the replica first fails in the same way as the live app, and then recovers when the fix is applied.**

![An incident where Umami lost its database](docs/images/incident.png)

## Run it

You need Docker Desktop and Python 3.12 or newer.

```bash
./scripts/start.sh
```

Open http://127.0.0.1:8501. The password is the value after `OPSVERITY_PASSWORD=` in the new `.env` file. Refreshing the page signs you out.

The dashboard is a separate Streamlit process that only calls the FastAPI backend. The API reference is at http://127.0.0.1:8400/docs.

Then cause a planned failure in another terminal:

```bash
.venv/bin/python examples/miniflux/break.py listen
```

| Failure | What happens |
|---|---|
| `listen` | A wrong setting is found, and the old value is proven |
| `image` | A release that crashes is rolled back |
| `database` | The stopped database is started |
| `password` | No allowed fix, so a person is asked |
| `reset` | Returns to the original settings |

The example application is [Miniflux](https://miniflux.app), an open-source feed reader.

## A second application: Umami

[Umami](https://umami.is) is open-source website analytics. It was connected with a settings file and runbooks, and no Umami code in OpsVerity.

```bash
./scripts/start.sh miniflux umami
.venv/bin/python examples/umami/break.py database
```

Umami's own heartbeat still says "ok" when its database is down. The `database` check in [opsverity.yaml](examples/umami/opsverity.yaml) catches it. The other failures are `port`, `image`, `password` and `reset`.

## AI steps

Add a key to `.env` to turn them on. Without a key, OpsVerity uses rules only.

```
GROQ_API_KEY=your_key
```

1. **Investigator** reads the redacted logs, the settings and what changed, then lists likely causes. Each cause must cite its evidence.
2. **Knowledge** searches the runbooks and past incidents by meaning and by words. The search model runs on your machine.
3. **Fix planner** picks from the actions that `opsverity.yaml` allows, or says that none fits.

The model cannot run anything. Its fix must pass the safety rules, the Replica Sandbox and your approval. If the model fails, the rules continue alone. An investigation makes two model calls.

Redacted logs and non-secret settings go to the model provider. Redaction can miss an unusual secret, so set `ai.enabled: false` for an app with sensitive logs. To use another provider with an OpenAI-style API, set `OPSVERITY_LLM_URL`, `OPSVERITY_LLM_MODEL` and `OPSVERITY_LLM_KEY`.

## Connect another application

Write an `opsverity.yaml` like [the Miniflux one](examples/miniflux/opsverity.yaml). It lists the health checks and the only actions OpsVerity may take. Anything not listed is refused.

## Tests

```bash
set -a; . ./.env; set +a
export OPSVERITY_DATABASE_URL="postgresql://opsverity:$OPSVERITY_DB_PASSWORD@127.0.0.1:55432/opsverity"
.venv/bin/pytest -n 4 tests/test_unit.py tests/test_api.py tests/test_ui.py tests/test_ai.py
.venv/bin/pytest -n 6 tests/test_e2e.py     # real containers; three tests also call the model if a key is set
```

## Current limits

- The AI has been tried on only a few planned failures, and the runbooks cover those failures. Its accuracy has not been measured yet.
- Two applications have been tested: Miniflux and Umami. Both use PostgreSQL.
- There is one user, and OpsVerity runs on the same machine as the application.
- Docker access is kept in one module, but not yet in a separate process.

See [the design](docs/DESIGN.md).
