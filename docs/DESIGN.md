# OpsVerity design

OpsVerity responds to incidents in applications that run in Docker Compose. It detects a failure, looks for the cause, and tests a fix in a **Replica Sandbox** before the fix can reach the running application. The Replica Sandbox is a temporary, isolated copy of the application with empty storage.

**Core rule: a fix is called "proven" only if the replica first fails in the same way as the live application, and then recovers when the fix is applied.**

Sections 1 to 10 describe what works today. Ideas that are not built are only in [section 11](#11-planned).

## 1. Scope

- Operational failures: wrong settings, failed releases and stopped services
- Any Docker Compose application, connected through one `opsverity.yaml` file
- Three modes: `observe` explains only, `approve` asks a person, and `auto` applies proven low-risk fixes by itself

It does not change source code, repair data or run migrations.

## 2. Architecture

```mermaid
flowchart LR
    USER[Person] --> UI[Streamlit dashboard]
    UI --> API[FastAPI]
    API --> DB[(PostgreSQL + pgvector)]
    ENGINE[Detector and workflow] --> DB
    ENGINE --> LLM[LLM provider, optional]
    ENGINE --> RUNNER[Runner]
    RUNNER --> LIVE[Live application]
    RUNNER --> SBX[Replica Sandbox]
```

| Part | Responsibility |
|---|---|
| Dashboard | Shows incidents and sends decisions. It only calls the API |
| API | Login, incidents, approvals and pause. It only uses the database |
| Engine | Two background loops: one checks the applications, one works on incidents |
| Runner | The only module that calls Docker. It has a fixed set of operations and takes no free-form commands |

The dashboard is a separate process. The API, engine and runner share one process, so that process has access to Docker, which is close to root access on the host.

## 3. Incident workflow

```mermaid
stateDiagram-v2
    [*] --> Detected
    Detected --> Investigating
    Investigating --> Recovered: already healthy
    Investigating --> Escalated: no cause or no allowed fix
    Investigating --> Verifying: fix proposed
    Verifying --> Verifying: fix failed, try the next one
    Verifying --> Escalated: not proven
    Verifying --> AwaitingApproval: proven
    Verifying --> Applying: proven, low risk, auto mode
    AwaitingApproval --> Applying: approved
    AwaitingApproval --> Recovered: healthy again
    AwaitingApproval --> Escalated: rejected or expired
    Applying --> Investigating: the app changed after the proof
    Applying --> Watching
    Watching --> Resolved: healthy
    Watching --> Escalated: still failing, rolled back
```

- LangGraph saves the state in PostgreSQL after each step, so a restarted OpsVerity continues where it stopped.
- At most two fixes are tested per investigation, and there are at most two investigations per incident.
- A unique index allows one open incident per application.

## 4. Agents

"Agent" here means one step with a clear input and output. Two of them use an LLM.

| Agent | What it does | Method |
|---|---|---|
| Detector | Opens an incident after several failed checks in a row | Rules |
| Investigator | Lists likely causes, each citing evidence | LLM and rules |
| Knowledge | Finds matching runbooks and past incidents | Hybrid search |
| Fix planner | Proposes one typed fix, or says that none fits | LLM and rules |
| Safety | Allows or denies a fix | Rules |
| Verifier | Tests the fix in the Replica Sandbox | Real containers |
| Coordinator | Runs the steps and asks a person when needed | LangGraph |

The rules compare what is running with the last healthy version. They cannot explain a failure where nothing changed; the LLM can, because it also reads the logs and settings. The LLM's plan is tested first and the rules' plans after it. If the LLM is missing or fails, the rules work alone.

Each LLM step is one request with a strict JSON schema that offers only the allowed actions. The model has no tools.

## 5. How a fix is proven

1. **Copy the setup.** Start a separate Compose project from the live configuration, with no published ports, no internet, empty storage, and memory and CPU limits.
2. **Show the failure.** The checks must fail with the same results as in the live application.
3. **Apply the fix** to the replica.
4. **Show the recovery.** All checks must pass three times in a row.
5. **Clean up,** including after an error.

If the replica stays healthy or fails differently, the fix is not proven and a person is asked. This happens for failures that depend on live data or on a long running time. It also catches wrong answers: during testing, the model once blamed a setting that Umami ignores, and the replica stayed healthy.

## 6. Connecting an application

See the [Miniflux](../examples/miniflux/opsverity.yaml) and [Umami](../examples/umami/opsverity.yaml) files. Each one lists the health checks and the only actions allowed:

| Action | Limit |
|---|---|
| `start` | Starts a stopped service |
| `rollback_image` | Returns only to the last healthy image |
| `set_config` | Only listed settings, within a number range or pattern |

OpsVerity does not edit the application's files. A fix is written to a separate Compose override file, and a rollback restores the previous one.

## 7. Runbook search

Runbooks are Markdown files, split at each heading. Each part is stored with a 384-number embedding from a small model that runs locally. A search ranks parts by meaning (pgvector) and by words (PostgreSQL full-text search), then joins the two rankings with reciprocal rank fusion. The best three go to the fix planner. Resolved incidents are added, so later searches can find them.

## 8. Data and API

| Table | Content |
|---|---|
| `apps` | Mode, current checks, last healthy version |
| `incidents` | State, cause, decision, outcome |
| `evidence`, `hypotheses` | Redacted logs and changes, and the causes that cite them |
| `attempts` | Each tested fix, with the checks before and after |
| `agent_runs` | Model, tokens, time and errors of each LLM request |
| `knowledge` | Runbook parts and past incidents |
| `audit_log` | Every action. The database refuses updates and deletes |

| Endpoint | Purpose |
|---|---|
| `POST /api/login` | Sign in; limited to 5 wrong passwords a minute |
| `GET /api/overview` | Applications and recent incidents |
| `GET /api/incidents/{id}` | One incident with its evidence, tests and timeline |
| `POST /api/incidents/{id}/decision` | Approve or reject the fix on the screen |
| `POST /api/apps/{name}/pause` | Pause or resume automation |

## 9. Safety

| Risk | Control |
|---|---|
| The model proposes something dangerous | Typed actions, an allow-list and value limits, checked before the replica and again before the live change |
| A log line tries to instruct the model | The model can only fill in a form, and its fix must still be proven and approved |
| Secrets reach the model provider | Known names and patterns are redacted first. This can miss an unusual secret, so AI is off unless the application turns it on |
| The application changes after a fix is proven | The approval belongs to one plan and one state of the application, and expires after 15 minutes |
| A live fix makes things worse | The application is watched after the change, and a failure rolls it back |

## 10. Deployment

[infra/](../infra) uses OpenTofu, an open-source version of Terraform, to deploy to any single Docker host.

```mermaid
flowchart LR
    USER[Person] -->|localhost| UI[Dashboard]
    subgraph front network
      UI
    end
    UI --> API[API and engine]
    subgraph back network
      DB[(PostgreSQL)]
    end
    API --> DB
    API --> SOCK[Docker socket]
```

- The dashboard runs without root rights and cannot reach the database or Docker.
- Passwords are generated. They are stored in the OpenTofu state file, which must stay private and is not in Git.
- Ports are open only on the host itself. A public server would need a reverse proxy with HTTPS in front.

On every push, [GitHub Actions](../.github/workflows/ci.yml) runs the tests, deploys to a new Linux machine, breaks Miniflux, approves the fix and checks that Miniflux recovers. It also stops if the image has a critical vulnerability that has a fix.

One host is a single point of failure, and OpsVerity runs on the same host as the applications it watches. Both are accepted for this version.

## 11. Planned

None of this is built yet.

- **Evaluation:** 20 planned failures, comparing rules only, one LLM agent and the full workflow, with and without runbook search. It will report correct causes, correct outcomes, false proofs, time and tokens.
- **Runner as its own process,** so that only a small service has access to Docker.
- **User roles,** alert webhooks, metrics and incident reports.
- **A public server** with HTTPS.
