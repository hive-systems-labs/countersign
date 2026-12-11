# Countersign service: HTTP API

The Python service in `service/` is a second implementation of the engine specified in
[engine-contract.md](engine-contract.md). It produces the same audit log as `engine.js`, byte for byte,
and adds three things the browser engine does not have: a SQLite store, this HTTP API, and an adapter
that lets a live Claude model propose the actions instead of recorded turns.

Standard library only. Written for Python 3.11 or later; developed and tested on 3.14.

## Running it

All commands run from the `service` directory.

```
cd service
python -m countersign eval                      # all 212 cases, exit 1 if any fails
python -m countersign run-case SC-02            # one case with its audit trail
python -m countersign serve --db countersign.db # the API on http://127.0.0.1:8787
python -m countersign verify evidence.json      # check an evidence bundle
```

Tests, from the repository root:

```
python -m unittest discover -s service/tests -v
```

| Command | Options |
| --- | --- |
| `eval` | `--off NAME` switches a guard off (`claimCheck`, `idempotency`, `policy`, `retries`, `approvalRecheck`; repeatable), `--json`, `--evidence FILE`, `--data DIR` |
| `run-case ID` | `--model recorded\|claude`, `--model-id ID`, `--max-turns N`, `--evidence FILE`, `--data DIR` |
| `verify FILE` | `--expect-head HASH` compares the chain head with one you obtained elsewhere (64 lowercase hex characters; anything else is refused); `--max-bytes N` raises the largest file that is read (default 8 MiB) |
| `serve` | `--host` (a name, an IPv4 address or an IPv6 address without brackets, such as `::1`), `--port` (8787), `--db FILE`, `--clock wall\|simulated` (wall), `--max-body BYTES` (1 MiB), `--max-connections N` (64), `--max-turns N` (12, at most 40), `--model-id ID`, `--open-reads`, `--data DIR` |

Environment variables:

| Variable | Use |
| --- | --- |
| `COUNTERSIGN_TOKEN` | Bearer token for the API: at least 16 characters, printable ASCII only, no whitespace. A stray newline or a non-ASCII character is refused at startup, not silently kept: an HTTP header could not carry such a token, so nobody could log in. When unset, a token is generated at startup and printed once. |
| `ANTHROPIC_API_KEY` | Enables the live model. Read at startup, sent only to the model API. |
| `COUNTERSIGN_MODEL` | Model id for the live model. Default `claude-opus-5-5`. |
| `COUNTERSIGN_MODEL_FALLBACK` | `0` switches the refusal fallback off (see the live model section). |
| `ANTHROPIC_BASE_URL` | Another API endpoint. Must be `https`, or `http` on loopback. |

Without `--db` the state lives in memory and is lost on exit; `serve` says so in one warning line on
stderr at startup.

Exit codes: `0` success; `1` the check failed (`eval` with a failing case, `verify` with a bundle that
does not verify); `2` the command could not run (bad argument, unreadable file or data directory, port
in use, database in use, damaged or foreign); `3` the live model failed. A problem is reported in one
line on stderr, never as a traceback.

`verify` reads the file strictly (contract section 12, `verifyEvidenceText`): a number written as `22.0`,
a repeated key, an extra top-level field or text that is not JSON fails with `FAILED: number`,
`duplicate_key`, `format` or `json`. A file over 8 MiB (`MAX_EVIDENCE_BYTES`; the suite's bundle is about
1 MiB) fails with `FAILED: too_large` without being read; `--max-bytes` raises the limit.

A data directory whose files are not JSON objects of the expected shape is refused in one line that names
the file and the field (`.../policy.json: 'version' is missing or is not of type str`), and so is a policy
the engine cannot run (`policy: write tool waive_fee is not implemented; ...`). See "Changing the policy".

### Clock

`serve` runs on the **wall clock** by default. Every `ts` in the audit log is then UTC time in
milliseconds, and the day of the daily cap is the UTC day (`floor(ts / 86,400,000)`): it begins at
00:00 UTC, not at local midnight. The clock never goes back, even if the system clock does, and nothing a
client sends moves it: turns, ERP calls, timeouts and backoff take the time they take. A log written on
the wall clock has `clock_mode {"clock": "wall"}` as its second entry and is not reproducible entry by
entry, by design. The runtime does not sleep: between attempts it calls the ERP adapter's `backoff(ms)`
if the adapter has one ("A real ERP"); the simulated ERP answers at once.

`--clock simulated` is the clock of the browser demo, `eval`, `run-case` and the tests: it starts at the
seed's `epoch_ms` and advances by the policy's figures (800 ms a turn, 150 ms an ERP call, 8 s a timeout,
1 + 4 + 16 s of backoff), so the same input gives the same log and the same chain head. Its day is a
demonstration, not a control: time passes because requests are made. Measured: 458 cases of 40 turns with
three faulted calls each (125.9 simulated seconds per case) end the simulated day, and a refund that had
parked with `daily_cap_exceeded` then executes. On the wall clock the same 458 cases leave the clock and
the cap where they were (`service/tests/test_runtime.py`, `WallClock`).

Two things reset the books whatever the clock: `keep_state: false` on a case and `Runtime.reset_erp()`
restore the *simulated* ERP to its seed, ledger included. That is what a demo wants and it is not
available on a real ERP.

## Conventions

