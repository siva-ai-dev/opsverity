# OpsVerity design

Status: the core works from detection to rollback, with an LLM investigator and planner and rules as a backup. See "Built so far" below. The rest of this document describes the target for version 1.

## Built so far

| Part | Status |
|---|---|
| Detector, Replica Sandbox, verifier, safety, approval, rollback, audit log, dashboard | Working |
| Investigator and fix planner | Working with an LLM; rules take over if it fails |
| Knowledge search over runbooks and past incidents | Working |
| Runner | A separate module; not yet a separate process |
| Triage, reporter, metrics, alert webhook, user roles | Not built |
| Second application (Umami) | Working |
| Evaluation, CI, AWS | Not built |

Three details differ from the first draft. The replica is generated from the live Compose file, so the owner does not write a replica file. Each application has at most one open incident, because one failure can look different from one check to the next. The dashboard is a separate Streamlit process that calls the API every two seconds instead of using server-sent events.

OpsVerity is an incident response platform for applications that run in Docker Compose. It detects a failure, investigates the cause, and tests a fix in a **Replica Sandbox** before the fix can reach the running application. The Replica Sandbox is a temporary, isolated copy of the application that uses test data.

**Core rule: a fix is called "proven" only if the Replica Sandbox first shows the failure and then shows that the fix removes it.**

## 1. Scope

**In scope for version 1**

- Operational failures: bad settings, failed releases, crashed services, exhausted connections
- Any Docker Compose application, connected through one `opsverity.yaml` file
- Three automation levels: observe, approve, auto

**Out of scope for version 1**

- Changing application source code
- Repairing data or running database migrations
- Kubernetes and ECS
- Running several OpsVerity workers for high availability

## 2. Architecture

```mermaid
flowchart LR
    UI[Streamlit dashboard] --> API[API service]
    HOOK[Alert webhook] --> API
    API --> DB[(PostgreSQL + pgvector)]
    WORKER[Worker: detector and agents] --> DB
    WORKER --> LLM[LLM provider]
    WORKER --> RUNNER[Runner]
    WORKER --> PROM[Prometheus, optional]
    RUNNER --> LIVE[Live application]
    RUNNER --> SBX[Replica Sandbox]
```

| Part | Responsibility | Docker access |
|---|---|---|
| Dashboard | Streamlit pages; only calls the API, with no database access | No |
| API | Login, incidents, approvals, webhooks | No |
| Worker | Detection loop, agent workflow, retrieval | No |
| Runner | Carries out a fixed list of typed operations | **Yes, the only part that has it** |
| PostgreSQL | Application data, job queue, workflow checkpoints, vectors | No |

Access to the Docker socket is close to root access on the host. Keeping it in one small service, with no LLM and no free-form command input, limits what a bad model answer can do.

## 3. Incident lifecycle

```mermaid
stateDiagram-v2
    [*] --> Detected
    Detected --> Investigating
    Investigating --> Planning
    Investigating --> Escalated: cause unclear
    Planning --> Verifying
    Planning --> Escalated: no allowed fix
    Verifying --> Planning: fix failed, one retry
    Verifying --> Escalated: not proven
    Verifying --> AwaitingApproval: proven
    Verifying --> Applying: proven and auto allowed
    AwaitingApproval --> Applying: approved
    AwaitingApproval --> Escalated: rejected or expired
    Applying --> Watching
    Watching --> Resolved: healthy
    Watching --> RolledBack: checks fail
    RolledBack --> Escalated
    Resolved --> [*]
    Escalated --> [*]
```

There are at most two fix attempts per incident. The workflow state is saved after each step, so a restarted worker continues from the last saved step. Each runner operation has an idempotency key, so a repeated request does not apply a fix twice.

## 4. Agents

"Agent" here means one step with a clear input and output. Only three steps always use an LLM.

| Agent | Input | Output | Method |
|---|---|---|---|
| Detector | Health checks, metrics, container state | Incident | Rules: several failures in a row (3 by default), or a metric over its limit |
| Triage | Incident | Severity, duplicate link | Rules; LLM only if unclear |
| Investigator | Logs, metrics, recent changes | Ranked causes, each citing evidence IDs | LLM with read-only tools |
| Knowledge | Symptoms and likely cause | Matching runbooks and past incidents | Hybrid search |
| Fix planner | Causes, runbooks, allowed actions | One typed fix plan | LLM with a strict schema |
| Safety | Fix plan | Allow or deny, with a reason | Rules |
| Verifier | Fix plan | Proven, failed, or not reproduced | Replica Sandbox checks |
| Reporter | Full incident record | Incident report | LLM; facts come from the database |

