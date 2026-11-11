# jo-data review checklist

jo-data holds two systems. **DIS** (Document Intelligence Service) is the Temporal ingestion pipeline: `apps/dis-api`, `apps/dis-temporal-worker`, `apps/dis-gpu-worker`, plus the packages `jo-types`, `jo-postgres`, `jo-aws` and `jo-temporal`. The **legacy** pipeline is Dagster (`apps/api`, `apps/dagster`, `core/`) and is being replaced by DIS.

Read the merge-base copies of `CLAUDE.md` and `AGENT.md` among your guidance files. Their conventions are this repo's law:
- pyright strict mode.
- No `Any` and no `# type: ignore`.
- Pydantic v2 at boundaries.
- `from __future__ import annotations`.
- Versioned routes and methods under `routes/v1` and `methods/v1`.

## Pass: migrations (`alembic/`, `packages/jo-postgres/alembic/`)
- There are two migration trees: legacy `alembic/` and DIS `packages/jo-postgres/alembic/`. A model change must have its migration in the tree that owns that model.
- Each new revision's `down_revision` is the current head of its tree, so a merge never leaves two heads.
- The migration matches the SQLAlchemy model exactly: types, nullability, defaults, indexes, enum values.
- A new non-null column on a populated table (`dis_documents`, `dis_document_results`, `files`, …) needs a server default or a backfill.
- Main deploys run DB migrations. A migration that is slow or locks a large table blocks the deploy.

## Pass: temporal (DIS workflows and activities)
- Workflow code is deterministic: no wall clock, randomness, network, file or DB I/O, or environment reads inside a workflow. That work belongs in activities.
- Changing the step order or the activities of a running workflow type needs workflow versioning (patching), or in-flight workflows break on replay.
- Every activity has explicit timeouts and a retry policy. Activities that write (S3, DB, webhooks, callbacks) are idempotent under retry.
- Payloads stay under Temporal's limits, as described in `docs/temporal-payload-limits.md`. OCR text, page images and extraction results go through S3 or the DB as references, never as inline payloads.
- Work goes to the right task queue: GPU OCR on `dis-gpu`, everything else on `dis-ingest`.

## Pass: extraction (OCR and LLM)
- LLM output is validated against the Pydantic schema before anything is stored or sent. A schema change updates the prompt, the model and the stored-result reader together.
- Empty or failed OCR must surface as an honest failure, never a silent "completed" with no content. This has happened before: see #124 and #131.
- Large documents are chunked or bounded, and a partial extraction is marked partial.
- Model and prompt choices per stage, such as `extract_fields`, are config, and a change to them states its cost and latency impact.
- Prompt and guidance text is model input: a concrete example figure in it can leak into extracted values.

## Pass: deploy-surface
- Every new `DIS_`-prefixed setting read at boot or on a request path exists in the deploy config: `infra/` (Pulumi `envVars`), `fly*.toml` and docker-compose. Every new secret is injected for every app that reads it.
- A new dependency, system package or model weight reaches the right `Dockerfile.dis-*` image. The GPU worker base image and its CUDA driver compatibility (`docs/dis-cuda-driver-compat.md`) are easy to miss.
- A resource change (CPU, memory, GPU, concurrency) matches the queue's real load and states why.

## Pass: contracts
- The platform webhook and callback payloads (DIS → jo-loans or the platform) are a contract. A field removed, renamed or retyped breaks the consumer, so it needs a versioned change or a consumer PR.
- Webhooks are signed (`DIS_PLATFORM_WEBHOOK_SECRET`) and verified. Retries do not duplicate side effects.
- An API change keeps the existing `v1` routes working; a breaking change gets a new version.

## Pass: data and tenancy
- S3 keys and DB reads by id stay scoped to the owning document or application. A key built from user input is validated.
- Borrower documents and extracted PII never reach logs, error messages or model traces beyond what is needed.

## Always
- **New work goes to DIS.** A new feature added only to the legacy Dagster pipeline is a finding, unless the PR says why.
- **Review by real content.** A PR titled "docs" or "chore" that carries code is reviewed as code.
- **Fixes are code.** A commit that answers an earlier finding is reviewed for its own failure modes. Require a behaviour test (`make test-dis` covers packages and apps), not an attribute test.
- **Duplicates.** A second implementation of something that already exists in `packages/` is a finding.