- Requests and responses are JSON in UTF-8. A request body must be a JSON object, sent with
  `Content-Type: application/json` and a `Content-Length`.
- JSON is read strictly: no duplicate keys, no `NaN` or `Infinity`, no unknown fields, and **integers
  only**. Amounts are in cents and times in milliseconds, as everywhere in the engine. `18.5`, `1e3` and
  `1850.0` are refused (`400 non_integer_number`). This is stricter than the browser engine, where
  `JSON.parse` cannot tell `1850.0` from `1850`; it changes what is accepted, never what is hashed
  (engine contract, section 3).
- A body is also refused with `400 invalid_json` when it holds an integer beyond ±(2^53 − 1), a string
  that is not well-formed Unicode (a lone surrogate, as a value or as a key), or more than 100 levels of
  nesting. These checks run before any endpoint sees the body, so a refused request changes nothing, in
  memory or in the database.
- Timestamps (`ts`) are UTC milliseconds on the wall clock, the default of `serve`; with
  `--clock simulated` they are the engine's simulated time. See "Clock" above. `GET /v1/health` and
  `GET /v1/erp` say which (`"clock"`).
- A client may send a `request-id`-style header; the service does not read it. The only identifier it
  passes on is the model API's own request id in a `model_error`, and only when it is 1 to 80 characters
  of `A-Z a-z 0-9 _ -`, so nothing else from an upstream answer reaches a client.
- At most 64 connections are served at once (`--max-connections`). One more is answered
  `503 too_many_connections` with `Retry-After: 1` and closed, without a thread of its own; under a flood
  the surplus is closed without an answer. A request line and its headers must arrive within 5 seconds in
  total, however slowly they trickle in, and an idle keep-alive connection is closed after the same 5
  seconds; a body then has 30 seconds.
- The server binds `127.0.0.1` by default. On a loopback address it also refuses requests whose `Host`
  header is not a local name, which keeps a web page from reaching it through DNS rebinding. It sends no
  CORS headers.
- There is no TLS and one shared token. Binding another address is possible with `--host`, and prints a
  warning; put a real proxy in front if you do.

### Authentication

Every endpoint except `/v1/health` needs `Authorization: Bearer <token>`, reads included. The token is
compared with `hmac.compare_digest`.

**`--open-reads` exposes every ERP record, IBANs included, the whole audit log and every run to anyone
who can reach the port, without a token.** It exists so that a local page can show the demo. Never use it
with real customer data. The server refuses to start with it unless `--host` is a loopback address, and
prints a warning when it is on.

The token on reads and the engine's read rule guard different things. The engine denies a *model* that
looks up another customer's order or customer record (`order_not_owned`, `customer_mismatch`; contract
section 5). The `GET` endpoints serve an *operator*: the whole audit log, every run and the ERP view,
across all customers. The token is what keeps those from anyone who can reach the port, which is why
`--open-reads` is accepted on loopback only.

### Errors

```json
{"error": {"code": "approval_already_decided", "message": "this approval is no longer pending", "decision": "approve"}}
```

`code` is stable and meant for programs; `message` is for people. Responses never contain a stack trace,
the token or the API key. An unexpected failure answers `500 internal_error` and the details go to the
server's stderr.

| Status | Codes |
| --- | --- |
| 400 | `invalid_json`, `invalid_body`, `non_integer_number`, `unknown_field`, `missing_field`, `invalid_field`, `invalid_parameter`, `invalid_case`, `invalid_faults`, `invalid_event`, `invalid_input`, `invalid_length` (also for two `Content-Length` headers), `incomplete_body`, `bad_request` |
| 401 | `unauthorized` |
| 404 | `not_found`, `run_not_found`, `approval_not_found` |
| 405 | `method_not_allowed` (with an `Allow` header when the path exists; also the answer to a method the server does not know, such as `TRACE`) |
| 409 | `case_exists`, `approval_already_decided`, `approval_stale`, `approval_mismatch`, `run_busy`, `invalid_state` |
| 411 | `length_required` (chunked bodies are not accepted) |
| 413 | `body_too_large` (a body many times over the limit is not read at all: the connection is closed, and the client may see that instead of the answer) |
| 414 | `http_414` (request line too long) |
| 415 | `unsupported_media_type` |
| 421 | `host_not_allowed` |
| 431 | `http_431` (too many headers, or a header line too long) |
| 500 | `internal_error` |
| 502 | `model_error` (the live model could not be asked; carries `model_error`) |
| 409 | `eval_unavailable` (the server was started through `countersign.serve` without a case set) |
| 503 | `model_not_configured` (a live case was submitted, or a live run advanced, on a server without a live model); `too_many_connections` |
| 505 | `http_505` (only HTTP/1.x is served) |

### Concurrency

Requests are served on threads. Every access to the runtime happens under one lock, so operations are
applied one at a time and the audit chain has a single order. A call to the live model is made outside
the lock, so that a slow model does not block other requests; the run it belongs to is marked busy
meanwhile, and a second request that tries to advance it gets `409 run_busy`. A submit or an approval
decision that finds its run busy is not refused: what it committed is returned, with `"advance": "run_busy"`
in the answer instead of further events.

