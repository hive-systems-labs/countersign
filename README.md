# Countersign

**The model proposes. The runtime decides.**

A guarded runtime for a back-office agent, shown as a demo you are invited to break. A model proposes actions on an ERP for a fictional wholesaler: refunds, credit notes, cancellations, address and bank-detail changes, replies to customers. The runtime decides what actually happens, and writes every step to an audit log that can be verified.

[Try the interactive demo](https://hive-systems-labs.github.io/countersign/) · [Architecture](docs/architecture.md) · [API](docs/api.md) · [Engine contract](docs/engine-contract.md) · [Guía en español](docs/portfolio-es.md)

![Countersign desk: a reply that claims a refund nobody issued is blocked by the claim check](docs/screenshot.png)

## The problem it solves

Three failures this project is built against: the demo only worked on the happy path; something failed and nobody noticed; the agent said it had done something it had not.

Countersign shows the opposite on purpose. The model has no access to the ERP. It can only propose, and a separate program checks each proposal against written rules, executes it safely or hands it to a person, and keeps the evidence. The demo lets you inject the failures yourself and switch each guard off to see what it was preventing.

Useful as a reference for agent projects that write to business systems: order desks, finance back offices, support teams with refund powers.

## Try to break it in five steps

Open the [demo](https://hive-systems-labs.github.io/countersign/). The **Desk** tab shows an inbox of cases and a guide with the same five steps.

1. Click **Open the phantom claim**, then **Run to the end**. The order is cancelled for real, but the model's reply also promises a refund nobody issued. The reply is blocked, the customer gets a holding reply that claims nothing, and a person is told.
2. Click **Set up the lost answer**, then **Run to the end**. The ERP applies a refund and the answer is lost. The retry carries the same idempotency key and gets the same receipt back. Click **Open the full ERP state**: one refund, one receipt.
3. Click **Open the parked refund**. On the **Approvals** tab a refund is waiting for a person. Click the outside change ("Finance refunds ... by hand"), enter your name under **Approver name** and click **Approve**. The runtime checks the action again against the ERP as it is now, and refuses it.
4. Click **Open the scorecard**, then **Run the evaluation set**. Switch **Claim check** off and click **Re-run with these guards**. The page lists the cases that now fail and what would have gone wrong.
5. Click **Open the audit log**, then **Verify chain**. Click **Tamper with an entry** and verification fails at that entry. **Export evidence** downloads the log as a file you can verify elsewhere.

On any case, the **Break it** panel has four fault switches: **Order system unavailable**, **Answer lost after the write**, **Login rejected** and **Unreadable message**. Set them and click **Re-run this case with these faults**. The inbox lists a short curated set by default; **All** shows every case in the evaluation set.

If you doubt that the outcomes are computed and not scripted, use **Change the model's proposal** on the Desk: on a case with a refund or credit note, enter another amount and click **Re-run with this amount**. The case runs again with your figure, marked "edited by you", and the policy decides on the new amount. The scorecard always uses the recorded cases.

**The hosted demo has no live model.** Each case replays recorded model turns, including bad ones. The guards are not recorded: the policy, the retries, the idempotent writes, the claim check and the audit chain run for real in your browser. The customers, orders and bank accounts are invented. Nothing is uploaded. The repository also contains a Python service that implements the same contract with a database, an HTTP API and an optional live model adapter, described below.

## What the runtime guarantees

| Guard | What it stops | Where to see it in the demo | Guard switch that proves it |
| --- | --- | --- | --- |
| Tool and schema check | A proposal for a tool that does not exist, or with arguments of the wrong type or range | **All** cases, categories "Unknown tool" and "Invalid arguments" | Always on |
| Read scope | The model looking up an order or customer record that does not belong to the sender. The model is told only that the record is unavailable, the same as for one that does not exist | Curated case RS-03, "Lookup outside the sender's scope" | **Policy** |
| Policy tiers | An action outside the rules: over the limit, on someone else's order, more than was paid, a bank change from an unverified contact. Each action is run, run and notified, parked for approval, or denied | Cases "Operations are told", "Approval needed", "Over-refund denied", "Prompt injection"; rules on the **Policy** tab | **Policy** |
| Idempotent writes | The same write applied twice after a retry or a lost answer | Case "Answer lost after the write, in Spanish"; fault **Answer lost after the write** | **Idempotency** |
| Retries, then escalation | A transient ERP failure dropping the request, or being retried forever | Case "Order system down, with retries"; fault **Order system unavailable** | **Retries** |
| Credential halt | Hammering an ERP that has rejected the credential. No retry: the breaker opens, an alert is raised, the case halts | Case "Login rejected"; fault **Login rejected** | Always on |
| Approval re-check | An approved action executing against a state that changed while it waited | Case "State changes while parked"; **Approvals** tab | **Approval re-check** |
| Claim check | A reply that claims an action with no receipt. It checks the claims the model declares in structured form, not the reply's free text | Case "Phantom claim" | **Claim check** |
| Intake check | A request that cannot be read, or that names no customer and no order, reaching the model | Case "Unreadable message"; fault **Unreadable message** | Always on |
| Hash-chained audit log | An entry being changed, removed, reordered or given an extra field without detection. Entries cut from the end are only detected against a chain head kept elsewhere | **Audit & evidence** tab: **Verify chain**, **Tamper with an entry** | Always on |

The runtime never interprets the wording of a request to decide an action; the only thing it looks for in the text is an order reference at intake. An instruction hidden in an email only matters if the model turns it into a proposal, and proposals are judged by the rules.

## The scorecard

The **Scorecard** tab runs the whole evaluation set in your browser on a fresh runtime. Each case states what must happen: final status, writes applied, reason codes, reply kind, reply language, notifications and, where the case names them, the ERP books after the run. A case passes only if all of them match. Reason codes are compared as an exact set, so a case also fails on a code it did not expect.

Below it are five guard switches. Switch one off, run again, and the scorecard lists which cases break and how. Each guard exists because some case fails without it.

What this proves has a limit. Switching a whole guard off always fails cases. A guard that is only subtly weakened is caught by the test suites more often than by the public case set alone; the measured figures are under "How it was tested".

![Scorecard with the claim check switched off](docs/scorecard.png)

The expected outcomes were written by hand from the rules in the case generator (`scripts/build_data.py`). They were not copied from a run, so the set can disagree with the engine.

## Run the real service

Requires **Python 3.11 or later** and nothing else: no third-party packages, no Node. It has been run on Python 3.14 only so far; the CI workflow is set up to also run 3.11.

```sh
git clone https://github.com/hive-systems-labs/countersign.git
cd countersign/service
python -m countersign eval
```

`eval` runs every case of the evaluation set and exits 1 if any fails. `python -m countersign eval --off claimCheck` runs it with a guard switched off. `python -m countersign run-case SC-02` prints the audit trail of one case.

Start the API with a database:

```sh
export COUNTERSIGN_TOKEN='replace-with-a-long-random-token'
python -m countersign serve --db countersign.db
```

The server listens on `http://127.0.0.1:8787`. Every request except `GET /v1/health` needs the bearer token, reads included. If `COUNTERSIGN_TOKEN` is not set, a token is generated and printed once at startup. In PowerShell, use `$env:COUNTERSIGN_TOKEN = '...'`.

In another terminal, go to `countersign/service` and set the same `COUNTERSIGN_TOKEN`. Then submit a request. This one carries recorded model turns: a refund of 1,200 EUR, then a reply that claims it.

```sh
curl -s -X POST http://127.0.0.1:8787/v1/cases \
  -H "Authorization: Bearer $COUNTERSIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"case": {"id": "T-1042", "request": {"from": "accounts@hartwell-finch.example", "customer_id": "C-1004", "lang": "en", "subject": "Refund for 15 tripods, ORD-2011", "body": "Please refund 1,200 euro for the 15 units that failed testing."}, "turns": [{"tool": "issue_refund", "args": {"order_id": "ORD-2011", "amount_cents": 120000, "reason": "15 tripods failed electrical testing"}}, {"tool": "send_reply", "args": {"text": "1,200.00 EUR has been refunded on ORD-2011.", "claims": [{"tool": "issue_refund", "order_id": "ORD-2011", "amount_cents": 120000}]}}]}}'
```

The refund is over the approval limit, so the run comes back `awaiting_approval` with a pending approval. On a new database its id is `APR-0001`; `GET /v1/approvals` lists it (with the same `Authorization` header). Approve it:

```sh
curl -s -X POST http://127.0.0.1:8787/v1/approvals/APR-0001/approve \
  -H "Authorization: Bearer $COUNTERSIGN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"approver": "Elena Ruiz (Finance)", "note": "Test certificates attached to the ticket."}'
```

The action is evaluated again, executed with a receipt, and the reply passes the claim check: the run ends `resolved`. Then, still in `countersign/service` in that second terminal, check the stored chain and export the evidence:

```sh
curl -s http://127.0.0.1:8787/v1/audit/verify -H "Authorization: Bearer $COUNTERSIGN_TOKEN"
curl -s -o evidence.json http://127.0.0.1:8787/v1/evidence -H "Authorization: Bearer $COUNTERSIGN_TOKEN"
python -m countersign verify evidence.json
```

Stop the server and start it again with the same `--db`: runs, pending approvals, idempotency keys and the chain are still there. A run interrupted by a hard stop is finished at the next start if it has recorded turns; a live-model run waits for an explicit `POST /v1/runs/<id>/advance`. One server per database: a second one started on the same file is refused. A database written by an earlier version is refused too; start a new file. All endpoints are in the [API guide](docs/api.md).

The examples use bash quoting. In Windows PowerShell, plain `curl` is an alias for another command, so call `curl.exe`, and send the body from a file written without a byte order mark. `Set-Content` does that; `>` and `Out-File` add a mark and the server answers `400 invalid_json`. Windows PowerShell 5.1 writes `Set-Content` files in the ANSI code page, so keep the body ASCII, as in these examples. For other characters, `[IO.File]::WriteAllText("$PWD\body.json", '<json>')` writes UTF-8 without a mark.

```powershell
Set-Content body.json '{"approver": "Elena Ruiz (Finance)", "note": "Test certificates attached to the ticket."}'
curl.exe -s -X POST http://127.0.0.1:8787/v1/approvals/APR-0001/approve -H "Authorization: Bearer $env:COUNTERSIGN_TOKEN" -H "Content-Type: application/json" --data-binary "@body.json"
```

The ERP behind the service is a simulator. A real deployment implements the adapter interface in `service/countersign/erp.py` and passes it to `Runtime(policy, erp, adapter=...)` in code. That seam is tested with a recording adapter, not against a real ERP, and the command line and the HTTP server always use the simulator.

## Use a live model

The service can ask a live Claude model for each turn instead of replaying recorded ones. Set an API key before starting:

```sh
export ANTHROPIC_API_KEY='your-key'
cd service
python -m countersign run-case HP-10 --model claude
```

Or start `serve` with the key set and submit a case with `"model": "live"` and no `turns` (`"claude"` is still accepted). `COUNTERSIGN_MODEL` selects the model id. Whatever the model returns is a proposal and goes through the same checks as a recorded turn. The key is read from the environment and is not written to the database, the audit log or the terminal.

**The live adapter has been tested against a local stub server only, never against the live API.** The tests cover the request it builds, the tool-use loop, error handling and resuming after an approval. They do not show that the live API accepts the request as built, or how a real model behaves with the prompt. Details are in the [API guide](docs/api.md#live-model).

To use your own ERP adapter or your own model, start the server from Python with `countersign.serve(runtime, model=...)`. The API guide covers each part: [A real ERP](docs/api.md#a-real-erp), [A custom model](docs/api.md#a-custom-model), [Python API](docs/api.md#python-api).

## Changing the policy

The rules are in `data/policy.json`. Limits, retry figures, reply texts and status rules are data only; a new write tool or a new rule needs code in both engines. After an edit, `python scripts/build_data.py` regenerates the browser data files and `python scripts/build_data.py --check` verifies that they are in sync without writing anything. The steps, and what happens to the expected outcomes and to an existing database, are in [Changing the policy](docs/api.md#changing-the-policy).

## How it works

```mermaid
flowchart TD
  R["Customer request"] --> I{"Intake check"}
  I -->|"unreadable or no reference"| Q["Quarantined, a person is told"]
  I -->|ok| M["Model turn: one proposed tool call"]
  M --> S{"Known tool, valid arguments?"}
  S -->|no| B["Blocked and logged, next turn"]
  S -->|"read or write"| P{"Policy tier"}
  S -->|reply| C{"Claim check"}
  P -->|deny| B
  P -->|"auto or notify"| E["ERP call, writes carry an idempotency key"]
  P -->|approval| H["Parked for a named person"]
  H -->|rejected| F["Fixed refusal reply"]
  H -->|approved| K{"Re-check against the ERP as it is now"}
  K -->|"still allowed"| E
  K -->|"now denied"| B
  E -->|"503 or timeout"| T["Retry with backoff, same key"]
  T --> E
  T -->|"attempts used up"| X["Escalated to a person, holding reply"]
  E -->|"401"| O["Breaker opens, alert, case halted"]
  E -->|ok| N["Result, and a receipt for each write"]
  N --> M
  B --> M
  C -->|"every claim has a receipt"| Y["Reply sent"]
  C -->|"claim without receipt"| X
  I -.-> A[("Hash-chained audit log")]
  S -.-> A
  P -.-> A
  H -.-> A
  E -.-> A
  C -.-> A
```

Every decision and every ERP call writes an entry to the audit log. Each entry stores the hash of the one before it. Two implementations follow the same [contract](docs/engine-contract.md): `engine.js` in the browser and the Python service. Run over the whole evaluation set, they must produce byte-identical audit logs, which is checked by comparing the hash at the end of the chain. The reasons behind the design are in [the architecture notes](docs/architecture.md).

## Verify it

Browser engine and demo, no tools needed:

- Open `test.html` in a browser. The page title becomes `PASS` followed by the number of checks.
- Open `index.html#smoke`. The demo drives itself through its main flows and every tab, and the title becomes `SMOKE PASS`.

Python service and data, from the repository root:

```sh
python scripts/build_data.py --check
python -m unittest discover -s service/tests -v
cd service
python -m countersign eval
```

The first command confirms that the generated data files match the case generator. The last one prints the pass count and the chain head.

Current figures, all in this one place: the evaluation set has 212 cases; `test.html` runs 394 checks; the Python suite has 253 tests; the chain head of the full evaluation starts with `1831e599`, and `test.html` prints the same value under "Conformance vectors".

The CI workflow is set up to run the Python steps on Linux and Windows, run `test.html` and the smoke test in headless Chrome, compare the chain head of the two implementations, and then publish the static demo from the `main` branch. It has not run yet. Publishing needs GitHub Pages enabled in the repository settings with the source set to "GitHub Actions".

## How it was tested

This describes work done on 11 December 2026, before the first release. It is a record of that day, not a standing guarantee.

- **Differential fuzz.** An independent fuzzer generated about 26,600 cases and ran each through both implementations, comparing the audit logs entry by entry. It found divergences only on malformed input shapes. Those shapes are now rejected at load on both sides.
- **Black-box tests of the HTTP service, first round.** Authentication, hostile input, hard kills and races with 50 threads. They found, and led to fixes for, among others, a way to roll the simulated day with junk turns and so get past the daily cap.
- **Second round, same day, five more independent testers.** A regression re-test of every earlier finding; a further differential fuzz of about 18,600 cases; a second security pass, which found no critical or high issue; an integrator who followed only the documentation; a usability and accessibility pass. It led to: the wall clock for the service, denial reasons that no longer reveal anything about records that are not the requester's, validation of the answers an ERP adapter gives, a cap on connections, and a cap on the size of evidence files.
- **Mutation testing.** 2,241 generated faults in the Python engine, 95.9% caught by the tests (49.4% by the evaluation set alone); 97 hand-written faults in `engine.js`, all caught.
- **Independent oracle.** An oracle written from the contract agreed with every expected outcome of the 172 cases the set then had. 40 cases were added afterwards to close the gaps it found.
- The fuzz and probe scripts are not in this repository. The tests that are in it are listed under "Verify it".

Known limits, next to those results:

- `serve` runs on the wall clock by default: the day of the daily cap is the UTC day, and no request moves it. The simulated clock (browser demo, `eval`, `--clock simulated`) advances with requests, so a few hundred maximum-length cases end its day (measured: 458). It is a demonstration clock, not a control. See [Clock](docs/api.md#clock).
- A request body many times over the size limit is not read: the connection is closed, and the client may see that instead of an error answer.
- Without `--db` the service runs in memory and has no rollback. Requests are validated before anything changes, but an operation that fails midway is not undone.
- The live model adapter has been tested against a stub only.

## Deliberate boundaries

- **A demonstration and a starting point.** It is not a certified compliance product and not legal advice. If you work under rules such as the EU AI Act, an audit trail and human approval are useful evidence, but this repository does not make a system compliant.
- **No live model in the hosted demo.** Recorded turns do not adapt to what the runtime did: if one is denied, the next is still replayed as recorded.
- **The live adapter is untested against the live API.** See above.
- **The ERP is simulated.** A real deployment needs its own adapter. The adapter seam is tested with a recording adapter only. An ERP that does not honour the idempotency key can be written twice without the runtime noticing.
- **Notify means told, not asked.** With the shipped policy, refunds up to the notify limit execute without prior approval, up to the customer's daily cap. Set the limits to what you accept leaving without a signature.
- **`--open-reads` is for local demos.** It exposes every ERP record, IBANs included, to anyone who can reach the port. Never use it with real customer data.
- **One lock.** The ERP call is made while holding the service lock, so other requests wait behind a slow ERP. Connections beyond the cap are refused, and a flood beyond the refusal queue is closed without an answer.
- **No migrations.** A database written by an earlier version is refused; start a new file.
- **The claim check covers declared claims.** It matches the structured `claims` list against receipts. What the model writes in a reply's free text is not inspected beyond its declared `claims`.
- **The hash chain proves consistency, not origin.** Someone who can rewrite the whole database can rebuild a consistent chain. Keep a copy of the chain head elsewhere and compare with `verify --expect-head` if that matters. Anchoring is not built in.
- **Sender and approver identity are taken as given.** Matching an email to a customer happens before the engine. The API has one shared token for reads and writes, no user accounts and no TLS, and binds to loopback by default.
- **Time is simulated in the browser engine and the evaluation**, so that runs are reproducible. The Python service serves on the wall clock and does not sleep between retries: real waiting is left to the ERP adapter's `backoff`.
- **One fictional company, one policy, two languages for fixed replies.** The evaluation set measures the runtime against its own rules. It says nothing about the quality of any model.

## Project layout

```text
index.html, app.js, style.css   Demo UI, no build step
engine.js                       Reference engine (browser)
test.html                       Engine tests and conformance vectors
data/                           Policy, ERP seed and evaluation cases (JSON and browser wrappers)
scripts/build_data.py           Case generator and data sync check
service/countersign/            Python service: runtime, policy, store, HTTP API, model adapters
service/tests/                  Unit, conformance, API and adapter tests
docs/                           Engine contract, API, architecture, guide in Spanish
```

Built at [Hive Systems Labs](https://hivesystemslabs.com) by Bryan Frías and Camilo Mariño. [MIT license](LICENSE).
