# AGENTS.md: rules for automated contributors in quantdesk-api

This is the control plane of a live-money trading platform. It holds the owner's arm, disarm and kill, and the audit of them.

## Owner-only (D-030)

The owner alone:

- opens and funds the brokerage account;
- holds and enters keys (including the ingest keys, the TOTP secret and the Access configuration);
- sets every dollar limit (the ceilings in `api.json`);
- arms trading sessions, and gives or withdraws the standing yes for the paper account. Under that yes, and only for the paper
  account, the system may also arm by itself, once a night (README, "Automatic paper arming"). No other account is ever armed
  by anyone but the owner.

Agents never see a key, reach the host or the cloud project, arm trading, or place an order. No agent calls `/control/*`
on a deployed api, creates a TOTP secret for a real deployment, or edits the owner's policy files there.

## Rules

1. **Real money, no dummies.** Nothing that ships may contain a shadow mode, simulator, fixture switch or dry-run flag.
   No setting, flag or default selects an environment. The owner's account policy may name `env: paper` for the one
   paper account he opened for QuantDesk (D-032); core derives from it only the trading hosts, the key-pair file names
   and the account-prefix direction, and no code in the order path branches on it (the page prefix, the api's
   `ENV_MISMATCH` check and the console's label may). Test doubles live only under `tests/` (the SQLite engine of the unit layer is one); the `doubles` check
   fails the build on any shipped file or folder named `*fake*`, `*stub*`, `*shadow*`, `*sim*` or `tests`. The runtime
   builds a Postgres URL and nothing else.
2. **Keys and arming are the owner's.** The one arming that is not the owner's own act is the nightly one under the owner's
   standing yes, paper only. No code, script or test reads, writes, prints or hard-codes a credential. Secrets
   come only from `/run/secrets/qd_*` files. No dotenv. Test keys, TOTP secrets and JWT keys are generated per run.
3. **Copy, never import, from `trading-lab-research`**, and only at `96b66c09` via `git show`. Every ported file starts with
   `# Ported from trading-lab-research@96b66c09 <path>; changes: <one line>`. Nothing RESTRICTED is copied: no
   `research/specs/**`, `knowledge/**`, hypothesis or decision prose, setup names or headlines.
4. **D-016.** No `Co-Authored-By` trailer and no AI-tool mention anywhere: commits, PR text, code, docs.
   Author and committer: `skalaliya <skalaliya@gmail.com>`.
5. **Python 3.12, `mypy --strict`, ruff, pytest, hypothesis.** Hash-locked requirements (`make lock`); quantdesk-core is pinned by
   commit in `CORE_SHA`. Tests run with the network blocked (`tests/conftest.py`).
6. **Branches and releases.** Branch from `origin/integration`, open the PR into `integration` only when your own review found
   nothing. The gate is the `ci` workflow's required checks `test`, `test-postgres` and `image` (run `make ci` locally first).
   The owner merges (squash). `main` is the release branch: it takes only a release PR from `integration`, merged by the owner
   with a merge commit, never squashed. The first release (#7, 2026-12-06) is on `main`. The host deploys by image digest, so a merge to
   `main` changes nothing that runs until the owner's `qd-deploy`; `qd-deploy-notify` in quantdesk-infra pages when `main`'s
   image is newer than the host's.
7. **Contracts** are core's. `contracts/` is a verbatim vendored copy with its lock; a core bump re-vendors it in the same commit.
   Anything the api needs that core lacks stays api-local under `src/quantdesk_api/schemas/` until core adopts it.
8. **Fail closed.** No scope, no JWKS, no policy file, a stale source, an unwritable audit row for an arming: refuse. Never add a
   fallback, a default ceiling or an "allow if unreadable".
9. **Every known failure and rule gets a named test.** Authentication refusals are one answer; owner routes refuse machine keys
   first; the audit chain verifies.
10. **Pages and logs carry no symbol, price, account number or secret.** Logs are JSON lines, one event per line.
11. **Time.** Storage and the audit in UTC with an offset (`UTCDateTime`, `iso_utc`); market logic in America/New_York; never a naive time.