An ERP call, unlike a model call, is made **inside** the lock: the write and the audit entries that
record it are one transaction, and that is worth more here than throughput. The price is that a slow ERP
holds up every other request, reads included (measured by an integrator: `GET /v1/runs` took 3.7 s behind
an ERP call of 2 s). With a real ERP, give the adapter a short timeout of its own and return `timeout`.

## Endpoints

Shapes named *snapshot*, *audit entry*, *pending approval* and *evidence bundle* are the ones in the
engine contract (sections 9, 3.1, 7.6 and 12).

| Method | Path | Token | Purpose |
| --- | --- | --- | --- |
| GET | `/v1/health` | no | Liveness, versions, guards, chain head |
| POST | `/v1/cases` | yes | Submit a case or a request |
| GET | `/v1/runs` | yes | All runs |
| GET | `/v1/runs/{case_id}` | yes | One run with its timeline |
| POST | `/v1/runs/{case_id}/step` | yes | Advance one turn |
| POST | `/v1/runs/{case_id}/advance` | yes | Advance until the run rests |
| GET | `/v1/approvals` | yes | Pending approvals |
| POST | `/v1/approvals/{approval_id}/approve` | yes | Approve a parked action |
| POST | `/v1/approvals/{approval_id}/reject` | yes | Reject it |
| GET | `/v1/erp` | yes | State of the simulated ERP |
| GET | `/v1/erp/faults` | yes | Active faults |
| PUT | `/v1/erp/faults` | yes | Replace the active faults |
| POST | `/v1/erp/events` | yes | Change the ERP out of band |
| POST | `/v1/erp/breaker/reset` | yes | Close the circuit breaker |
| GET | `/v1/audit` | yes | Audit log, paged |
| GET | `/v1/audit/verify` | yes | Verify the stored chain |
| GET | `/v1/evidence` | yes | Evidence bundle |
| POST | `/v1/eval` | yes | Run the evaluation set |

### GET /v1/health

```json
{"status": "ok", "engine_version": "1.5.0", "policy_version": "2026.12.3",
 "guards": {"claim_check": true, "idempotency": true, "policy": true, "retries": true, "approval_recheck": true},
 "entries": 2, "chain_head": "baf058bf...", "durable": true, "clock": "wall", "live_model": null}
```

`live_model` is the model id when the built-in adapter is configured, the `name` of a custom model
("A custom model"), else `null`. `clock` is `wall` or `simulated`.

### POST /v1/cases

```json
{"case": {"id": "T-1042", "request": {"from": "...", "customer_id": "C-1004", "lang": "en", "subject": "...", "body": "..."},
          "turns": [{"tool": "get_order", "args": {"order_id": "ORD-2011"}}]},
 "model": "recorded", "keep_state": true, "faults": [], "run": true}
```

| Field | Default | Meaning |
| --- | --- | --- |
| `case` | required | A case as in contract section 2.1. `id` may be left out; the server then assigns `REQ-000001`, and so on. `expect` and `human` are checked like the rest of the case and then not used: over the API, people decide through the approval endpoints. |
| `model` | `"recorded"` | `"recorded"` replays `case.turns`. `"live"` asks the server's live model for every turn, whichever model that is; `case.turns` must then be absent or empty. `"claude"` means the same as `"live"`. |
| `keep_state` | `true` | `true` runs the case against the ERP as it is. `false` resets the ERP to its seed first, as the evaluation does. Note the default differs from the engine's `startCase`, where it is `false`: a service does not forget its books between requests. |
| `faults` | the case's `faults` | Faults active while this case runs. Starting a case always replaces the active faults (contract 7.1). |
| `run` | `true` | Advance the run until it rests. With `false` the case is only registered and checked at intake. |

A case is checked completely before anything is created or logged (contract 2.1). It may carry only the
documented fields: `id`, `category`, `title`, `request` (`from`, `customer_id`, `lang`, `subject`, `body`),
`faults` (`type`, `count`, `tool`), `turns` (`tool`, `args`, `thought`), `human` (`decision`, `approver`,
`note`, `before`) and `expect`; anything else answers `400 unknown_field`. The limits of
`policy.case_limits` apply: at most 40 turns, 8 faults with a `count` of at most 1000, 8 scripted
decisions with 8 events each, and 32 levels of nesting (`400 invalid_case`; a bad `faults` list, here or
in the case, answers `400 invalid_faults`).

Answers `201` with `{"run": snapshot, "live": bool, "events": [audit entries of this case written by the call]}`.
A `201` always means the case exists. If the first advance then fails for a reason of the server's own,
the answer carries `"advance": "failed"` next to the run as it stands, and the run can be advanced again.
If the live model could not be asked, the case is still created and the answer also carries
`"model_error": {"code", "status", "request_id", "message"}`; the run stays `running` and can be advanced later.

A case id that already has a run answers `409 case_exists`.

### GET /v1/runs and GET /v1/runs/{case_id}

`{"runs": [snapshot, ...]}` in the order the cases were first started, and
`{"run": snapshot, "live": bool, "timeline": [every audit entry of the case]}`.

### POST /v1/runs/{case_id}/step and .../advance

No body. `step` processes one turn; `advance` continues until the run is no longer `running`. Both
answer `{"done": bool, "run": snapshot, "live": bool, "events": [...]}`. On a run that is not running
they change nothing. For a live run they ask the model; `502 model_error` means the model could not be
asked and the run is unchanged.

### GET /v1/approvals

