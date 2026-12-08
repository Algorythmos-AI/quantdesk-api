# Security

This repository is proprietary (see LICENSE). Its visibility is the owner's decision: it is temporarily public while the desk is
built, so nothing PRIVATE or RESTRICTED (host details, account facts, balances, key ids, course-derived text) may be committed. It
holds no credentials and must never hold one.

## Reporting

Report a suspected vulnerability or leak privately to the maintainers (`@Algorythmos-AI/maintainers`). Do not open a public
issue and do not put details in a commit message.

## Rules this code enforces

- Secrets are read only from files under `/run/secrets/`. No environment variable or dotenv file is read for one, and no secret,
  signature, token, TOTP code or request body is logged or returned.
- Machine calls are HMAC-signed with a ±300 s window, accepted once, scoped per key, size-capped while streaming; every
  authentication failure is the same 401.
- Owner routes need a Cloudflare Access JWT of the owner and refuse any machine key; arming and clearing a kill also need a single-use TOTP code.
- Every arm, disarm, kill, kill clear and refusal is a row in a hash chain; the daily anchor checks it and a break pages.
- The api cannot place an order or reach a broker; it has no broker key and its image holds no tests or test doubles.
- gitleaks runs in pre-commit; CI scans the image with Trivy and writes an SBOM.

## If a key is exposed

Only the owner holds and rotates keys. Tell the owner at once. A leaked ingest key: remove its entry from `scopes.json` (every
call it makes is then refused) and replace the secret. A leaked TOTP secret or Access misconfiguration: kill state 1 first
(`POST /control/kill`, or the file on the host), then rotate.
