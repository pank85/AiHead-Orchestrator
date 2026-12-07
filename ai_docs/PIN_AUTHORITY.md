# Pin Authority

Local Linux authority for exact role/worker model pins. It records what an
operator enrolled and approved, and hands that binding back to managed
preflight and controlled dispatch.

**Status: partial.** Core controlled dispatch and managed native preflight are
wired. Managed Herdr controlled launch is **blocked**: the shipped Herdr
Protocol 22 contract exposes no authenticated server/session incarnation, so a
launch identity cannot be proven. No Herdr launch is enabled, the protocol was
not changed, and no gate was bypassed. See [Managed Herdr is blocked](#managed-herdr-is-blocked).

This document describes source interfaces. Nothing here has been provisioned
or verified on a deployed host.

## What authority is not

- A socket JSON response is not live evidence and not a bearer receipt.
- A matching digest is a consistency check, not pin authority.
- An approval record attests that digests were approved; it does not
  authenticate the approver. `aihead worker approval create` prints
  `identity_authenticated: false`.
- Generated manifests, task fields, pin labels, CLI flags copied from a plan,
  and serialized claims never confer a pin exception.
- A reservation is not a launch, and no exactly-once claim is made across an
  ambiguous external effect.

Pin exceptions come only from an enrolled, approved authority decision, or
from a live `OperatorBoundary` held in-process by the trusted CLI entrypoint.

## Principals and host isolation

| Principal | Role |
| --- | --- |
| `aihead-pin-authority` | Non-login service UID that owns and binds both listeners. Rejected as a caller. |
| `aihead-pin-operator` | Human-controlled group allowed on the control socket. |
| `aihead-pin-runtime` | Group for selected runtime users allowed on the runtime socket. |

The two caller groups must be disjoint. Root is not an operator, and sudo to
root is not control. Unix peer credentials authenticate the OS caller, not a
name in an approval record. The service joins the caller groups only to set
socket group ownership; per-request peer UID checks enforce access.

## Paths

| Item | Path |
| --- | --- |
| Reviewed code | `/usr/libexec/aihead-pin-authority/` (root-owned; never an agent-writable checkout) |
| systemd units | `/etc/systemd/system/` |
| Durable state | `/var/lib/aihead-pin-authority/` (`0700`; `ledger.sqlite` `0600`) |
| Runtime directory | `/run/aihead-pin-authority/` (`0711`) |
| Control socket | `/run/aihead-pin-authority/control.sock` (`0660`, operator group) |
| Runtime socket | `/run/aihead-pin-authority/runtime.sock` (`0660`, runtime group) |

The service binds its own listeners. Socket activation is not accepted: with
activation the client's `SO_PEERCRED` would identify systemd/root, not the
authority. A pre-existing endpoint, symlink, wrong owner, or wrong directory
mode fails startup; there is no arbitrary unlink, inherited-listener fallback,
TCP fallback, or root fallback. systemd removes the runtime directory on stop;
durable state survives restarts.

Source templates live in `deploy/pin-authority/`.

## Wire protocol

One UTF-8 JSON object plus newline per AF_UNIX connection, maximum 1 MiB:

```json
{"op": "<operation>", "payload": {...}}
```

The response is one newline-terminated JSON object. Clients must connect to
the fixed, protected endpoint and verify `SO_PEERCRED` on that same connected
socket against the independently provisioned service UID before sending a
request or trusting a response. Path, JSON content, or a worktree setting
cannot select another endpoint or account.

## Operations

Control socket (operator group):

| Operation | Purpose |
| --- | --- |
| `enroll` | Create an immutable enrollment revision from operator-supplied frozen content. |
| `revise_enrollment` | Supersede an enrollment; open attempts are held. |
| `approval_preview` | Show exact task/model/effort and exceptions; return a preview id and display digest. |
| `approval_commit` | Bind the exact preview digest plus manifest, snapshot, and run-policy digests. |
| `revoke` | Revoke an enrollment/approval; attempts are held, never inherited. |
| `query` | Read enrollment/approval state, frozen eligibility, and unresolved attempts. |
| `recovery_status` | List unresolved attempt ids, revisions, states, and backend identities. |
| `confirm_non_launch` | Human assertion for an eligible unresolved attempt with no backend identity. |
| `record_backend_identity` | Record an observed backend identity; conflicts are refused. |

Runtime socket (runtime group):

| Operation | Purpose |
| --- | --- |
| `query_contract` | Read the enrolled comparison, eligibility, and digests. Does not establish evidence. |
| `verify_approved_task` | Read-only check of approval and an exact task binding. Mutates nothing. |
| `verify_reserve` | Same checks, then insert one durable reservation atomically. |
| `observe_backend_identity` | Report the observed backend identity for a reserved attempt. |
| `report_ambiguous` | Hold an attempt whose external effect is uncertain. |

Refused names include `launch`, `spawn`, `exec`, `shell`, `checkout`,
`dispatch`, `start_worker`, `backfill`, `import_legacy`, `grandfather`,
`approve_from_digest`, and `mint_from_claim`. The service does not launch
workers, execute commands, check out Git, or hold provider secrets.

## Enrollment and approval

The operator supplies exact role and worker pins to the trusted control path
from operator-controlled configuration; agent-writable project config is
candidate input only. Enrollment binds:

- the unguessable run id (64 lowercase hex, generated by the authority),
- repository and worktree, backend and host (explicit trimmed string; empty
  only for a non-native backend), profile, and agy mode,
- exact role and worker bindings, pool flags, frozen coder scope, and effort
  evidence,
- a minimal frozen eligibility record captured from the exact original
  selection inputs: available models, ratings, and harnesses, with absent vs
  empty scopes distinguished.

The frozen content also embeds an eligibility digest. The authority computes
the contract digest from the submitted canonical content.

Approval is two-phase: `approval_preview` displays the exact tasks, bindings,
applied effort, and pin exceptions and returns a display digest;
`approval_commit` binds that exact digest plus the manifest, snapshot, and
run-policy digests. A later verification rechecks the committed display.
Revisions supersede rather than mutate: stale pending assignments are
invalidated and approval never transfers to a new revision.

Task binding is the SHA-256 of canonical JSON (sorted keys, compact
separators, UTF-8) for
`{schema: 1, task_id, role, kind, model, applied_effort}`. `applied_effort` is
required and may be null. Worker-list eligibility is derived separately from
effort exceptions: a list pin affects eligibility only and never exempts the
effort ceiling. Only an exact enrolled effort or a catalog-verified fixed
variant can exempt effort.

`frozen_run_reference` payloads carry only `run_id`, `revision`,
`contract_digest`, and `frozen_content_digest`. Payloads claiming
`reference_is_live_evidence`, `wire_payload_is_live_evidence`,
`grants_pin_exception`, `ordinary_cli_is_operator`, or `bearer_receipt` are
rejected. `do_not_call_establish_with_this_payload` is required.

## Reservation and launch correlation

`verify_reserve` inserts one `reserved` row atomically with its acknowledgement.
In the same SQLite transaction it checks other revisions for the exact
run/task: every prior state except `confirmed_non_launch` blocks, including
accepted, legacy `invalidated`, and unknown states. Same-revision attempts with
unknown state or mismatched task digest, approval id, or binding also block.
Supersession and revocation hold attempts as `superseded_hold` and preserve
recorded backend identities.

A controlled launch must carry the authority attempt id through existing
backend correlation, verify the exact backend payload, and record the observed
backend identity. An accepted prior external effect is a conservative block,
not approval of a new binding. Uncertain acceptance is held for operator
intervention; it is never retried or re-picked.

## Recovery

On restart or reboot the authority recovers the same verified binding if it is
ready and unambiguous; there is no routine reapproval or live re-pick. An
accepted backend observation returns `resume_existing` (observation only, no
new attempt). Open, ambiguous, or uncertain rows refuse duplicates.

`recovery_status` lists unresolved attempts. `record_backend_identity` refuses
conflicting identities; for an inactive revision it retains the identity and
returns `hold_prior_revision` without authorizing a new revision.
`confirm_non_launch` is a human assertion that may clear a reservation with no
backend identity; a missing response is not proof, and a fresh approval and
attempt check still apply. Runtime callers cannot resolve held attempts.

Failures fail closed with distinct diagnostics: missing/corrupt/revoked
records, digest mismatch, authority outage, uncertain recovery, or a binding
that is no longer runnable.

## Consumer requirements

- Authenticate the dedicated service UID on the connected socket before
  relying on any response.
- Use the returned binding and applied effort; do not copy proposed task
  fields.
- Never pass socket JSON to `establish_verified_authority_evidence`. Only a
  `VerifiedAuthorityEvidence` produced in-process by
  `herdr_master.pin_authority.PinAuthority.lookup_evidence` after reading its
  own ledger row is evidence.
- Keep independent pool, coder-scope, approval, adapter-legality, and
  current-disablement checks. Current safety gates may veto a binding; they
  must never substitute another model.
- Hold ambiguity; never relaunch or silently repick.

## CLI surfaces

- `aihead worker approval bind-authority --manifest <path> --frozen-reference <path>`
  is operator-only: it requires a TTY and the operator control process, then
  performs control `query` → `approval_preview` → typed-digest confirmation →
  `approval_commit`. It never dispatches.
- `aihead catalog validate-worker` is per-assignment preflight. Managed native
  (`mode: native`) requires absolute `manifest_path`, `approval_path`, and
  `task_id`. With a frozen run reference it queries the authority through the
  authenticated client and calls read-only `verify_approved_task`; it does not
  reserve or launch.
- `aihead core work --frozen-reference <path>` carries an already-enrolled
  reference to Core. Core dispatch reserves through the authority, launches
  only with a positively verified terminal readback (labels `ergo.token` and
  `ergo.authority_attempt`), and records the observed backend identity.
  `worker approval create --frozen-reference` is local Core attestation: it
  verifies an existing authority approval (`identity_authenticated: false`)
  and cannot bind approval, reserve, or launch.

## Managed native preflight limits

Native preflight is read-only and is not an approval (`approved: false`,
`launched: false`, `interception: false`). It cannot intercept arbitrary
native tool calls: a coordinator must use the exact returned descriptor, and
unsupported adapters fail closed. The approved manifest snapshot digest is
verified through the authority against the enrolled original eligibility; a
freshly reconstructed live snapshot is not treated as the original input.

## Managed Herdr is blocked

Herdr Protocol 22 exposes no authenticated server/session incarnation.
`tab.create`, `agent.start`, and `agent.prompt` are separate one-shot RPCs over
a path-based socket without peer checks. A watcher directory, agent name, or
prompt result cannot prove launch identity, so managed Herdr launch is not
enabled. A future contract would need backend-authenticated incarnation
discovery, atomic mutation preconditions on the same server state, and binding
of socket, peer principal, incarnation, session, workspace, parent generation,
pane, and authority attempt before a launch could be correlated.

## Migration and rollback

- Pinned runs that exist only as legacy files require explicit operator
  re-enrollment and approval. Nothing is backfilled or grandfathered from
  claims, labels, or digests.
- Unpinned legacy runs may continue behind the existing independent gates,
  without pin exceptions.
- Rollback disables new authority-managed operations, retains the private
  ledger, restores only a verified backup, reconciles approval and attempt
  status against authoritative backend evidence, and holds ambiguity. It never
  downgrades to trust in legacy files.

## Separate approvals

Host provisioning, account and group membership, unit enablement/start,
migration of existing runs, enrollment of new operators, delegation beyond the
human-controlled channel, any real service or worker launch, and
commit/merge/landing each require separate explicit approval. This package
creates no accounts, units, sockets, or state on import.

## Verification limits

Static checks (lint, format, byte-compilation, whitespace) do not verify host
isolation, socket ownership, peer-credential behavior, restart recovery, or
backend correlation. Those remain unverified until a separately approved
deployed check.