`{"approvals": [pending approval, ...]}`. A pending approval carries `approval_id`, `case_id`, `index`,
`tool`, `args`, `key`, `reasons` and `requested_ts`.

### POST /v1/approvals/{approval_id}/approve and .../reject

```json
{"approver": "Elena Ruiz (Finance)", "note": "Test certificates attached to the ticket."}
```

Both fields are required and must not be blank (`approver` up to 200 characters, `note` up to 2000).
An optional `"run": false` leaves the run where the decision put it instead of advancing it.

Answers `{"approval_id", "decision", "run": snapshot, "live": bool, "events": [...]}`. An approval is not
an order to execute: the action is evaluated again against the ERP as it is now, and a denial at that
point blocks it (`recheck_denied`).

`404 approval_not_found` for an unknown id. `409 approval_already_decided` when the approval was already
approved, rejected or superseded; the error carries the earlier `decision`, and nothing is executed twice.

`409 approval_stale` when the ERP was reset after the approval was requested (a case submitted with
`"keep_state": false`, see `erp_reset` in the contract). The reset closed the parked run: it is `halted`
with the reason `superseded_by_reset`, it is no longer listed by `GET /v1/approvals`, and its action was
not executed. Submitting the same case id again answers `409 case_exists`; to act on the request, submit
it under a new case id.

`409 approval_mismatch` when the parked action in the database no longer matches the `approval_requested`
entry in the audit log (same `index`, `tool`, `args` and idempotency key). The run document is working
state; the chain is the record. Nothing is executed, and the approval can still be rejected.

A decision that is refused for any reason leaves the approval pending and writes nothing.

### GET /v1/erp

`{"epoch_ms", "clock", "now_ms", "breaker_open", "customers", "orders", "ledger", "receipts"}`. This is the
operator's view: whole records, bank details included.

### GET and PUT /v1/erp/faults

`PUT` body: `{"faults": [{"type": "erp_503", "count": 2, "tool": "issue_refund"}]}`. Types are `erp_503`,
`erp_timeout_after_commit`, `credential_expired` and `malformed_request`; `count` and `tool` are optional.
At most 8 faults, `count` from 1 to 1000; anything else, or an unknown field, is refused before anything
changes. Both answer `{"faults": [{"type", "tool", "count", "remaining"}]}`. The change is logged (`faults_set`).

These faults apply to runs that are already in flight. To run a new case under faults, pass `faults` to
`POST /v1/cases`, because starting a case replaces the list.

### POST /v1/erp/events

Something changed the ERP without going through the runtime. One of:

```json
{"event": {"op": "set_order_status", "order_id": "ORD-2011", "status": "shipped"}}
{"event": {"op": "external_refund", "order_id": "ORD-2011", "amount_cents": 200000}}
{"event": {"op": "set_contact_verified", "customer_id": "C-1001", "email": "almacen@ferreteria-olmedo.example", "verified": true}}
```

Optional `"case_id"` attaches the audit entry to a run. Answers `{"events": [the erp_external_change entry]}`.
The API accepts only the four order statuses the policy knows and amounts from 1 to 10^12 cents; an
order's refunded total may not pass 10^12 either. A refused event changes nothing (`400 invalid_event`).

### POST /v1/erp/breaker/reset

Closes the breaker that a rejected credential opened. Logged as `circuit_closed`.

### GET /v1/audit

Query: `after` (default 0), `limit` (1 to 500, default 100), `case_id` (optional).
Answers `{"entries": [...], "next_after": seq or null, "total": n, "chain_head": "..."}` with the entries
whose `seq` is greater than `after`. Pass `next_after` as the next `after`; `null` means the end was reached.

### GET /v1/audit/verify

Recomputes the chain and compares it with the stored head. With a database it reads the log from disk,
not from memory. Answers the result of `verifyChain` plus `"source": "database" | "memory"`:

```json
{"source": "database", "ok": true, "broken_seq": null, "reason": null, "head": "...", "length": 42}
```

### GET /v1/evidence

The evidence bundle of contract section 12. Save it and check it with `python -m countersign verify`.

### POST /v1/eval

Runs the whole evaluation set on a fresh in-memory runtime and answers the report of contract 9.2
(`passed`, `failed`, `by_category`, `results`, `chain_head`, ...). The service's own state is not touched.
Optional body `{"options": {"claimCheck": false}}` switches guards off to show what each one prevents.
The evaluation always runs on the simulated ERP and the simulated clock, whatever the service runs on.

## Durability

With `--db`, the runtime keeps everything it needs in one SQLite file:

| Table | Content |
| --- | --- |
| `audit` | One row per audit entry, with its `prev` and `hash` |
| `runs` | Every run as a JSON document |
| `approvals` | Every approval with its status, approver and note |
| `receipts` | The runtime's receipts by idempotency key |
| `model_sessions` | Conversations of live runs |
| `meta` | Chain head, ERP state and counters, and a fingerprint: engine version, guards, policy, clock mode, and either the ERP seed (simulated ERP) or the fact that the ERP is an adapter. The start of the clock is part of it only on the simulated clock |

Each runtime operation is written in one transaction: the audit entries and the state change they record
are committed together, or the operation is undone in memory and nothing is written. After a restart:

- a case parked `awaiting_approval` can be approved or rejected and continues;
- idempotency keys are still known, so a repeated write returns the stored receipt;
- the chain continues from the stored head. Each start on a stored chain appends one `runtime_resumed`
  entry (`engine_version, policy_version, entries, chain_head` of the log it found, and `running_runs`), so restarts are
  visible in the audit log and the head after a restart differs from the head before it. There is no
  second `runtime_started`.

At startup the stored chain is verified against the stored head. A database whose log was altered or
truncated is refused, and so is one whose rows cannot be read, or one written with another configuration.
The refusal says which part differs, for example
`the database was written by a runtime that differs in: engine version (1.4.0 there, 1.5.0 here), policy`
or `... differs in: clock mode (wall there, simulated here)`. Engine 1.5.0 and policy `2026.12.3` change
the fingerprint, so a database written by an earlier version is refused: start a new file. The same holds
after any edit of `policy.json` ("Changing the policy").

**One process per database.** The server holds an operating-system lock on `<db>.lock` for as long as it
runs, and a second server started on the same file exits with `... is in use by another Countersign
process`. The system releases the lock when the process ends, however it ends; the empty lock file stays
and is harmless.

### Recovery after a hard stop

A process that is killed between two steps leaves runs with status `running`. Nothing is half-written:
each step was one transaction. At the next start:

- the `runtime_resumed` entry lists them in `running_runs`;
- a run with recorded turns is continued to its end at once. Its turns are in the database and replay
  deterministically, and a write that had already reached the ERP is answered from the stored receipt by
  its idempotency key. The server prints `finished after an interrupted run: <ids>`;
- a live run is not continued, because that means calling the model. It stays `running`, the server
  prints `live runs waiting for POST /v1/runs/<id>/advance: <ids>`, and it goes on when you advance it.
  A proposal that was stored but not yet processed is processed without asking the model again.

`GET /v1/runs` shows which runs are still `running` at any time.

### Limits worth knowing

The log is also held in memory, so memory grows with it. The stored head lives in the same file as the
log, so someone who can rewrite the whole file can rewrite both; keep a copy of the head elsewhere
(`verify --expect-head`) if that matters.

## Python API

Everything the CLI and the server do is available in process. `countersign` exports `Runtime`, `Store`,
`serve`, `run_live_case`, `ErpAdapter`, `ErpResult`, `Model`, `Proposal`, `evaluate_action`,
`validate_args`, `idempotency_key`, `compare_outcome`, `verify_chain`, `verify_evidence`,
`verify_evidence_text`, `MAX_EVIDENCE_BYTES`, `canonical_json`, `hash_entry`, `sha256_hex`,
`ENGINE_VERSION` and `GENESIS_HASH`; `countersign.__main__.load_data(directory)` reads
`(policy, erp, case_set)` from a data directory and raises `ValueError` for a file of the wrong shape.

```python
from pathlib import Path
from countersign import Runtime, Store
from countersign.__main__ import load_data

policy, erp, case_set = load_data(Path("../data"))
runtime = Runtime(policy, erp)                       # simulated ERP, simulated clock, in memory
run = runtime.run_case(case_set["cases"][0])         # a snapshot: status, writes, reason_codes, receipts, ...
```

`Runtime(policy, erp, options=None, store=None, adapter=None, clock="simulated", wall_time=time.time)`:

| Call | Does |
| --- | --- |
| `run_case(case, keep_state=False, faults=None, human=None)` | Runs a case to rest and returns its snapshot. `human` is a list of scripted decisions; when they run out the case stays `awaiting_approval` |
| `start_case(case, keep_state=False, faults=None, live=False)` then `step(case_id)` | The same one turn at a time; `step` returns `{done, run, events}` |
| `approve(case_id, approver, note="")`, `reject(...)` | Decide the parked action of a run; `{done, run, events}`. `approve` executes it after the recheck and leaves the rest of the turns to `step` |
| `pending_approvals()`, `approval(approval_id)` | What is parked; `{case_id, status}` of one approval |
| `get_run(case_id)`, `get_runs()`, `get_audit_log()`, `chain_head()`, `export_evidence()` | Reading |
| `get_erp()`, `set_faults(list)`, `apply_erp_event(event)`, `reset_erp()`, `reset_breaker()` | The ERP side; faults, events and the reset of the books need the simulated ERP |
| `run_suite(case_set)` | The evaluation report. Refused (`InvalidState`) unless the ERP is the simulated one: an evaluation set resets books and sends writes, and nothing of it must reach a real system |
| `resume_interrupted()` | After a restart on a database: finishes the recorded runs a stopped process left in flight (see "Recovery") |

Errors are `countersign.runtime.InvalidInput` (the input is wrong; also a `ValueError`), `InvalidState`,
`UnknownCase`, `StoreMismatch` and `StoreCorrupt`, all subclasses of `CountersignError`. Note the defaults:
in process `keep_state` is `False`, as in the reference engine, and each case then starts from the seed;
over HTTP it is `True`. A `Runtime` is not thread-safe: call it from one thread, or under one lock as the
server does. With a `Store`, every public call is one transaction; without one, a call that raises
half-way leaves what it had done, as the reference does.

### A real ERP

`Runtime(policy, None, adapter=MyErp(), clock="wall")` takes any object with the two methods of
`ErpAdapter` (`service/countersign/erp.py`); without an adapter the runtime builds the simulator. With an
adapter on the wall clock no seed is needed and `erp` may be `None`. Everything the runtime and the policy
need from the ERP goes through these calls:

