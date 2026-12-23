# Security Policy

## Scope

SentinelOps is a **synthetic-data reference implementation / demo**. Demo accounts (`demo_*`, password `demo-only`),
default Compose credentials and the `lite` no-auth mode are for local use only. They are not production credentials
or a production security baseline.

## Reporting a vulnerability

Please do **not** open a public issue containing exploit details, credentials, prompts that leak secrets, or personal
data. Use GitHub's private vulnerability reporting for this repository (Security → Report a vulnerability), or
contact the maintainer privately with:

- affected commit and component,
- reproduction steps or minimal proof of concept,
- impact and any suggested fix.

If a credential was committed or leaked, rotate it first; deleting a commit is not sufficient.

## Deployment checklist

- Configure `SENTINEL_MODE=full` / `SENTINEL_AUTH_REQUIRED=true`, replace demo accounts, and put the app behind HTTPS.
- Set a strong `SENTINEL_LLM_API_KEY` via environment/secret manager; never commit `.env` or model keys.
- Keep `query_database` / `sql-query` scoped to `OPS_ADMIN` with a project-one token; do not widen roles casually.
- Keep `data/`, SQLite files, backups and release data assets free of real customer data.
- Review report/contract upload limits and OCR settings for your deployment; disable uploads if not needed.
- Rate limits, SSE concurrency, session/CSRF settings and backup/retention scripts are demo defaults, not audited
  production values; tune and review them before exposure.