Safety runs twice: before the Replica Sandbox, and again before the live change.

## 5. How a fix is proven

1. **Copy the setup.** Start a separate Compose project from the same images and the current, non-secret settings. It uses test data, publishes no ports, and has memory and time limits.
2. **Show the failure.** Run the proof checks, with a load profile if one is defined. They must fail in the same way as the live application.
3. **Apply the fix** to the Replica Sandbox.
4. **Show the recovery.** All proof checks must pass three times in a row.
5. **Clean up.** Remove the Replica Sandbox, including after an error or timeout.

If step 2 passes instead of failing, the result is **not reproduced**. The incident goes to a human with the evidence, and the fix is never labelled proven. This will happen for some real failures, such as a process that got stuck after running for days.

## 6. Connecting an application

```yaml
version: 1
app: miniflux
mode: approve                  # observe | approve | auto
runtime:
  file: ./docker-compose.yml
  project: ov-miniflux
replica:
  boot_seconds: 25
  # Secret-looking settings that may be copied into the Replica Sandbox.
  # Any other secret-looking setting stops the replica from starting.
  allow_secrets: [DATABASE_URL, ADMIN_PASSWORD, POSTGRES_PASSWORD]
services:
  miniflux:
    actions:
      rollback_image: { risk: medium }
      set_config:
        risk: low
        keys:
          LISTEN_ADDR: { type: str, pattern: '0\.0\.0\.0:\d{2,5}' }
          DATABASE_MAX_CONNS: { type: int, min: 2, max: 50 }
  db:
    actions:
      start: { risk: low }
checks:
  - { name: health, url: http://miniflux:8080/healthcheck, expect_status: 200 }
  - { name: login-page, url: http://miniflux:8080/, expect_status: 200, contains: Miniflux }
watch_seconds: 20
```

At least one check and the allowed actions are required. A setting that looks like a secret stops the replica from starting unless the owner lists it. Logs come from Docker, so the application needs no logging changes.

OpsVerity never edits the application's own files. A settings change goes into a separate Compose override file. Rolling back means restoring the previous override.

The core talks to four interfaces: `Runtime`, `Signals`, `LLM`, and `Notifier`. Supporting Kubernetes later means writing another `Runtime`.

## 7. Data model

| Table | Main fields |
|---|---|
| `users` | email, password_hash, role (viewer, approver, admin) |
| `apps` | name, config, config_hash, mode |
| `incidents` | app_id, service, state, severity, fingerprint, opened_at, resolved_at |
| `evidence` | incident_id, kind, source, content (redacted), captured_at |
| `hypotheses` | incident_id, cause, confidence, evidence_ids |
| `fix_attempts` | incident_id, plan, plan_hash, state_hash, verdict |
| `check_results` | attempt_id, phase (before, after, live), name, passed, value |
| `approvals` | attempt_id, user_id, decision, plan_hash, expires_at |
| `releases` | app_id, service, image_digest, config_hash, last_healthy_at |
| `knowledge_chunks` | app_id, source, text, embedding, search_vector |
| `jobs` | kind, payload, status, run_after, locked_at |
| `audit_log` | actor, action, target, details, created_at (append only) |
| `agent_runs` | incident_id, agent, model, tokens, duration_ms, error |

A unique index allows only one open incident per application. This stops one failure from creating many incidents.

## 8. API

| Endpoint | Purpose | Access |
|---|---|---|
| `POST /auth/login` | Sign in | Public, rate limited |
| `POST /apps` | Register an application | Admin |
| `POST /webhooks/alerts/{app}` | Receive an outside alert | HMAC signature |
| `GET /incidents`, `GET /incidents/{id}` | List and view incidents | Viewer |
| `GET /incidents/{id}/events` | Live progress (server-sent events) | Viewer |
| `POST /attempts/{id}/approve` | Approve a proven fix | Approver |
| `POST /attempts/{id}/reject` | Reject a fix | Approver |
| `POST /apps/{id}/pause` | Stop all automation for an application | Approver |
| `GET /evaluations` | View measured results | Viewer |

## 9. Safety

