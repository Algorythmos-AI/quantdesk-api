# quantdesk-api

The control plane of QuantDesk, the owner's live-money trading platform on Alpaca. A FastAPI service on Postgres 16
(SQLAlchemy 2, Alembic) that takes what the other services and the owner's cloud routines send, keeps it as read models,
serves the console and the options clone, and holds the owner's controls (arm, disarm, kill) behind a hash-chained audit.
It never trades and never talks to a broker: orders belong to quantdesk-execution.

Pinned to quantdesk-core at the commit in `CORE_SHA`; `contracts/` is core's bundle, vendored unchanged with its lock.

**Status:** deployed on the host since 2026-12-05. `GET /readiness` answers 404 `NO_READINESS` until the owner's
`/data/config/readiness.json` exists on the host.

## Routes and who may call them

| Route | Caller | Notes |
|---|---|---|
| `POST /ingest/{doc}` | machine key | `doc`: `radar`, `options`, `journal` (cloud routines), `snapshot`, `order_events`, `health`, `disarm` (execution and services), `arm_taken`, `auto_suspended` (execution, see "Automatic paper arming"), `research` (quantdesk-research). Size cap 3.5 MB, ±300 s HMAC window, replay guard, per-key scope, contract + denylist, future-dated refusal (#723), run_id/as_of ordering. |
| `GET /api/focus`, `GET /api/edition/{date}` | machine key (`focus`, `edition`) or owner | The clone's reads. `/api/focus` returns `{session, items:[{symbol, rank, bias}], as_of}`, the shape production's `/api/focus` had. |
| `POST /control/arm` | owner: Access JWT **and** `x-qd-step-up` (TOTP) | Records the full control `arm` record; refuses anything above the ceilings in `api.json`. |
| `POST /control/standing_grant` | owner: Access JWT **and** `x-qd-step-up` (TOTP) | The owner's standing yes for the paper account: see "Automatic paper arming". No machine key reaches it. |
| `POST /control/standing_revoke` | owner: Access JWT (no code, like `disarm`) | The revoke of the standing yes: accepted and audited whether or not one stands. No machine key reaches it. |
| `POST /control/auto_arm` | machine key whose `control` scope lists `auto_arm`; the owner's token is not accepted | The one request a night for the automatic paper arming, when the owner has switched it on. The body carries no limit. |
| `POST /control/disarm`, `/control/kill` | owner: Access JWT | Kill writes core's kill file (`<control dir>/ROOT` or `<engine>`) then the audit row. Neither needs a step-up code. A kill whose file cannot be written is `500 KILL_WRITE_FAILED`; whatever is armed is then disarmed in the same request (see "Automatic paper arming"). |
| `POST /control/kill_clear` | owner: Access JWT **and** `x-qd-step-up` (TOTP) | Removes a kill file (or lowers it with `lower_to`), then the audit row. Needs a reason code and `seen`, the kill he saw: `{state, id}` of that one file, as `kill_files` in `GET /control/state` gave them. |
| `POST /control/close_delivery` | owner: Access JWT | Body `{engine, symbol_ref, qty}`: `engine` is `execution` or a configured engine, `symbol_ref` the gateway's delivery id (`[A-Za-z0-9._:-]{1,64}`, never a raw symbol; it is not logged), `qty` > 0. The audit row is the whole effect (refused with 503 when it cannot be written). |
| `GET /control/state` | machine key (`control`) or owner | The current arming record per account, the kill states, each kill file by itself with the `id` a clear must name (`kill_files`), the audit head: how execution learns of an arming. Also `auto` (see "Automatic paper arming"). A read records a withdrawal that is due as one audit row, and never waits for the audit lock to do so. |
| `GET /sse` | machine key (`sse`) or owner | Snapshots and order events; cursor in `id`, resume with `Last-Event-ID`. One database poll a second serves every connected client (none while nobody is connected); a `: keep-alive` comment after 15 s without an event. The caller's authorization is asked again every 30 s while the stream is open: the stream ends when a machine key is removed, its secret replaced or its scope no longer lists `sse`, or when the owner's token has expired; the client reconnects and is answered like any new request. A keep-alive is sent only while the poll is completing: the stream ends when a poll fails or none has completed for 10 s (each read has a 5 s statement timeout on Postgres), and at shutdown. A client resuming from far back is sent at most 100 rows of each kind per second. |
| `GET /health` | machine key (`health`) or owner | Every expected service's heartbeat with staleness; a silent service is `down`, never `ok`. `now` is the api's own clock when it answered (microseconds); each reporting service has `clock_skew_s`, receipt time minus the time the service stamped on its heartbeat (transit plus clock difference; negative when the sender's clock is ahead), and `clock_skew_warn`, true when the sender is ahead by over `clock_skew_warn_s` (0.5) or behind by over `clock_skew_warn_behind_s` (10), never on a `down` service; both keys are absent for a service that never reported; see "Clock skew". |
| `GET /metrics` | machine key (`metrics`) only | In-process counters as JSON, see "Request ids and metrics". The owner's token is not accepted here. |
| `GET /snapshot/{engine}` (each engine row also carries `account: {gross_usd, broker_position_count}` from its snapshot, null when not sent), `/orders`, `/positions`, `/audit`, `/audit/verify`, `/tca`, `/drift`, `/attribution`, `/replay`, `/gates`, `/trades?since&engine` | machine key (the same-named read) or owner | `/tca`, `/drift`, `/attribution`, `/replay` (replay_parity) and `/gates` serve stored research reports (quantdesk-research's `report.schema.json`, vendored in `src/quantdesk_api/schemas/`; gates use an api-local schema). `/trades` is derived from order events: an intent's `-e` fills against its `-p/-x/-f` fills, realised dollars and R from the intent's `risk.max_loss_usd`, which the gateway must send as the intent JSON in the `intent_received` event's `raw`; trades without it are counted in `unpriced`, open ones in `open`. Each trade also has `opened_at`; `ended_by` (`stop`, `bot`, `order_service`, `mixed`, null when the records do not say) with the bot's own `exit_reason`, linked by the `requested_by` of the sell's `sent` event (`order_service` also covers a flatten whose asker was not recorded: an order the service found again after a lost write); `entry_seen`, the price the bot wrote down when it decided (`risk.decision_price`): the asking price or its own limit for one trader, the middle price or its trigger for the other, and the record does not say which, so a fill under it is not a saving; and `entry_reason`, the bot's own code for the entry, which names its setup (owner decision, 27 December 2026; the denylist still refuses a `setup` key in any document). `unfilled` counts entries withdrawn with nothing bought. Leases are not here: execution's own Postgres table is authoritative. |
| `GET /readiness` | machine key (`readiness`) or owner | The owner-maintained `/data/config/readiness.json` (`QD_API_READINESS`), checked against core's `readiness@1` and the denylist on every read. Absent: 404 `NO_READINESS`. Unreadable, too big or not fitting the contract: 503 `READINESS_INVALID` (never served in part). The owner edits the file on the host; nothing in the api writes it. |
| `GET /calendar?from=YYYY-MM-DD&to=YYYY-MM-DD` | machine key (`calendar`) or owner | market-data's `GET /calendar?start&end` relayed over `qd-internal` (`QD_API_CALENDAR_URL`, default `http://market-data:8081/calendar`; plain http, no credential, no proxy), as core's `calendar@1`: every date in the range, a closed day with `open`/`close` null. Defaults: today in New York, 14 days on; at most 400 days. market-data's 503 is passed through with its codes (`CALENDAR_UNAVAILABLE` with `CALENDAR_NO_SOURCE`, `CALENDAR_NOT_COVERED`, ...); no answer or an answer that does not fit is 503 `CALENDAR_UNAVAILABLE`. Nothing is guessed. |
| `GET /deliveries` | machine key (`deliveries`) or owner | The latest snapshot's `deliveries[]` per account (`{id, symbol_ref_only, qty, kind, date, closed, account_ref}`; ids only, a symbol is refused at ingest), and per account `{as_of, age_s, stale, reported}`: `reported: false` means the snapshot did not carry the field (an execution older than core 0.2.0), not "no deliveries". 404 `NO_SNAPSHOT` before any snapshot. The id is what `POST /control/close_delivery` takes as `symbol_ref`. |
| `GET /decisions?engine=&day=YYYY-MM-DD` | machine key (`decisions`) or owner | Counts for one engine and New York session day (default today) from the stored order events, by the session date in the intent id: `intents` (received), `entries`, `accepted` (an order was sent), `filled`, `refused` and `refused_by_code` (the gateway's refusals: `rejected` with no client order id, first code per intent). `candidates` and `signals` are `"not in snapshot"`: the engines do not send them to the api yet. |
| `POST /internal/alerts` | machine key with the `alerts` ingest scope (the engines, on `qd-engines`) | Body `{key, priority, title, message, at}` (core's relay client). Title, message and key are sanitised again with core's scrubber and forwarded to the channels core routes the priority to (core 0.3.1: Pushover and Telegram for 4 and 5, Telegram alone for 1-3). Dedupe is per channel and per engine (the signing key id), priority and raw key (a short digest kept in core's latch on this host only, never in a page, a log line or an answer): priorities 4 and 5 page again every 30 minutes (core's re-page rule), 1-3 once per New York day. A channel that is down spools the page in its own folder (`/data/alerts/spool/<channel>/`). The answer is `{status, channels}`: `status` is `sent` (some channel delivered it), `spooled` (none did, it waits in a spool) or `suppressed` (already paged in its window), and `channels` gives each channel `sent`, `spooled`, `suppressed`, `failed` or `not_configured`. Core's relay client counts any 2xx as sent, so a priority-5 page is 2xx only when a channel delivered it (or the same key and engine at priority 5 in the same 30 minutes); otherwise it is 503 `PAGE_LOST` with `PAGE_NOT_SENT` (the api keeps its spooled copy and retries it) or `PAGE_NOT_SPOOLED`. A call that finds an earlier priority-5 page unsent past its deadline (60 s after a relayed page, see [Paging](#paging-roles-and-exit-checks)) is 503 `PAGE_LOST` with `EARLIER_PAGE_LOST`; core raises each such page once, and in `serve` the flush thread normally finds it first and logs it. Priorities 1-4 keep `200 spooled`. `serve` runs a thread (`qd-alerts-flush`) that calls core's `flush_and_check()` every 30 s, so spooled pages are retried without waiting for the next page; a loss it finds is logged `page_lost` at ERROR. One flusher per data folder (`alerts-flush.lock`); the relay, the flush and the two jobs send under one pager lock (`alerts-pager.lock`, waited for at most 3 s, then the caller goes on and a duplicate is possible). Refused without the scope. Give an engine's key `"ingest": [..., "alerts"]` in `scopes.json` (see `config/scopes.example.json`). Core's relay client (`quantdesk_core.alerts`, at `CORE_SHA`) signs every POST with the engine's publish key, so that key needs `"alerts"` in its `ingest` scope. |
| `GET /livez` | anyone | The container health check (the process is up); nothing else. |
| `GET /readyz` | anyone | Ready to serve: database reachable, migrations at head, both journals present; 503 with the three booleans otherwise. A deploy (`qd-deploy`, compose `up --wait`, CI smoke) waits for this; the container HEALTHCHECK stays on `/livez` so a new host does not roll back before `serve --init`. |

**Machine keys** send `x-qd-key-id`, `x-qd-timestamp`, `x-qd-signature` (core's `quantdesk_core.publish`): HMAC-SHA256 over
`<ts>.<body>`. A GET has no body and signs its request line instead, `GET /path?query`, so a signature is good for that one
request. A POST signature is accepted once: a second identical request within the window is refused as a replay (a client
that re-signs a retry at a later second is not affected). Every authentication failure is the same `401`. A key's scope comes
from `scopes.json`; a key with no entry is refused, and an unreadable file refuses every machine call (`503`) while the owner
routes keep working.

**The owner** is a Cloudflare Access JWT (`Cf-Access-Jwt-Assertion`, RS256, audience, issuer and expiry checked, `email` equal to
the owner's address in `api.json`; a service token has no email and never passes) against a JWKS file the host keeps fresh. An
owner-write route refuses any request that carries a machine-key header, before anything else. The audit records the label
`owner_actor` from the policy file, never the address; a label that starts with `auto.` is refused at the start.

**Arming** also needs `x-qd-step-up`: a 6-digit TOTP code from the secret `qd_totp_secret`, good once (and never an older
step after a newer one), five failures in ten minutes lock it. The code and the arm record are written in one transaction, and
arming is refused when the audit row cannot be written. `issued_at` and `actor` are set by the server. An arm
that a stop overtook is refused with `STOP_SINCE_REQUEST` (see "Automatic paper arming"). Kill and disarm are the
emergency exits and need the Access identity only; a kill takes effect even if the audit chain is down (it is then spooled to
`/data/control-fallback.jsonl` and logged).

**Which owner actions need the step-up code:**

| Action | `x-qd-step-up` |
|---|---|
| `arm` | required |
| `kill_clear` (with or without `lower_to`) | required |
| `kill`, `disarm`, `close_delivery` | not needed |

**Clearing a kill** uses the same code, counter and lockout as arming: one code does one thing, so after a clear the next arm (or
clear) needs the next 30-second code. The step-up answers are the same as for arming: 403 `STEP_UP_REFUSED` (`STEP_UP_MISSING`,
`STEP_UP_INVALID`, `STEP_UP_REUSED`), 429 `STEP_UP_LOCKED`, 503 `STEP_UP_UNAVAILABLE`. The code is spent, with a `step_up_used`
row in the audit chain, before the kill file is touched; if that row (or a refusal's row) cannot be written the answer is 503
`AUDIT_UNAVAILABLE` and nothing is cleared. A request refused for its content before that point (unknown engine; a `lower_to`
that is not lower, or on a kill file that cannot be read or is not a valid record for its place) does not spend the code; a failure while changing the file afterwards
(409 or 500 from the kill folder; `KILL_CLEAR_FAILED` when its lock cannot be had, and the kill stays) does. The step-up state and the chain live in the database, so a kill cannot be cleared while
the database is down; setting one always can.

**A stop overtakes a clear too.** `kill_clear`, with or without `lower_to`, looks at the audit chain and the kill folder first of
all, and again once it holds the audit chain's lock. When a `kill`, a `kill_clear` or a `disarm` came in between, of whatever engine or
account, or when the kill folder has changed or cannot be read, the answer is 422 `KILL_CLEAR_REFUSED` with `STOP_SINCE_REQUEST`, the
kill stays, the refusal is an audit row (`kill_clear_refused`) and the code is not spent. A `kill` that is refused with
`KILL_WOULD_LOWER`, because more is in force already, is a stop as well: it leaves its mark on the kill folder's time. After the mark it
looks at the kill file once more, and is set after all when nothing higher is there by then. The mark ends no standing yes and no
automatic arming that the higher kill had not ended already, whichever engine it is for.

The clear looks at both once more right before the kill file is touched, for a stop that landed after the code was spent. The answer is the
same, also when the database does not say or takes no row, and the kill stays, but **the code is spent**: `codes` then holds
`STEP_UP_SPENT` too, as it does when the kill file could not be changed afterwards, and the next clear needs the next code. That last
answer also names what is in force for what he tried to clear, the engine he named or the whole desk (`NO_KILL_IN_FORCE`, `KILL_1_IN_FORCE` to `KILL_3_IN_FORCE`, `KILL_UNREADABLE`): the file may have
been changed before the failure. Look at what is in force now, and clear again only if that is still wanted. While the kill folder is gone or cannot be read nothing can be
cleared; a new kill makes a folder that is gone.

**A clear names the kill he saw.** `seen` holds the state and the `id` of the one file he clears, root's or an engine's own, never
the merge of both. The `id` stands for that very file (inode, time of last write and content), so the same level set again, even in the
same second, is another kill. Anything else there is `422 KILL_CLEAR_REFUSED` with `KILL_CHANGED` and what is in force
(`KILL_3_IN_FORCE`, say), and the kill stays. It is asked twice: before the code is used, so a stale page costs no code; and by core
once it holds the folder's lock, so no kill that lands in the last moment is lost. Only then `codes` holds `STEP_UP_SPENT` too, and
the next clear needs the next code. Look again, and clear what is there now if that is still wanted.
A request with no `seen` (a console from before this rule) is `422 KILL_NOT_NAMED`: nothing is cleared, no code is looked at or used.
An `id` of null means the file cannot be told apart (the folder is gone or cannot be read): only the host can help then.

**Limit: a stop that sets nothing, in the last moment.** A `kill` that fails, or is refused because more is in force
(`KILL_WOULD_LOWER`), between that last look and core taking the folder's lock is not seen: the older kill he named is then cleared.
Nor is, at any moment, a lower kill that core refuses on the host itself: only the api leaves
the mark. When a stop and a clear were on their way at the same time, look at the state afterwards.

## Reading `close_delivery` requests (for execution)

`GET /control/state` carries `close_deliveries`: the owner's requests of the last 24 hours (newest 50), oldest first:

```
"close_deliveries": [{"seq": 41, "hash": "<audit row hash>", "engine": "execution", "symbol_ref": "dlv-20261201-0001", "qty": 2.0, "ts": "2026-12-01T15:00:00+00:00"}]
```

`seq` is the audit chain's row number and only grows: remember the highest one acted on and act on each request once. The same record
is in `/audit` as `payload.record` (`schema: quantdesk-api/close_delivery@1`). This record type is api-local (core's control contract
has no such variant).

## Request ids and metrics

Every response carries `x-qd-request-id`. A caller may send its own (8 to 64 characters of `A-Z a-z 0-9 . _ -`) and gets it
back; anything else is replaced by a new 32-hex id. Every log line written while a request is served has the same value in
`request_id`, so one id follows a call from its sender through this api's logs.

`GET /metrics` (a machine key whose scope lists the read `metrics`) answers `quantdesk-api/metrics@1`:

```json
{"schema": "quantdesk-api/metrics@1", "now": "...", "started_at": "...", "uptime_s": 0.0,
 "requests": [{"method": "GET", "route": "/snapshot/{engine}", "status": 200, "count": 3}],
 "latency_ms": {"buckets": [5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000],
                "routes": [{"method": "GET", "route": "/orders", "count": 3, "sum_ms": 12.4, "counts": [2, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0]}]},
 "sse": {"subscribers": 0, "polling": false, "polls": 0},
 "db_pool": {"size": 5, "checked_out": 1, "checked_in": 0, "overflow": -4},
 "heartbeats": [{"service": "execution", "age_s": 12.5, "received_at": "...", "clock_skew_s": 0.2}],
 "snapshots": [{"engine": "gap_hunter", "account_ref": "live-main", "age_s": 12.5, "received_at": "..."}]}
```

- Counters live in memory and start at zero with the process (`started_at`). `route` is the route's template, or `unmatched`;
  no path, query, key id or header is ever a label.
- `counts[i]` is the number of requests that took at most `buckets[i]` ms and more than the bucket before; the last entry is
  those over the top bucket (not cumulative). `/sse` is counted in `requests` and not timed.
- `db_pool` is SQLAlchemy's pool as it reports itself (`overflow` is negative until the pool has opened `size` connections).
- `heartbeats` is one row per service that has reported; `snapshots` one row per engine and account in the newest snapshot
  that listed it. Ages are measured on the api's clock from receipt.
- Nothing is sent anywhere: no agent, no exporter, no outbound call.

Adding the read to a key: `metrics` is a read name this version introduces. A scopes file that names a read the running api
does not know is refused whole, so add `metrics` to `scopes.json` only once this version is the one running.

## Automatic paper arming

**Built, not switched on.** This section describes what the code does when the owner has switched it on. Nothing here runs
until he has: it needs the scope names below in his `scopes.json`, the requesting key, the decisions folder on the host, and
his standing yes. Until then every arming is the owner's own `POST /control/arm`, as before.

For the paper account only. `paper` is a literal on this path: an api whose own account is another refuses the standing yes and
the nightly request with `AUTO_NOT_PAPER`, and the record that is written says `paper` whatever any file or request says. The
steps that only end or report something are not refused there: a revoke is accepted and `auto_suspended` is held. An automatic
arming made while the api ran as the paper account's is not served, and no take of it is noted (`ARMING_WITHDRAWN`), by an api
started again as another, also when the account has the same label.

1. **The standing yes.** `POST /control/standing_grant` (owner, Access and a fresh TOTP code) takes the same limits as an arm
   (`account_ref`, `env: "paper"`, budgets, the three loss limits, `max_positions`, `max_gross_usd`) and no end time. It is
   checked like an arm (ceilings, no kill in force; `ARM_TOO_LONG` when `max_arm_hours` is shorter than 09:48 to 16:00 New York,
   the longest a night can need) and stored as one audit row `standing_grant` with the limits and their
   `figures_sha256` (sha256 of the six figures in core's canonical JSON). It arms nothing. A new one while one stands is accepted
   and is the one that counts. `POST /control/standing_revoke` `{account_ref}` (the signed-in owner, no code: off is easier than on; with no `account_ref`
   it ends every standing yes there is, one audit row each, and a wrong one is `422`) ends it, is accepted
   and audited also when nothing is granted, and answers `was_granted`. It also stops
   counting at the first `disarm` (the owner's or a service's), `kill` or `kill_clear` after it, and at any change of the kill
   folder after it: the row keeps the folder's time of last change beside the record (`control_mtime_ns`), and a yes stands only
   while the folder's time is exactly that one and not later than the yes. A row without it does not stand.
   **A kill that cannot be written** (`500 KILL_WRITE_FAILED`: the disk is full, say) stops the desk all the same. In the same
   request the api writes the owner's own disarm, one `disarm` row with `cause` beside the record, for its account, armed or not,
   and for any other that still has a standing yes. It ends the yes and an arming in force, automatic or his own, its take noted
   or not, and an arm or a yes still on its way is refused behind it (see "A stop overtakes"). The answer stays the failure,
   whatever the kill's scope, and `codes` goes on with what is true after it, read again and not concluded:
   - the kill in force for what he tried to stop, the whole desk or the engine he named: `KILL_1_IN_FORCE`, `KILL_2_IN_FORCE`,
     `KILL_3_IN_FORCE`, `NO_KILL_IN_FORCE` or `KILL_UNREADABLE` (counts as state 1). An older, lower kill may still be there; and
     when only the last sync of the folder failed, the new one is in place, though it may not outlive a power cut. A kill of one
     engine is not one of the desk: it is not named when he tried to stop the desk;
   - `STANDING_YES_ENDED` or `STANDING_YES_NOT_ENDED`, and `ARMING_ENDED` or `ARMING_NOT_ENDED`, each left out only when it is
     known that there was none. `NOT_ENDED` also means that it could not be read. `errors` then says that Disarm ends it, once
     accepted. When no row could be written, a change of the kill folder may have ended what is automatic; his own arming goes on
     until a disarm. A folder that cannot be read ends nothing, it only hides what is automatic until it can be read again: with no
     row that is `NOT_ENDED` too.

   **A stop overtakes.** An arm or a standing yes that he sent before a stop and that was held up does not go into force after it.
   `arm` and `standing_grant` look at the audit chain and the kill folder first of all, and again once they hold the audit
   chain's lock. When a `disarm` of the account, a `kill` or a `kill_clear` came in between (for a yes also a `standing_revoke`),
   when the kill folder has changed or cannot be read, or when a kill is there, the answer is `422` with `STOP_SINCE_REQUEST`, the
   refusal is an audit row, and the step-up code is not spent. Ask again only if it is still wanted.
2. **The one request a night.** `POST /control/auto_arm` `{account_ref, ny_date, figures_sha256}` from a machine key whose scope
   is `{"control": ["auto_arm"], "read": ["control"]}` and nothing else. Outside 09:48 to 09:55 New York, for another day or
   account, it is refused (`AUTO_WINDOW`, `UNKNOWN_ACCOUNT_REF`; audit row `auto_refused`) and the night stays open. Inside, the
   api reads for itself:
   - tonight's decision, `<New York date>.json` in the read-only folder `QD_API_ARM_DECISIONS` (default `/auto-arm/decisions`):
     `NO_DECISION` (absent, a link, too large, not JSON, a repeated key, another schema), `DECISION_NOT_TODAY`, `DECISION_STALE`
     (older than 15 minutes, or from the future), `DECISION_RED` (`green` not true, `red` not empty, `items` not exactly the twenty
     names each exactly `true`, or no `session_kind` and `session_close` it can read: a close on another day, already past, or later than
     16:00 New York is refused, never shortened), `DECISION_FIGURES_DIFFER`, `DECISION_ACCOUNT_DIFFERS` (its `account_ref` is
     missing, not a string, or not the request's account; no other key about an account is judged);
   - its own calendar for the day: `NO_SESSION_TODAY`, the calendar's own code when it cannot say, `DECISION_SESSION_DIFFERS`
     when the close or the half-day flag is not the decision's;
   - its own state, under the audit chain's lock: `KILL_IN_FORCE`, `ALREADY_ARMED`, `NO_GRANT`, `GRANT_STOPPED`,
     `KILL_SINCE_GRANT`, `AUDIT_BROKEN`, `GRANT_INVALID`, `FIGURES_CHANGED`, the ceiling codes, `ARM_TOO_LONG`, and
     `SETTINGS_CHANGED` when `api.json` cannot be read, is invalid or no longer says what this process loaded. New values count
     only after a restart. The owner's own arm does not read the file again.

   The clock is read again once the lock is held: a request that waited out of the window is `AUTO_WINDOW`, a decision that grew
   too old meanwhile is `DECISION_STALE`, and `issued_at` is that later time.

   One `auto_attempt` row carries every reason; with none, the `arm` row (actor `auto.standing`) is written in the same
   transaction and the answer is `200` with the record. The arming ends at the session's close (13:00 New York on a half day),
   which is never later than 16:00 New York. An attempt, refused or not, is the night's only one: a later request inside the
   window is `409 ALREADY_ATTEMPTED`. Two more things shut a night, each with a second code beside that one: an attempt row that
   cannot be read (`ATTEMPT_UNREADABLE`: it may be tonight's) and one for a later day (`ATTEMPT_AHEAD`: a clock that went on and
   came back). **The way out of both is a new standing yes, given after that row**: rows older than the yes in force that cannot be
   read or are dated ahead count no more. With no yes in force they count. A readable attempt for tonight always counts, whatever
   yes came after it.
3. **The take.** Execution reports on `POST /ingest/arm_taken` (scope word `arm_taken`; `src/quantdesk_api/schemas/arm_taken.schema.json`):
   `{schema: "quantdesk/arm_taken@1", account_ref, ny_date, issued_at, taken, codes, ts}`, the arming named by its record's
   `issued_at`. It is an audit row `arm_taken`, not a disarm, and stops no standing yes. Until 09:59 New York (the api's clock)
   the arming is served as armed, but with no take noted only while the very yes it was made under stands and no kill is in
   force: after a revoke, a disarm, a kill, a clear or a newer yes no arm record is served, no take is noted and a new yes does
   not bring it back. On a clock that stands more than 60 s before its `issued_at` (a clock put back) it is not served and not
   taken, noted take or not. A kill ends tonight's automatic arming for good, its take noted or not: from the kill on it is served as
   not armed, also after the clear and under a new yes. The api sees a kill by its own `kill` or `kill_clear` row, by the kill
   itself, and for one set and cleared on the host by the kill folder's time, which must still be the one kept at the yes. The
   owner's own arming is served beside a kill, as ever. Once its take is noted, a revoke ends later nights only: a disarm ends this one. A `taken: true` report before 09:59 keeps it to
   its end; one that carries any code is invalid. Silence withdraws it at 09:59.
   A `taken: false` report withdraws it at once, at any time up to the session's close and after a noted take too. No later
   report brings it back: `/control/state` then serves no arm record, the
   owner's own arm is not blocked and the standing yes stands. A withdrawal is one audit row `auto_withdrawn`
   (`NOT_TAKEN_BY_DEADLINE` or `TAKE_REFUSED`), never a `disarm`. A read of the state writes it when it gets the audit lock without
   waiting, else the next reader does; the answer does not depend on it. The owner's own arming needs no report.
   A report the api notes is answered `200`. One it does not note is answered `422` and leaves no `arm_taken` row:
   `NO_SUCH_ARMING`; `NOT_TAKEN_BY_DEADLINE` at or after 09:59 New York of the arming's day, for any `taken: true` and for a
   `taken: false` about an arming that was withdrawn, ended or is no longer the one served;
   `ARMING_WITHDRAWN` before that, when the arming was refused or withdrawn, is no longer the one served, or, for a take, a
   kill is in force or the yes it was made under is not the one that stands now, or this api does not serve it (it runs as
   another environment, or its clock stands before the arming's own time).
4. **The state.** `GET /control/state` carries `auto`: `granted`, `granted_at`, `grant_figures_sha256` and `grant_figures`, the
   six figures the yes was given for (null when no yes stands), `figures_match` and
   `figures_checked_at`. `figures_match` compares them with what the server holds: `true` when the `figures_sha256` of the
   newest night decision that can be read (tonight's or an earlier one, red or green, whatever account it names; only the ten
   newest files up to today are tried) is the yes's own and `api.json` still allows the figures; `false` when that hash differs, `api.json` refuses them or is no longer what this process loaded, or they no
   longer give the stored hash; null when
   no yes stands, none of those ten can be read or a hash cannot be read. `figures_checked_at` is that decision's time, or null.
   It is for the owner's page: the nightly request is held to tonight's decision as in 2. Also
   `night: {ny_date, attempted, refused, armed, taken, judged}` (`judged` from 09:59 New York on) and `outcome`: `pending`,
   `taken` or `did_not_arm`. A night that was taken and then let go by execution stays `taken` with `night.armed` false; when
   the refusal carries `AUTO_UNCONFIRMED` it is `did_not_arm`, with `night.taken` false. After a kill it stays what it was, with
   `night.armed` false. `attempt_code` is `ATTEMPT_UNREADABLE` or `ATTEMPT_AHEAD` while that is what shuts the night, else null.

5. **The switch.** Execution reports what its own suspended marker says on `POST /ingest/auto_suspended` (scope word
   `auto_suspended`; `src/quantdesk_api/schemas/auto_suspended.schema.json`) at its start, at every change and every 60 s:
   `{schema: "quantdesk/auto_suspended@1", account_ref, suspended, reason_code, since, ts}`; `reason_code` and `since` are null
   when `suspended` is false. It is a report: it stops nothing and is no audit row. `auto.switch` is
   `{state, reason_code, since, reported_at, ended_by}`, where `state` is `off` (no standing yes in force), `on` (one in force and
   the last report says not suspended), `suspended` (one in force and the last report says so, with its `reason_code` and `since`)
   or `not_known` (one in force, and no report or the last one older than 180 s). `not_known` is never to be shown as on.
   `ended_by` is `{action, reason, ts}` from the audit row of the first `disarm`, `kill` or `kill_clear` after the yes, while that is
   what keeps the switch `off`; null when the owner withdrew, never gave one, or the kill was set or cleared on the host (no row).
   A report older by its `ts` than the one held is `409 older`; one for another account is `422`. The last report is held
   in the running api's memory: after a restart the state is `not_known` until the next report.

The key field `control` with its word `auto_arm`, and the `ingest` words `arm_taken` and `auto_suspended`, are scope names this
version introduces (the `read` word `control` is older). A scopes file that names a field or a word the
running api does not know is refused whole, so add them to `scopes.json` only once this version is the one running.

**What ends or refuses an ordinary night.** Each of these is quickly done without a thought of the night:

| What was done | What it does | What to do |
|---|---|---|
| `api.json` edited, the api not restarted | the night's request is refused (`SETTINGS_CHANGED`) and the night is used up; the yes stands | restart the api after every edit, before the night |
| any file or folder made, renamed or removed in the kill folder, also core's own `.lock`, which the first kill or clear makes | the yes ends for good, and tonight's automatic arming with it, taken or not, also when the file is gone again; a name core does not know is a kill while it is there | leave the folder alone; give a new yes afterwards |
| a kill set, and cleared again, by the api or on the host | the yes ends for good, and tonight's automatic arming with it, taken or not | give a new yes after the clear |
| a new yes after tonight's arming and before its take is noted | tonight's arming is gone and the night is used up; the new yes counts from the next night | give it before 09:48 New York, or after the take |
| the budgets of the figures written in another order | the hash is another one (`figures_sha256` covers the order of the list), so the night's request is refused (`FIGURES_CHANGED`) | keep one order on the page and on the host; after a change give a new yes |
| a database put back to an earlier time | a yes that was ended after that time stands again, for the row that ended it is gone | after ANY restore first revoke, then give a new yes |
| an attempt row that cannot be read, or one dated ahead | every night is refused (`ATTEMPT_UNREADABLE`, `ATTEMPT_AHEAD`) | give a new yes |
| a kill that cannot be written (`KILL_WRITE_FAILED`) | the api disarms instead: tonight's arming, his own too, and the yes end | see what the answer's codes say still stands; free the disk; give a new yes |
| a revoke or a disarm before the take is noted | tonight's arming is gone, and the yes with it | give a new yes for the next night |

**Limits.** Known and left as they are:

- **The kill folder gone and back with its old time.** The yes knows the folder by its time of last change. A folder taken away
  and put back with exactly the old time, to the nanosecond, looks as if nothing had happened, and the yes stands.
- **A withdrawal that could not be written, and a clock put back.** When nobody took the arming by 09:59 and the database could
  not write that down, a clock that is then put back before 09:59 serves the arming again until 09:59.
- **A key twice in a report's body.** In `arm_taken` and `auto_suspended` the last one counts; the report is not refused.
- **Another account, another owner.** The yes belongs to the account it names. The disarm of another account does not end it, and
  it still stands when `api.json` names another owner: withdraw it before such a change.
- **A take sent again too late.** After 09:59 New York, or after a revoke, a take sent again is answered `422` on purpose, also when the
  first one was noted and only its answer was lost: execution has dropped the arming by then. The state still shows the take that
  was noted, `night.taken` true and after a mere revoke `armed: true`, until execution's refusal or a disarm arrives.
- **Ceilings lowered between the arming and its take.** `api.json` is not held against an arming that is already made: with lower
  ceilings and a restart it is still served and its take is noted, while `figures_match` turns `false`. The new ceilings count from
  the next arming on. To end tonight's, disarm.
- **`pending` after a stop.** After a revoke, a disarm or a kill before the take is noted, no arming is served, but `outcome` stays
  `pending` until 09:59 New York, when it becomes `did_not_arm`. Read `night.armed`, not `outcome`, for what is armed now.
- **A read in the very second after 09:59.** A take that came in time but is still being written down is not seen by it: such a read
  may say `did_not_arm` once, and the next one says `taken`.
- **A revoke after a noted take** ends later nights only. To end tonight's, disarm.
- **A failed kill waits for the audit lock.** When the kill file cannot be written, the disarm that takes its place waits for the
  audit chain's lock as long as another request holds it, with no limit: giving up would leave the desk armed. The console stops
  waiting after 15 s and says "Not confirmed". Then look at the state, and press Disarm.
- **A failed kill that leaves no trace.** When neither the kill file nor the disarm row can be written and the kill folder did not
  change, an arm that is held up at that moment has nothing to see, and goes into force once the database takes rows again. Look at
  the state after such an answer, and press Disarm.
- **A request held up before its first look.** An arm, a yes or a clear that is held up on its way to the api, or that waits there for a
  free thread or database connection, has not looked yet. A stop that is answered meanwhile is then an earlier one for it. The step-up
  code sets the limit: it is good for at most 60 s from when it first shows. A wait for the database's first answer is not such a
  case: the time and the kill folder are looked at before it, and a stop whose row is dated after that time counts as one since.
- **A stop dated ahead.** When this host's clock is set back, a stop from before counts as one since for every arm, yes and clear
  until the clock has passed its time: they are refused (`STOP_SINCE_REQUEST`). A disarm, a revoke and a kill are not.
- **A Stop waits for the kill folder's lock.** While another process holds that lock (`qd-kill`, a clear), a `kill` has no answer and
  has set nothing, with no limit; the console stops waiting after 15 s and says "Not confirmed". A Disarm does not need the lock: press
  Disarm.
- **The audit lock.** `auto_arm` checks the chain from the standing yes on while it holds the audit chain's lock, so every
  other writer of an audit row waits that long: about 1 s at 27,000 rows, and longer as the rows after the yes grow in number.
  A new yes starts the count again.

### Going back to the version before automatic arming

The version before this one knows no withdrawal: it reads the newest `arm` or `disarm` row, so it would serve an automatic arming
that was withdrawn as `armed: true` again until its end. And it refuses every machine call with `503` while `scopes.json` holds
the words above. So, in this order, each step done before the next:

1. **Withdraw the yes**: `POST /control/standing_revoke` with no `account_ref`. `/control/state` says `auto.granted: false`.
2. **Disarm**: `POST /control/disarm` for the account, also when the state already says not armed. The newest row is then a
   `disarm`, which both versions read as not armed. This ends an arming of the owner's own too.
3. **Take the new words out of `scopes.json`**: the field `control` (with `auto_arm`) of the requesting key, and `arm_taken` and
   `auto_suspended` under `ingest`. Leave the word `control` under `read`: the old version knows it, and execution reads the
   state with it. From here on this version refuses those requests and reports; the other machine calls go on.
4. **Only then start the old image.** Check that `/control/state` says `armed: false` and that a machine call is answered.

No table was changed, so there is no migration to undo. The audit rows of the new kinds stay in the chain, which still verifies.

## Clock skew

`GET /health` answers `now` (this api's clock, to the microsecond), `clock_skew_warn_s` (0.5), `clock_skew_warn_behind_s`
(10) and, per service that has reported, `clock_skew_s` and `clock_skew_warn`. Both per-service keys are optional: a service
that never reported (`NEVER_REPORTED`) has neither. The skew is the api's receipt time of the newest heartbeat (taken after
the signature, JSON and contract checks) minus the `ts` the service stamped when it built that heartbeat, rounded to the
millisecond. Nothing is subtracted or averaged, so it measures the clock difference plus a delay d >= 0: the rest of
the sender's tick, its retries (core's publisher waits 2 s, then 4 s), the network and the api's checks.

- The api's clock minus the sender's is at most `clock_skew_s` and at least `clock_skew_s - d`: an upper bound, one-sided.
  A sender that is behind reads high by d; one that is ahead reads closer to zero by d, so a value near zero does not
  prove the clocks agree to better than d.
- It is the newest stored heartbeat's value, as old as `age_s`.
- A sender more than 60 s ahead is refused at ingest (#723) and goes `STALE`, so no skew below -60 s is shown.
- `clock_skew_warn` is a flag for the console and never changes a status. The api keeps only the newest heartbeat per
  service, so there is no window of beats to take a minimum over; the bounds are asymmetric instead, because d only adds:
  - ahead: true when `clock_skew_s` is below `-clock_skew_warn_s` (-0.5 s). No delay makes a reading negative, so the
    sender's clock is ahead by at least that much. Exactly -0.5 is not flagged.
  - behind: true when `clock_skew_s` is over `clock_skew_warn_behind_s` (10 s). Retries are invisible to the api (a re-send
    carries the same `ts`; the signed `x-qd-timestamp` of each try would show them, at the cost of a stored column), so the bound sits over core's 2 s + 4 s retry waits plus a few seconds of transit and the
    sender's tick (execution posts its snapshot first, on a 3 s timeout). Exactly 10 s is not flagged. The trade-off: a
    sender behind by 0.5 s to 10 s is not flagged, and a send whose attempts each hang to a timeout before retrying can
    still raise it for one beat. A clock that is off raises it on every beat.
  - false whenever the service's `status` is `down` (`STALE`, `CONTRACT_MISMATCH`, or a heartbeat that says it is down):
    the beat is no longer current, or the service is already shown as down. `clock_skew_s` is still shown, like
    `version` and `checks`.
- The same `clock_skew_s` is in `/metrics` `heartbeats`.

## Paging: roles and exit checks

Everything that pages shares `/data/alerts` (core's spools, latches and priority-5 markers) and sends under one pager
lock. Core 0.3.1 (`CORE_SHA`) gives each `Alerts` an `owner` role; every construction site passes one, because a single
site without it brings back core 0.3.0's rule (claim every marker at 60 s) for the whole folder.

| Who | Role | `Alerts` | Last call |
|---|---|---|---|
| `/internal/alerts` (every request) | `api` | one per process (`alerts_relay.alerts_for`), built on first use | none: never `exiting=True` |
| `qd-alerts-flush` thread (`serve`) | `api` | the same instance as the relay | `flush_and_check()` each 30 s round |
| `anchor`, `digest` jobs | `api-jobs` | `_pagers` in `__main__`, one per job run | `flush_and_check(exiting=True)` in a `finally` |

- A priority-5 page that no channel sent writes a marker naming its role and the `Alerts` that raised it. That
  instance claims it 60 s after the page; any other instance only at 120 s (core's `P5_FALLBACK_GRACE_S`), leaving a
  tombstone. Core also holds a repeat of a waiting priority-5 page only behind a copy its own instance raised.
- The relay and the flush thread share one instance, so a relayed page's loss is claimed at 60 s: normally by the
  flush thread within one round (60-90 s, logged once as `page_lost`), or by a request that runs first (503
  `EARLIER_PAGE_LOST`). An engine that posts the same priority-5 page again while its first copy waits is held behind
  that copy: one copy and one marker in the spools, one emergency when a channel is back, and every post answered 503
  `PAGE_LOST`, so the engine failed closed at once.
- The shared instance is safe across request threads: every use is under the pager lock, and core's `Alerts` guards
  its own state with a lock (it already runs each page's channels on threads of their own).
- **Restart the api after rotating a pager secret** (`qd_telegram_*`, `qd_pushover_*`): the instance keeps the channels
  it was built with. Two states are not kept: a pager that cannot be built (a bad Telegram pair) is 503
  `PAGER_UNAVAILABLE` and retried on the next request or round, and a pager built without Pushover is rebuilt once the
  two Pushover files form a usable pair.
- The jobs end with core's exit check under the pager lock: their own priority-5 page still unsent counts as lost at
  once (its marker stays, so the api raises it again after the grace), and so does any other page found lost past its
  deadline. Either way the job logs `page_lost` and exits 1, so the host's `OnFailure` pages, the digest's existing
  rule for a lost page. A job never claims a relayed page's marker inside the grace.

### Quiet hours (`QD_QUIET_HOURS`)

In the owner's quiet hours no page of the api makes a sound: not its own (jobs, digest), not the engines' it relays, not
core's notice that a channel did not take a page. A page may ring at night only for an open trade that cannot be protected or
closed, and the order service raises those itself, on its own channels.

- **The setting** is `HH:MM-HH:MM Area/City`, exactly: the start (in), the end (out) and an IANA time zone, for example
  `22:00-07:00 Europe/Berlin`; the wall clock of that zone counts, over both daylight-saving changes. The zone has a
  slash (`UTC` and `EST` are not usable), and start to end is at most twelve hours, so `07:00-22:00`, the two swapped, is
  refused. It has no default. Missing, malformed or refused: there are no quiet hours, and every page is core's own request,
  byte for byte. It is the order service's setting in the same form, and both the `api` and the `job` service need it. It is
  read at the start.
- **Without sound** is Pushover priority -1, nothing repeated, and Telegram's `disable_notification`. The page still says
  `URGENT` or `ALERT`; on Telegram after core's word for a silent message: `QuantDesk INFO: URGENT, sent without sound: ...`.
- **Nothing else changes**: priority, latches, spool, the 60 s marker, a lost page and the answer to the engine (`PAGE_LOST`).
  The hours are asked when a page is sent: one spooled in the night and sent in the morning goes as core sends it. An error
  once the request to Pushover has started leaves the page in the spool; it is never sent a second time at once, with sound.
- The log says `quiet_hours` with a `state` when a pager is built: `on`, `unset`, `unreadable`, or `not_set` (core's channels
  could not take the rule: every page rings), and with `quiet_now` (`true` or `false`), so a wrong setting shows at the
  start. Never the hours or the zone.
- The desk watch below is not a page of the api: its checks reach the phone through healthchecks.io's own integrations, and
  this setting does not touch them.

## Desk watch (dead-man checks)

`serve` starts one watcher in its own thread (never on the event loop: core's `HealthChecks` is synchronous and the
loop also serves the alert relay). Every 60 s it reads the api's own arm record (the audit chain, as `/control/state`
serves it) and execution's stored snapshots, and pings two healthchecks.io checks through core's `HealthChecks` with
the existing ping key `qd_hc_ping_key` (no new secret): success, or `/fail` with one reason word as the body (core puts
`host api` in front; never a symbol, price, quantity, account or host name).

| Check | Fails with | When |
|---|---|---|
| `qd-api-desk-watch` | `SNAPSHOT_STALE` | the desk is watched (an account armed by the api's record, or its newest snapshot holds a position) and that account's newest snapshot is older than 120 s (or there is none). Age is the older of `as_of` and arrival. The snapshot's own `armed` flag is not used |
| | `POSITION_UNPROTECTED` | while watched and **inside the regular session only** (open to close from market-data's calendar; Mon-Fri 09:30-16:00 New York when it cannot say): a position an engine lists shows `protected_at_broker` other than true (false, null or missing) in the newest snapshot and every one before it, with at least two snapshots in that run, for over 60 s. The run is timed from the older of its first snapshot's `as_of` and arrival, or from the open if that is later: a hold carried over the night gets 60 s after the open for execution to place the day's stops again. Outside the session a hold needs only freshness (option stops are day orders and lapse at the close; execution pages that hold itself). A broker position no engine lists (`broker_position_count`) makes the desk watched but is not checked for protection here: execution's reconcile owns it (`UNKNOWN_POSITION`) |
| `qd-api-clone-heartbeat` | `HEARTBEAT_STALE` | on a session day from 09:25 New York to the close (from market-data's calendar), while options_clone has a budget in an unexpired arm record or holds a position: the clone's `slo.heartbeat_age_s` in the newest snapshot is null or over 30 s (execution's `heartbeat_max_s`), or the newest snapshot does not list the clone, or is older than 120 s. If the calendar cannot say whether today is a session, a weekday counts as one, to 16:00; Saturday and Sunday do not. From the clone's own verify-flat time, 40 min before the close (15:20, or 12:20 on a 13:00 close), an account is no longer judged once its newest snapshot, no older than 120 s, lists the clone with no position and no working order: the clone ends its session there when flat and stops its heartbeat (its `session_end`). A stale or missing snapshot, a snapshot without the clone, or one showing a clone position or working order keeps the account judged to the close |
| both | `DB_UNREADABLE` | the database cannot be read (each read has a 5 s statement timeout on Postgres) |

- A check fails when 2 of its last 3 ticks were bad. A bad tick short of that sends no ping at all, never a success,
  so one slow query does not page and an outage is never reported healthy; healthchecks.io's grace covers the gap.
- Not watched (disarmed and flat, a weekend): `qd-api-desk-watch` pings success (`quiet`); outside its window
  `qd-api-clone-heartbeat` pings success (`not_due`). Both are pinged every minute, all week.
- An exception inside a tick is logged as `desk_watch_error` with its class only, sends nothing, and the next tick runs.
  An exception judging one check is logged with that check's slug and silences only that check (its grace pages);
  the other check still pings.
  A thread that has died sends nothing, and healthchecks.io pages after the grace.
- It only reads: no row, no arm, disarm or kill. Without the ping key the api still serves (`desk_watch` `no_deadman`
  in the log) and the checks page for lack of pings.
- One watcher: the image runs one uvicorn process (an app object, no `workers`), the `job` service never starts the app,
  and the watcher holds an advisory lock on `/data/desk-watch.lock`; a second process on the same data folder pings
  nothing until it holds the lock. Shutdown asks the thread to stop and waits for it at most 15 s, best effort: a tick
  can take longer (a few 5 s reads, calendar calls, two 5 s pings), and the thread is a daemon that ends with the process.

**Owner steps.** Create both checks in the healthchecks.io `quantdesk` project, exactly these slugs, before deploying
the image that pings them (until then the pings answer 404 and nothing pages):

| Slug | Kind | Period | Grace | Tier | Integrations |
|---|---|---|---|---|---|
| `qd-api-desk-watch` | Simple | 1 min | 2 min | URGENT | Pushover (emergency priority) and Telegram |
| `qd-api-clone-heartbeat` | Simple | 1 min | 2 min | URGENT | Pushover (emergency priority) and Telegram |

Simple, not Cron: the watcher pings both checks every minute, every day of the week (success outside their windows),
so a fixed 1-minute period is the whole schedule. The New York hours live in the watcher, not in healthchecks.io; if a
Cron kind is used instead it must be `* * * * *` in America/New_York, which is the same thing. The ping key is the one in `qd_hc_ping_key` already mounted on the
`api` service (from `/run/quantdesk/secrets/api/qd_hc_ping_key`); `hc-ping.com` is already in the api's egress
allowlist.

## Journals

`/data/control-fallback.jsonl` (a kill that took effect while the audit chain was down) and `/data/audit-anchors.jsonl` are core
hash-chained files and are **never created on the way**: a missing or empty one is refused (`FALLBACK_JOURNAL_MISSING`: a kill
then answers 503 with `EFFECT_APPLIED`, the kill file having been written; the anchor job exits 1; `/health` shows `journals` down).
`python -m quantdesk_api serve --init` creates each one, with a genesis line, only when it is absent; run it on a new host.

## Configuration

Locations come from the environment (`QD_API_CONFIG`, `QD_API_SCOPES`, `QD_API_READINESS`, `QD_API_CALENDAR_URL`, `QD_API_ARM_DECISIONS`, `QD_PROXY_URL`, `QD_QUIET_HOURS`, `QD_CONTROL_DIR`, `QD_DATA_DIR`, `QD_DB_HOST`, `QD_DB_NAME`,
`QD_DB_USER`); **secrets only from files in `/run/secrets/`**:

| File | What |
|---|---|
| `qd_api_db_password` | the Postgres role's password (the api only ever builds a Postgres URL) |
| `qd_ingest_keys` | JSON `{"<key id>": "<secret>"}` for every machine key |
| `qd_totp_secret` | the arming step-up secret, base32 |
| `qd_telegram_bot_token`, `qd_telegram_chat_id`, `qd_hc_ping_key` | Telegram pages (own and relayed), and the healthchecks.io ping key for the jobs' dead-man pings and the desk watch |
| `qd_pushover_app_token`, `qd_pushover_user_key` | Pushover pages at priority 4 and 5 (own and relayed), beside Telegram. Optional: missing, empty, malformed or the "absent" marker leaves the api Telegram-only (core reads them; a bad Telegram pair is still a refusal). Pushover needs `api.pushover.net` in the api's egress allowlist |

**Kill file:** the api writes core's `<control dir>/ROOT` (root) or `<control dir>/<engine>` as the contract's `kill` JSON record, never a touched `KILL`.

**Access JWKS:** `access.jwks_url` (optional) is re-fetched through `QD_PROXY_URL` on a kid miss, when the file is older than `jwks_refresh_s`, and hourly by the `jwks-refresh` job; the last good file stays on any failure.

**Focus freeze:** from 09:25 New York on a session, an options edition replaces that session's held edition only if nothing but run, time and pre-market check differ (409 `frozen` otherwise); the newest pre-market check is kept apart and put back on the served edition.

**Staleness:** execution publishes a snapshot and a health beat every 60 s. `snapshot_stale_s` is 90 (one missed beat plus the HMAC window's slack is still current, two are stale) and each expected service's `stale_after_s` is 150 (two missed 60 s beats and a margin before it reads `down`); `market-data` is expected because it publishes every 60 s. Shorten them only with the publishers' cadence.

`config/api.example.json` and `config/scopes.example.json` show the two policy files. `api.json` has no defaults for the arming
ceilings and a missing or invalid one stops the api from starting.

## Run

```
make bootstrap   # hash-locked dev set into ../.venv, then quantdesk-core from ../quantdesk-core (must be at CORE_SHA)
make ci          # ruff, mypy --strict, pytest (SQLite layer, network blocked), contract lock, no test doubles
make test-pg     # the same tests on Postgres 16 in a container (needs Docker; CI job test-postgres)
make docker      # exports core at CORE_SHA into .core/ (git archive) and builds offline with --build-context core=.core
python -m quantdesk_api [serve|migrate|anchor|digest|jwks|downgrade <revision>]
```

## Deploy

CI publishes `ghcr.io/algorythmos-ai/quantdesk-api` on `integration` and `main` (digest in the job summary); the host pulls it
by digest through `qd-deploy api <digest>`. `serve` runs the migrations to head first; an image does not start against a database that is ahead of its own newest revision: every command stops with `DB_AHEAD_OF_IMAGE`. Going back across a migration therefore means stepping the schema down first, with the newer image and the api stopped: `python -m quantdesk_api downgrade <revision>`. It reads only the database settings and its password secret, not the policy file or the contracts. Exit 0: done, or already there. Exit 2: refused, with the reason on stderr, and nothing changed. Exit 1: the database could not be reached or the step failed (`DB_ERROR`, `DB_NOT_CONFIGURED`, `DB_PASSWORD_MISSING`), rolled back with its transaction; on Postgres the step waits at most 10 s for its table lock. Any non-zero exit means: do not swap the image. It refuses an unknown revision, one not behind the database, a database ahead of the image, and any step whose migration does not set `down_keeps_data = True`, so a rollback never drops rows. Every migration must set that flag (a test checks); today only `0003` (the `order_events (event, ts)` index) can be stepped down, to `0002`. The images released before this command cannot step down; the newer image always does it. `jobs.yaml` holds the three scheduled
jobs (compose service `job`, project `qd-platform`): the audit anchor at 16:50 New York, the health digest at 07:00, and `jwks-refresh` (`python -m quantdesk_api jwks`, hourly at :07), which re-fetches the Access JWKS from `access.jwks_url` through `QD_PROXY_URL`, keeps the last good file on any failure and exits non-zero when it could not refresh. The anchor verifies the whole
chain, records its head, appends it to `/data/audit-anchors.jsonl` (a core hash-chained file the host's anchor job can carry
off the host) and checks that the previous anchor still holds; a break pages at priority 5 and exits non-zero.

## Branches and releases

`integration` is the default branch: branch from `origin/integration`, open the PR into `integration`, let the `ci` checks
(`test`, `test-postgres`, `image`) pass, squash-merge. `main` is the release branch: it takes only a release PR from
`integration`, merged by the owner with a merge commit, never squashed. The first release PR (#7, 2026-12-06) was merged as `97e2175`,
and the host has run its image since 2026-12-06 (quantdesk-infra `docs/runbooks/p2-record.md`, step 3e). The host
deploys by image digest, so `main` does not change what runs until the owner runs `qd-deploy`; quantdesk-infra's
`qd-deploy-notify` (weekdays 17:15 New York) pages when `main`'s image was built after the one the host runs.

## What it never does

- It never places or cancels an order or holds a broker key. It arms trading only on the owner's word, through Access and a TOTP code:
  his arm for one session, or, when the owner has switched it on, his standing yes for the paper account, on which the api arms
  that account itself each night when every check is green ("Automatic paper arming": built, not switched on). Nothing automatic
  exists for any other account.
- It never accepts an arm record, a limit, a kill or a clear from a machine key. A service may report a `disarm` (the safe direction);
  when the owner has switched it on, one narrow key may ask for the night's automatic paper arming, with no limit in its request.
- It never reads a secret from the environment or a dotenv file, and never logs one: logs are JSON lines with a redaction rule and no request bodies.
- It never contains a shadow mode, paper profile, simulator, dry-run flag or fixture switch. The SQLite engine of the unit layer exists only under `tests/`.
- It never stores a headline, statement, setup name or review link (the denylist; an entry intent's own reason code, which `/trades` serves, is the one place a setup is named), and never puts a symbol, price or account number in a page.
- It never falls back: no scope means no access, no JWKS means no owner, a missing policy file means no start, a stale source is `down`.