```python
from countersign import ErpResult, Runtime, Store, serve

class MyErp:
    def view(self) -> dict: ...                                              # {customers, orders, ledger}
    def request(self, case_id, tool, spec, args, key, now_ms) -> ErpResult: ...
    def backoff(self, ms: int) -> None: ...                                  # optional

runtime = Runtime(policy, None, store=Store("state.db"), adapter=MyErp(), clock="wall")
serve(runtime, model=None, port=8787)
```

**`view()`** returns `{customers, orders, ledger}` in the shapes of `data/erp.json`. This is all the
policy reads: `customers[].id` and `contacts[].{email, verified}` for ownership and verification;
`orders[].{id, customer_id, status, paid_cents, refunded_cents, credited_cents}` for ownership, status and
the refundable amount; `ledger[].{ts, customer_id, amount_cents}` for the daily total. It is called once
for every model turn, once more for a write turn (the decision itself), once for the recheck after an
approval and once per `GET /v1/erp`: a case of three turns with one write calls it four times. It must be
current, so make it cheap, or cache with care: a stale view decides on stale facts.

**`request(case_id, tool, spec, args, key, now_ms)`** performs one read or write and returns an
`ErpResult(outcome, receipt=None, replayed=False, applied=None, record=None)`:

- `outcome` is one of `ok`, `timeout`, `error_503` (any temporary failure), `error_401` (credential
  refused: the runtime opens the breaker and stops everything), `error_404` (no such record).
  `timeout` and `error_503` are retried with the same key, up to `retry.max_attempts`.
- A read that is `ok` carries `record`, a dict. It is given to the model (bank details masked) and
  never logged.
- A write that is `ok` carries `receipt`, a dict with exactly these fields:
  `receipt_id` (non-empty string), `key` (the key that was sent), `case_id`, `tool`, `target` (the order
  or customer id), `amount_cents` (integer, or `null` for a write without money) and `ts` (integer
  milliseconds). **Integers only**: `1850.0` is refused.
- `replayed=True` when the ERP had seen the key and returns the stored receipt.
- `applied` is `{tool, target, amount_cents}` when the client *knows* a write was committed although the
  answer was lost. A real client rarely does: leave it `None`. A run's `writes` then lists the actions it
  holds a receipt for, each once.