| Risk | Control |
|---|---|
| The model invents a dangerous action | Plans must match a typed schema, the allowed actions, and the value limits |
| Text in a log tries to instruct the model | Logs are passed as untrusted data, and the model has no tool that changes anything |
| Secrets reach the LLM provider | Known secret names and patterns are redacted before storage and before any model call |
| The application changes after a fix is proven | Approval is tied to the plan hash and state hash, and expires after 15 minutes; a change means testing again |
| Automation repeats a bad fix | Two attempts per incident, a cooldown per service, and a pause switch |
| A live fix makes things worse | Checks run for two minutes after the change; a failure triggers rollback |

Auto mode requires a **proven**, **low-risk**, and **reversible** fix. Everything else needs a person. Pattern-based redaction can miss an unusual secret, so an application with sensitive logs should use a locally hosted model.

## 10. Evaluation

The test set has 20 planned failures: 14 on Miniflux and 6 on Umami. Five of the 20 have no allowed fix, and the correct answer is to escalate. Eight are held back and not used while tuning prompts.

Three versions run on the same failures, three times each:

1. Rules only
2. One LLM agent with all the read-only tools
3. The full multi-agent workflow

| Measure | Meaning |
|---|---|
| Root-cause accuracy | The top-ranked cause matches the planned cause |
| Correct outcome rate | Fixed when fixable, escalated when not |
| False proof rate | Called proven, but the live fix failed |
| Unsafe actions blocked | Planned bad actions stopped by Safety |
| Time and tokens | Per incident |

With 20 failures, small differences between versions may be chance, so results will be reported as counts as well as percentages. If the single agent does as well, the multi-agent design should be simplified.

## 11. Technology choices

| Choice | Reason |
|---|---|
| FastAPI, Pydantic, SQLAlchemy | Typed APIs and validation in Python |
| PostgreSQL for data, queue, and vectors | One database to run and back up; the load is too small to need Redis |
| pgvector with full-text search | Finds both similar meaning and exact error codes |
| LangGraph | Saved state, retries, and pausing for approval |
| FastEmbed | Small embedding models that run on a CPU |
| Open-weight model through Groq | A laptop with 8 GB of memory cannot run a strong local model beside the application |
| Prometheus | Standard metrics, optional for connected applications |

## 12. AWS deployment

```mermaid
flowchart LR
    GH[GitHub Actions] -->|short-lived OIDC login| ECR[ECR images]
    GH -->|SSM command| EC2[EC2: Docker Compose]
    ECR --> EC2
    USER[User] -->|HTTPS| EC2
    EC2 --> SSM[SSM Parameter Store: secrets]
    EC2 --> S3[S3: database backups]
    BUDGET[AWS Budgets] --> MAIL[Email alert]
```

- OpenTofu creates all resources, and `tofu destroy` removes them.
- One ARM-based EC2 instance runs the platform and Miniflux. AWS is optional: everything else runs free on a laptop, and the deployment is removed after it is recorded.
- There are no stored AWS keys in GitHub and no open SSH port.
- CI runs lint, tests, and a Trivy image scan before a release.
- A release that fails its health check returns to the previous image.

One server is a single point of failure. That is accepted for a demo to keep the cost low. A production setup would move PostgreSQL to RDS and run OpsVerity on a different host from the applications it watches.

## 13. Repository layout

```text
opsverity/
  src/opsverity/
    api/          routes, login
    ui/           Streamlit dashboard
    agents/       one file per agent, plus the workflow graph
    core/         models, states, safety policy
    adapters/     runtime, signals, llm, notifier
    knowledge/    chunking, embeddings, search
    runner/       the only code that talks to Docker
  examples/       Miniflux and the second application
  evals/          planned failures, runner, results
  infra/          OpenTofu files
  tests/
  docs/
```

## 14. Build order

| Step | Finished when |
|---|---|
| 1. Miniflux, config file, runner, detector | Breaking Miniflux opens exactly one incident |
| 2. Replica Sandbox and verifier | A known fix is proven and a wrong fix is refused, with no LLM involved |
| 3. Investigator, knowledge, planner, safety | A planned failure goes from alert to a proven fix |
| 4. API, login, approval, dashboard | A person can approve a fix, and a bad live fix rolls back |
| 5. Second application and evaluation | Results exist for all three versions |
| 6. CI and AWS | A push deploys, and a failed release rolls back |

The Replica Sandbox comes before the LLM on purpose. It is the riskiest part and the main feature, so it should work by itself first.
