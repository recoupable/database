# MCP code run receipts

[Database #144](https://github.com/recoupable/database/issues/144) and
[API #1308](https://github.com/recoupable/api/issues/1308) share this pilot contract.
[The migration](../supabase/migrations/20261229053000_mcp_code_runs.sql)
depends on the existing [Context release case](../supabase/migrations/20261008160000_context_release_cases.sql)
functions. The only effect is a `needs_changes` metadata review. The domain
review and step commit in the same PostgreSQL transaction. No outbox, provider
call, approval, scheduled job or additional application credential is involved.

## API contract

The authenticated API must resolve the account and workspace, revalidate the
current grant, audience and operation access, and derive the same binding for
every retry and status request. Use a digest of stable grant, client and audience
identity across token refreshes. Keep that binding separate from the digest of
the exact admitted program and its versioned inputs. The database cannot
authenticate a connection from a caller-supplied digest. Never accept authority,
a lease or these digests from guest code.

All four public RPCs take `p_actor uuid`, `p_owner uuid` and `p_binding text`
first and return JSONB. The binding, program digest and evidence fingerprint
are each 64 lowercase hex characters. Keys are case-sensitive and match
`^[A-Za-z0-9._:-]{1,128}$`. Only the trusted service role can call these RPCs.
It has no direct grants on the two ledger tables or the internal helpers.

| RPC | Remaining named arguments | Behavior |
| --- | --- | --- |
| `admit_mcp_code_run` | `p_request_key text, p_digest text` | First admission returns the run plus one random UUID lease. Only that response authorizes execution. Identical submissions recover the scoped run without a lease. |
| `read_mcp_code_run` | `p_run_id uuid, p_request_key text` | Pass exactly one locator and an explicit null for the other. Status never dispatches a step. |
| `review_mcp_code_release_case` | `p_run_id uuid, p_lease uuid, p_step_key text, p_request uuid, p_fingerprint text, p_note text` | Return one saved step. Supply the same normalized note as direct Context, trimmed by the API, defaulting to the empty string, at most 2,000 characters. |
| `finish_mcp_code_run` | `p_run_id uuid, p_lease uuid, p_state text` | Finish as `completed`, `failed` or `unknown` and return the scoped run. A terminal run cannot be reopened. |

A run has `runId`, `state` and ordered `steps`. Each saved step has UUID
`stepId`, `state` equal to `saved`, UUID `receiptRef` and UUID `readbackRef`.
Use `read_context_release_case_review(p_actor, p_owner, p_review)` with
`readbackRef` as `p_review` for independent verification. The existing Context
review stores the selected request, metadata, account, policy, decision and
note. Its owner-scoped retry key is `mcp-code:<receiptRef>`. The ledger stores
identifiers and digests, without another copy of the note, program or snapshot.

Admission is unique per account, owner, binding and request key. A step is unique
per run and step key. Its digest also includes the exact request, fingerprint,
decision, note and operation version. The run lock serializes review and finish.
Reads recheck membership and reopen each saved review through Context. If a
review becomes unavailable the run projection fails closed. A superseded but
accessible historical review remains readable with the domain's stale flag.

| SQLSTATE | Meaning |
| --- | --- |
| `22023` | Invalid input or locator, incomplete evidence or ninth step |
| `23505` | Key reused for different content or conflicting terminal transition |
| `42501` | Access denied, missing scoped record, invalid lease or unavailable receipt |
| `40001` | Stale evidence, expired lease or action on a closed run |

## Recovery and rollout

The lease is valid for five minutes. Only its hash is stored. After interruption,
read the run by its original key or ID. An unfinished run becomes `unknown` on
the next lookup after expiry. Expiry or a lost response never produces a new
lease. A failed or unknown program can still have committed steps. Reopen each
reference independently before reconciling. Never retry with a new key just
because the response was lost.

Bounded inputs and the eight-step limit cap each record. The pilot has no
time-based deletion or permission to purge. Keep the ledger and domain receipts
together for the full recovery period. Before live rollout the product and
privacy owners must set a retry horizon and retention and purge policy. Deleting
a key while an old request can still arrive permits a duplicate admission.

Apply through the approved database release process before enabling the API.
For rollback stop new admissions and effects at the API, keep authorized reads
available, and retain both tables and all Context history. This migration
does not change existing Context RPCs or grant access to another operation.

## Disposable verification

With one PostgreSQL installation's `initdb`, `pg_ctl` and `psql` on PATH, run
from the database repository root.

```sh
python3 -B -m unittest discover -s tests -p 'test_mcp_code_runs.py' -v
```

The [fixture](mcp_code_fixture.py) starts a fresh Unix-socket-only cluster,
applies the release case runner's minimal legacy bootstrap and real Context
prerequisites, and seeds two synthetic workspaces sharing one release. Tests
exercise the four RPCs as `service_role`, including blocked concurrent sessions,
account and binding isolation, denial, lost responses, a database restart,
migration replay with saved receipts, and an injected failure after the domain
insert. This is a targeted migration path. It does not replay unrelated history.

For a local API integration test, spawn `python3 -B tests/mcp_code_fixture.py`
with piped stdin and stdout. Read one JSON line with `psql` (an argument array),
`connection` (private Unix socket, port, database and user), `actor`, `owner`,
`request`, `fingerprint`, a second case in the same workspace
(`second_request`, `second_fingerprint`), another workspace
(`other_owner`, `other_request`, `other_fingerprint`), `coworker` and
`outside_actor`. Use only this socket and clear inherited PostgreSQL connection
overrides in the child. Execute `SET ROLE service_role` in each RPC session.
Close the fixture's stdin and wait for its exit in a cleanup block.
