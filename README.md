# Archive-Yemany

Multilingual enterprise archive workspace (Arabic RTL and English, French, Spanish, Turkish, German, Russian, Chinese, Japanese, Hindi, and Urdu): FastAPI + PostgreSQL + async SQLAlchemy, Next.js, OCR/full-text search, encrypted object/file storage, hierarchical roles, and auditable document lifecycle.

## Run locally

1. Copy `.env.example` to `.env` and replace all placeholder/default credentials. Keep `.env` private; never commit it.
2. Run `docker compose up --build` from the repository root. The API is at `http://localhost:8000`, the web app at `http://localhost:3000`.
3. The first startup can create an administrator when `BOOTSTRAP_ADMIN_USERNAME` and `BOOTSTRAP_ADMIN_PASSWORD` are supplied. Production bootstrap passwords must meet the 12-character policy.

The frontend keeps access tokens in tab-scoped `sessionStorage` so language-route changes do not log the user out; it clears them on logout or when the tab's session ends. API requests go through Next.js, avoiding browser-side calls to a device's `localhost`. The Arena development preview uses the requested demo login `admin` / `admin`; this is development-only and must never be used in a deployed environment.

### Run without Docker

Install PostgreSQL and create the database/role specified in `.env`, then run these in separate terminals from the repository root:

```sh
python -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
cd backend && set -a && . ../.env && set +a
../.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log
```

```sh
cd frontend
npm ci
BACKEND_INTERNAL_URL=http://127.0.0.1:8000 npm run dev
```

Node.js 22+ is used by the frontend container; Next.js 16 and React 19 are pinned by the lockfile. The current dependency audit reports no known npm vulnerabilities.

## Database migrations

Fresh databases are created from the SQLAlchemy model metadata at startup. For existing databases, apply reviewed SQL migrations in order:

```sh
set -a && . ./.env && set +a
export PGPASSWORD="$POSTGRES_PASSWORD"
for migration in backend/migrations/001_archive_features.sql backend/migrations/002_fts_metadata.sql backend/migrations/003_share_links.sql; do
  psql -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -f "$migration"
done
unset PGPASSWORD
```

Back up the database before running migrations. `create_all` does not alter existing tables.

## Implemented capabilities

- Roles: `admin`, `archiver`, `viewer` (legacy `employee` remains accepted for existing rows).
- Encrypted uploads with local Arabic/English OCR for supported raster images and scanned PDFs; native PDF text is read directly, with OCR for sparse/raster-bearing pages. TXT/DOCX/XLSX/PPTX text is extracted locally.
- Gemini is optional: explicit preview analysis produces summary/classification/keywords, and document chat answers from extracted text. Per-user/system key failover and budgets apply only to those provider operations; a missing key or exhausted Google quota does not queue local indexing.
- Full-text search over extracted text, summary and keyword metadata, plus conservative Arabic normalization (diacritics/tatweel, Alef variants, Arabic/Persian digits) with original-text snippets and a GIN expression index; department/type/classification/folder/keyword/date filters. This is text search, not semantic/vector retrieval.
- Folder ownership and admin-managed read/write grants; viewer accounts cannot upload, edit or delete.
- Admin user lifecycle (create, edit username/department/role, deactivate/reactivate), document lifecycle audit records, and step-up protected storage metrics.
- PDF and image in-browser previews with selectable/copyable OCR text; Gemini Q&A is grounded in the selected document's extracted text.
- Selectable search-result exports to XLSX/PDF; password-protected share links with expiry and failed-attempt lockout. New share tokens are delivered in the URL fragment, removed from browser history on load, and excluded from Uvicorn access logs.
- Step-up authenticated ZIP backup of the PostgreSQL dump plus **all** storage objects (including unreferenced objects). ZIP members are Fernet-encrypted with `MASTER_ENCRYPTION_KEY`; keep that key separately and securely for recovery. Interactive backups are capped at 2 GiB, and the container includes `pg_dump`.
- No-store response headers; access tokens stay in memory, and document previews use temporary in-memory object URLs that are revoked when closed.

## Operational notes

- No Google key is required for local OCR/search. Gemini analysis is explicit and sends up to 60,000 text characters to Google; review confidentiality, free-tier eligibility and possible costs before using it. A key is needed for analysis/chat, not indexing.
- Uploads schedule background extraction; the periodic database-backed pending sweep recovers queued and abandoned jobs. Local OCR runs in a bounded child process, with per-document PostgreSQL locks and per-process concurrency limits. Failed/empty/over-budget files need review or manual reindex, not infinite retries. See [local indexing deployment notes](docs/UI-DEPLOYMENT.md#الفهرسة-المحلية-المستقلة-عن-gemini).
- Storage provider selection is process-local; migrating providers requires copying encrypted objects while preserving IDs and key configuration. Backups are on-demand (not scheduled); cloud replication is not enabled.
- Use TLS, a secret manager, strong non-default credentials, reviewed database migrations, backups, rate limiting and an external audit-log retention policy before production.

## Verified production Python dependencies

The backend image installs from `backend/requirements.lock` (Python 3.12/Linux),
not the floating development ranges in `backend/requirements.txt`. The build
fetches wheels from PyPI with mandatory SHA-256 checks, retries failed downloads
in fresh temporary directories, and installs offline only after verification.
Persistent integrity failures stop the build; never disable verification or
replace an expected hash with an untrusted download's hash. See
[deployment diagnostics](docs/UI-DEPLOYMENT.md) for lock regeneration and validation limits.


## Native local OCR requirements

The backend Docker image installs `tesseract-ocr`, Arabic and English language
packs, `poppler-utils`, and DejaVu fonts. It checks the binaries/languages and
runs `backend/verify_local_ocr.py` during the build using a synthetic bilingual
image and a mixed native/scanned PDF. No API keys or database are needed for
that smoke test. For non-Docker development install the same native tools on the
host and make them available on `PATH`.

Defaults limit extraction, **not upload/storage**: 20 MiB input, 50 PDF/image
frames, 12 million decoded image pixels, 250,000 output characters, 180 seconds
per job / 30 seconds per native command, 768 MiB per isolated worker, and one
job per API process. Jobs outside these bounds are not silently reported as
fully indexed. Scans/handwriting and complex layouts can still need review;
legacy DOC/XLS/PPT require conversion. Existing completed indexes remain; old
queued Gemini-dependent jobs use the new local path on the next retry sweep.

## Gemini allowances and lower-usage chat

Gemini chat/analysis now have atomic, key-independent per-user and installation
UTC attempt limits (defaults **20/user/day**, **200/installation/day**), configured
in the admin Gemini panel. Non-admin accounts need explicit permission to use
system keys; personal keys remain subject to the same user/installation limits.
Failures and fallback generation attempts count; cached analysis does not. Zero
blocks new requests. Provider 429/quota errors stop key rotation rather than
attempting to bypass shared Google project quotas. Administrative connectivity
probes retain their separate per-key budgets.

Long-document chat normally retrieves local keyword-matched excerpts up to 8,000
characters; explicit full-text/general-summary requests use up to 60,000. This
is not semantic retrieval and may need a rephrased question or full-text mode.
Analysis is reused using a source-text hash unless text changes or an authorized
user explicitly reanalyzes. These limits are not token balances or cost quotes;
see [operational details](docs/UI-DEPLOYMENT.md#حصص-gemini-وتقليل-الاستهلاك).