**Never raise; say what happened.** Whatever goes wrong inside the client must come back as one of the
outcomes above. If `request` raises anyway, or returns something that is not of this shape (a receipt
with a missing field, a float, another request's key or amount, no `record` for a read), the runtime
treats the outcome as unknown: the `erp_call` entry gets outcome `invalid_response` and no receipt, an
alert is raised, the run is escalated with reason `erp_response_invalid`, and **nothing is retried**,
because a second attempt is only safe when the first is understood. The run is never left `running` and
the server never answers 500 for it.

**The ERP must honour the idempotency key.** Every write carries `key`; an ERP that has seen it must
return the stored receipt and change nothing. This is the one guarantee the runtime cannot make by
itself: an ERP that ignores the key and loses an answer after committing will apply the retry as a
second write, and the runtime cannot detect it. Reproduced with such an adapter: 240,000 cents refunded
on an order where the run shows one write of 120,000, the run resolves and the chain verifies. If your
ERP has no idempotency support, the adapter has to provide it (a table of keys and receipts written in
the ERP's own transaction) or return `error_503` only when it knows nothing was written.

**Clock.** On the wall clock `now_ms` is the runtime's UTC time in milliseconds, for information: the
receipt's `ts` and the ledger's `ts` are the ERP's own booking times, also UTC milliseconds. The daily cap
sums the ledger rows of the customer whose `ts` falls in the current UTC day, so an ERP clock that is
minutes off moves refunds across midnight by those minutes. The runtime never sleeps. A timeout is the
adapter's: bound your own network calls and return `timeout`. Between attempts the runtime calls
`backoff(ms)` with the policy's figure (1, 4, 16 s) if the adapter defines it; sleep there, or return at
once if the ERP is rate-limited elsewhere. Remember that the HTTP server waits with you ("Concurrency").

**Threads.** Over HTTP the adapter is called by one request thread at a time, under the server's lock,
but not always the same thread: do not tie a connection to the thread that created it.

A plain adapter is not a simulator, and the difference is explicit: faults and out-of-band events are
refused (`InvalidInput`, `InvalidState`), `run_suite` is refused before anything is sent, a reset
restores only the runtime's own breaker and receipt store (and the simulated clock, if that is in use),
the ERP state is not stored in the database or rolled back, and `get_erp()` lists no receipts. Submit
cases with `keep_state: true` (the API default). A crash between the ERP call and the commit is covered
by the idempotency key: the run is resumed, the write is sent again with the same key, and the ERP
replays the receipt. A database written with an adapter cannot be opened without one, and the refusal
says so (`differs in: ERP kind (simulator or adapter) (adapter there, simulator here)`).

**Serving it.** `countersign.serve(runtime, *, model=None, token=None, host="127.0.0.1", port=8787,
erp_seed=None, case_set=None, open_reads=False, max_body=..., max_turns=..., max_connections=...)` is what
`python -m countersign serve` itself runs, with your runtime in place of the default one. It keeps the
token rules (from the `token` argument, else `COUNTERSIGN_TOKEN`, else generated and printed once; a
token given by the caller is not printed), the loopback and `Host` checks, the connection limits, and it
calls `resume_interrupted()` when the runtime has a store. `erp_seed` and `case_set` are only used by
`POST /v1/eval`, which answers `409 eval_unavailable` without them. It blocks until interrupted and raises
`ValueError` for a token or an address that cannot be used.

This seam is tested with adapters that record, lose answers and return malformed ones
(`service/tests/test_runtime.py`, `AdapterResponses`), not against a real ERP.

### A custom model

A model is any object with a `name` and one method:

```python
from countersign import Proposal, run_live_case

class MyModel:
    name = "my-model"

    def next_turn(self, case_id: str, request: dict, turn_index: int, feedback: dict | None) -> Proposal | None:
        ...   # Proposal(tool, args) for this turn, or None when there is nothing more to propose

run = run_live_case(runtime, MyModel(), {"id": "T-1", "request": request})   # like run_case, turns from the model
serve(runtime, model=MyModel())                                              # or over HTTP: POST /v1/cases with "model": "live"
```

`request` is the case's request (`from`, `customer_id`, `lang`, `subject`, `body`); `turn_index` starts at
0. `feedback` is the runtime's answer to the previous proposal (after an approval: the outcome of the
approved action), `None` before the first, and otherwise one of:

| `feedback` | Meaning |
| --- | --- |
| `{"outcome": "ok", "record": {...}}` | A read. The record is the ERP's, with `iban` reduced to `****` and its last four characters |
| `{"outcome": "executed", "receipt": {receipt_id, case_id, tool, target, amount_cents, ts}}` | A write that ran. The idempotency key is not included. `"replayed": true` is added when the same action had already run |
| `{"outcome": "denied", "reasons": [...]}` | Policy refused it. The reasons are the policy's codes, except that a record that does not exist or is not the sender's is always exactly `["record_unavailable"]` |
| `{"outcome": "rejected", "stage": "tool"\|"schema", "reasons": [...], "errors": [{field, rule}]}` | Not a known tool, or arguments that fail the schema |

A proposal the runtime cannot record (a tool name that is not text, arguments that are not canonical
JSON) is logged as the tool `invalid_tool_call` and rejected; the run goes on. Raise
`countersign.models.ModelError(code, message)` when the model cannot be asked: the run stays `running`,
nothing is logged, and it can be advanced again. The driver stops at `max_turns` (12 by default, 40 at
most) and closes the run as contract 7.8 says. `GET /v1/health` shows the model's `name` as `live_model`.
The model is called outside the server's lock; make `next_turn` safe to call again for the same
`turn_index` after a restart (the built-in adapter keeps its conversation in the store for that).

## What the model and the customer are told

The audit log is for operators and keeps the precise reason for every decision. A model, and through it
a customer, gets less:

- **One code for "not found or not yours".** When the target of an action does not exist or belongs to
  another customer, the engine stops at that fact (contract section 5): it evaluates no further rule,
  so the log holds `order_not_owned`, `customer_mismatch`, `order_not_found`, `customer_not_found` or
  `erp_not_found` and nothing else for that action. The model is told `record_unavailable` in every one
  of those cases, for reads and writes alike. Before 1.4.0 the other reasons were evaluated too, and a
  sender could learn another customer's order amount by asking for refunds of different sizes.
- **No idempotency key** in the receipt a model sees.
- **No full IBAN.** No tool takes the stored IBAN as input (`update_bank_details` takes the *new* one),
  so `get_customer` shows the model `****` and the last four characters: enough to tell a customer which
  account is on file. The operator's `GET /v1/erp` shows records whole.
- The replies the runtime writes itself (refusal, holding) are fixed texts from `policy.json` and name
  no reason. What a model writes in a reply's free text is not inspected beyond its declared `claims`.

## Tiers, and what runs without a person

A refund or credit note up to `limits.auto_max_cents` (50 EUR) runs at once. Up to
`limits.notify_max_cents` (500 EUR) it **also runs at once**, and a notification is raised afterwards:
"notify" means a person is told, not asked. Only above that, or on a repeat refund, or once the customer's
total for the UTC day would pass `limits.daily_cap_cents` (1,000 EUR), is the action parked for approval.
So a customer's full daily cap can be paid out in notify-tier refunds before anything waits for a person.
That is a decision for whoever operates the system: set `notify_max_cents` and `daily_cap_cents` to what
you are prepared to see leave without a signature, or set `notify_max_cents` equal to `auto_max_cents` to
have everything above the auto limit parked.

## Changing the policy

`data/policy.json` is read at startup; `data/policy.js` is the same document for the browser and is
generated.

| Change | What it takes |
| --- | --- |
| Limits (`limits`), retry and timing figures, `case_limits`, reply texts, intake pattern, the tier and reason of a status in `status_rules` | Data only |
| A tool's `args` schema or its `description` (the text a live model is given) | Data only |
| A new **read** tool with `target` `order_id` or `customer_id` | Data only: the read rule and the ERP lookup are generic |
| A new **write** tool | Code in both engines: its rules in `evaluateAction` / `evaluate_action`, its ERP operation in the simulator or your adapter, its name in `WRITE_TOOLS`, tests on both sides, and the contract. A write tool that exists only in `policy.json` is refused at startup by name |
| A new rule for an existing tool (a new condition, a new reason code) | Code in both engines, and section 5 of the contract |

Steps: edit `policy.json` and raise its `version`; run `python scripts/build_data.py` (it regenerates the
`.js` wrappers; `--check` writes nothing); run `python -m countersign eval` and open `test.html`.

The expected outcomes of the 212 cases **assume the shipped policy**. After an edit, cases that depended
on the old figure fail, and that alone does not mean the engine is wrong. Both tools say so in one line:
`cases.json` records the policy it was written for (`written_for_policy`), and `eval` and
`build_data.py` print a note when `policy.json` is no longer that one. Review the failing cases against
the new rule, change their expectations in `scripts/build_data.py`, update `WRITTEN_FOR_POLICY` there and
the conformance vectors (contract section 14), which change with any policy edit.

An existing database belongs to the policy it was written with and is refused under another
(`... differs in: policy`), because approvals parked under the old rules and receipts issued under them
must not be silently reinterpreted. Decide the parked approvals before the change (reject what should not
run, approve the rest), keep the old file with its evidence export as the record, and start a new
database under the new policy.

## Live model

`POST /v1/cases` with `"model": "live"` (or `"claude"`) and `run-case --model claude` let a live Claude
model propose the turns. The tool definitions it is given come from `data/policy.json`: names, argument
schemas and each tool's `description`. The loop is:

1. The model receives the request and the tools from `data/policy.json` as tool definitions.
2. It answers with one tool call. That call is a proposal. The runtime logs it as a `model_turn` and
   handles it exactly like a recorded turn: schema, policy tier, approval, idempotency, claim check.
3. The outcome goes back to the model as a `tool_result`: the record for a read, the receipt for an
   executed write, the reasons for a refusal, with the limits of "What the model and the customer are
   told".
4. The run ends with `send_reply` or `escalate_to_human`, when the model stops proposing, or at the turn
   cap (`--max-turns`, default 12). A run that ends without a reply is closed by the runtime as in
   contract 7.8: a refusal if everything was blocked, otherwise an escalation to a person.

The system prompt describes the job and says that the runtime decides. It is not the enforcement: every
rule is applied by the runtime to whatever the model returns.

What is never executed: text without a tool call, a turn that stopped for another reason than `tool_use`
(`max_tokens`, `refusal`, `pause_turn`), a second tool call in the same turn, a call to a tool the policy
does not define, and arguments that do not pass the schema. Arguments that cannot be written as canonical
JSON, such as `12.5`, a lone surrogate or nesting beyond 32 levels, are recorded as
`{"unrepresentable_input": "<the JSON text, at most 2000 characters>"}`, which the schema then rejects, so
the audit log still shows what the model sent. A tool name that cannot be written is recorded as the
tool `invalid_tool_call`, which no policy defines. In every such case the run goes on: the model gets
the refusal as its `tool_result`, and nothing the model can send leaves a run stuck.

Request details: `POST {base}/v1/messages` with `x-api-key`, `anthropic-version: 2026-10-21`,
`tool_choice: {"type": "auto", "disable_parallel_tool_use": true}`, `output_config.effort: "medium"`
(sent only to model ids known to accept it), `max_tokens: 16000`, no sampling parameters, thinking left to the model's default. The assistant content is
sent back verbatim on the next request. By default the request opts into the server-side refusal fallback
(`fallbacks: "default"` with the `server-side-fallback-2026-07-01` beta header), so a request declined by
a safety classifier is rerun on a fallback model; this too is sent only to model ids known to accept it.
Set `COUNTERSIGN_MODEL_FALLBACK=0` to leave it out.

Failures: 429, 5xx (529 included) and connection errors are retried up to three times, waiting for the
`retry-after` header when present (capped at 60 seconds) and otherwise 0.5, 1 and 2 seconds. Other errors are
not retried. A request that was sent and got no usable answer is not retried either, because it may be
running and asking again could pay for it twice: code `timeout` when no answer came in time,
`connection_reset` when the connection was closed first, `bad_response` when what came back is not an
HTTP response or not a message. Redirects are not followed. The request timeout is 120 seconds. When the model cannot be asked,
the run stays `running` and nothing is logged; advance it again later.

The API key is read from `ANTHROPIC_API_KEY`, sent in the request header, and written nowhere: not to the
database, the audit log, error messages or the terminal. Nothing an upstream error says is passed on: a
`model_error` carries the HTTP status, the error type when it is a plain identifier, the request id when
it looks like one, and a fixed sentence such as `the model API answered 401 (authentication_error)`.

**Tested against a stub, not against the live API.** The machine this was built on has no API key. The test
suite runs the adapter against a local HTTP server that answers in the documented Messages API shape
(tool calls, `end_turn`, error bodies, a 429 followed by a success). That covers the request the adapter
builds, the tool-use loop, error handling and resuming after an approval. It does not show that the live
API accepts the request as built, in particular the tool schemas, the fallback beta and
`disable_parallel_tool_use` on the default model, nor how a real model behaves with the prompt.

One limit of the engine applies with more weight here: with a live model the record read is returned to
the model. Reads are limited to the sender's own records (contract section 5), but what the model writes
in a reply's free text is not inspected beyond its declared `claims`.
