English · [中文](authz.md)

# Authentication and Authorization

This document is for operators and platform owners. It describes the boundary **the website handles authentication, mega2 handles authorization** and how to operate it. For development contract details see [`../refactoring/website-auth.md`](../refactoring/website-auth.md) and [`../refactoring/contract.md`](../refactoring/contract.md); for Kill Switch script implementation details see [`../refactoring/integration.md`](../refactoring/integration.md).

Terminology: **authentication** = website Better Auth sessions plus Mono access token / SSH public-key identities; **authorization** = mega2's three-state Cedar decision (`off` / `shadow` / `enforce`) on the HTTP guard and Git push.

In this document, **website** is the role name of the authentication service; the Compose service name `website-next`, the isolated account database name `website`, and the `MEGA_OAUTH__WEBSITE_*` config keys are kept as in the current implementation.

---

## Authentication path

Browser identity trusts **only** website Better Auth. mega2 **does not issue** session cookies and does **not** read the website's user/session tables directly. Consistent with [`../refactoring/website-auth.md`](../refactoring/website-auth.md) §1:

```text
Browser
  │ Cookie: better-auth.session_token
  │     or  __Secure-better-auth.session_token
  ▼
mega2 HTTP (/api/v1/*)
  │ SessionUser extractor → WebsiteSessionStore::load_user
  │ GET {oauth.website_api_base_url}/api/auth/get-session
  ▼
map to LoginUser → inject into request
```

Every failure returns HTTP 401 (`Login first`); falling back to a hard-coded admin stub is forbidden. Production paths must not bypass get-session, restore a dual backend, or issue JWTs in mega2 to impersonate a session.

Cookie / CORS notes (consistent with website-auth.md §1): by default, `better-auth.session_token` and `__Secure-better-auth.session_token` are tried in priority order; the full `name=value` must be forwarded; `oauth.allowed_cors_origins` must include the frontend origin and allow credentials; logs must not print full cookies or tokens.

Dual-track authentication (consistent with website-auth.md §3):

| Channel | Mechanism | Status |
|---|---|---|
| `/api/v1` browser | Cookie → get-session → `SessionUser` | Implemented |
| API Bearer | Mono `access_token` → `AccessTokenUser` | Kept |
| Git HTTP / LFS | Bearer or Basic password = token | Kept |
| SSH | Public key → `ssh_keys.username` | Kept |

Field mapping (website-auth.md §2): website `name` → mega2 `LoginUser.username` (Cedar principal / Git actor); `id` → `website_user_id`; `role` is **not** carried into the struct — admin rights are decided by mega2 ACL / Cedar.

---

## Permission model

The source of truth for authorization is the in-repository `/.mega_cedar.json` entities plus the `mega_policies.cedar` policies, consumed through the three states of `[cedar].enforcement` (see [`../refactoring/contract.md`](../refactoring/contract.md)).

- **Resource normalization and multi-path repository EUID validation (ADR-UN-05 / CPS-01 / CPS-16 / CPS-13):** every entry in `/.mega_cedar.json`'s `repos` section must provide a string `euid` field that parses as a valid `SaturnEUid` (missing, non-string, or unparseable values fail build with `BuilderError::InvalidUid` while preserving the previous valid snapshot); canonical `/`-prefixed repository IDs allow only `"/"` or `"/<seg>[/<seg>...]"` without a trailing slash (rejecting non-root trailing slashes, `//`, `.`, `..`, NUL/control characters, and mismatches between the outer JSON key and `euid`); legacy non-`/` keys (such as `Repository::"repo"`) remain accepted for backward compatibility, emit `event=authz_legacy_non_canonical_repo_key_ignored`, and are skipped in the path resolution index. The shared synchronous evaluator `evaluate_additive_path_action` (caching `(Schema, PolicySet, Authorizer)` via `OnceLock` and borrowing `EntitySnapshot::entities()` directly) performs **additive ancestor-chain union evaluation** along component boundaries from longest prefix to `Repository::"/"` (allowing if any ancestor repository allows, so root/intermediate roles and public root reads propagate to descendants while subpath-only roles are denied on sibling paths and root). Git `decide_push` and Traces `cedar_allows` are wired to this shared evaluator (zero per-request `CedarContext::new`). Narrowing multi-file subpath containment (`DEFER-CPS-03`) and `preview_router` HTTP read `viewRepo` enforcement (`DEFER-CPS-04`) remain deferred.
- **Group hierarchy:** admin → `matainer` → reader. `matainer` is the existing historical spelling (cleanup deferred, DEFER-UN-06); policies and fixtures are evaluated against that literal.
- **Multi-repository role audit projection (CPS-15):** `authz-audit`'s `RoleProjection` root role sets (`admins` / `maintainers` / `readers`) and `closure_only_admins` are strictly scoped to the root repository `Repository::"/"`, while non-root sub-repository role memberships are keyed by repository EUID under `subrepo_roles` annotated with `#[serde(default)]` (preserving deserialization compatibility with historical approved `BaselineArtifact` JSON). For existing root-only snapshots, `compare` output is unchanged; if a historical baseline merged sub-repository or legacy non-`/` admins into the global `admins` set and the snapshot has not changed, upgrading produces `DiffVerdict::Match` (unchanged digest) **alongside** non-empty `role_differences` (reporting `lost the role` for those non-root admins and a smaller `closure_count`), which reflects the narrowed root projection rather than tampering and can be cleared by bootstrapping and approving a fresh baseline.
- **Single admin source and unified root `AddAdmin` across all 6 domains / 23 routes (UN-04 / CPS-07):** `ensure_admin` (delegating to `ensure_admin_with_scope(..., &RequestScope::Unconstrained)`) guards all 23 admin call sites across 6 router domains—18 `LoginUser` routes (`admin_router`: 3, `group_router`: 9, `push_queue_router`: 6) and 5 `WriteActor` routes (`repo_router` `POST /api/v1/repo/clone`: 1, `commit_router` `PUT /api/v1/commits/{sha}/binding`: 1, `webhook_router` `POST`/`GET /api/v1/webhooks` and `DELETE /api/v1/webhooks/{id}`: 3). Under `off`, legacy `check_is_admin` (Redis-cached direct `UserGroup::"admin"`) is preserved unchanged; under `shadow`, `authorize_http_action(..., ActionEnum::AddAdmin, "/")` logs `authz_would_deny` on divergence while preserving the legacy allow/deny verdict; under `enforce`, all 23 sites converge onto root `Repository::"/"` Cedar `AddAdmin` (supporting direct, transitive, and custom root `admins` groups, rejecting sub-repository-only admins and regular users, honoring `RequestScope`, and failing closed with `403` when the `SharedEntityStore` root snapshot is missing or dirty). The policy file must not hard-code per-person admin exceptions.
- **Webhook management (BRH-05):** `/api/v1/webhooks` (`POST` / `GET`) and `/api/v1/webhooks/{id}` (`DELETE`) are mounted only in review mode; all three require an authenticated identity (`WriteActor`: browser session cookie or Mono PAT, returning `401` when unauthenticated) and administrator privileges (`ensure_admin`, returning `403` for non-admins), evaluated before any storage access.
- **Review product writes (BRH-06 / BRH-07 / BRH-24 / BRH-26 / CPS-04 / CPS-20 / CPS-17 / CPS-21):** `POST /api/v1/create-entry`, `POST /api/v1/delete-entry`, `POST /api/v1/move-entry`, and `POST /api/v1/edit/save` require an authenticated identity in review mode (`MaybeWriteActor` + `write_requester`: browser session cookie or Mono PAT, returning `401` when unauthenticated; `libra` targeting review must send a PAT). All four write routes additionally enforce three-state Cedar authorization via `authorize_http_action(..., ActionEnum::PushRepo)` with optional `Extension<RequestScope>`: `create-entry` and `delete-entry` on `join(json.path, json.name)` (falling back to `json.path` when `name` is empty), `edit/save` on `payload.path`, and `move-entry` on both source (`join(from_path, from_name)`) and destination (`join(to_path, to_name)`) paths (under `enforce`, insufficient permission on any checked path returns `403` with zero tree mutation while maintainers on the target or an ancestor path are allowed; `shadow` allows and logs `authz_would_deny`; `off` allows). Handlers unconditionally overwrite payload `author_username` with the authenticated actor's username before invoking the service (so CL creation/reuse, `trigger_check`, and commit binding all bind to the authenticated identity, ignoring any forged payload author); when explicit `mode=TryReuse(Some(link))` is passed in review mode, handler precheck first verifies CL existence (`404` if missing), ownership (`username == actor.username`), `Open` status, and (for `edit/save`) `build_repo_path` equality (`403` on any mismatch, with zero DB or object-storage writes), and the service layer then opens a single DB transaction (`SET LOCAL lock_timeout = '5s'`) before calling `put_objects` or writing DB object rows, locks the CL row with `SELECT ... FOR UPDATE`, and re-verifies ownership, `Open` status, and authoritative `build_repo_path` (concurrent close or path conflict rolls back and returns `409 Conflict`, while lock wait timeout `SQLSTATE 55P03` rolls back and returns `503 Service Unavailable`, both with zero object or DB writes); `storage-only` (`push_policy=trunk`) skips precheck, row-lock re-verification, and Cedar `PushRepo` checks, continues authorizing through `git.push_auth`, and preserves payload `author_username` unchanged.
- **Review tag writes (BRH-14 / CPS-11 / CPS-22):** `POST /api/v1/tags` and `DELETE /api/v1/tags/{name}` require an authenticated identity in review mode (`MaybeWriteActor` + `write_requester`: browser session cookie or Mono PAT, returning `401` when unauthenticated; `libra` targeting review must send a PAT). Both endpoints additionally enforce three-state Cedar authorization via `authorize_http_action(..., ActionEnum::PushRepo)` with optional `Extension<RequestScope>`—on normalized `req.path_context` for `POST /api/v1/tags` and `normalize_tag_selector_path(query.path)` for `DELETE /api/v1/tags/{name}` (both defaulting to `"/"` when absent or empty): under `enforce`, readers receive `403` with zero `mega_tag` inserts/deletes while maintainers on the target or an ancestor path are allowed; `shadow` allows and logs `authz_would_deny`; `off` allows. `storage-only` (`push_policy=trunk`) continues to authorize through `git.push_auth` unchanged.
- **Commit binding management (BRH-15):** `PUT /api/v1/commits/{sha}/binding` is mounted only in review mode and requires an authenticated identity (`WriteActor`: browser session cookie or Mono PAT, returning `401` when unauthenticated) and administrator privileges (`ensure_admin`, returning `403` for non-admins), evaluated before any storage read or write.
- **Third-party repository clone (BRH-12):** `POST /api/v1/repo/clone` is mounted only in review mode and requires an authenticated identity (`WriteActor`: browser session cookie or Mono PAT, returning `401` when unauthenticated) and administrator privileges (`ensure_admin`, returning `403` for non-admins), evaluated before `sync_third_party_repo` or any import storage access.
- **Review artifacts writes (BRH-13 / CPS-05 / CPS-18 / CPS-23 / CPS-24):** All three write routes—`POST /api/v1/repos/{repo}/artifacts/batch`, `PUT /api/v1/repos/{repo}/artifacts/objects/{oid}`, and `POST /api/v1/repos/{repo}/artifacts/commit`—require an authenticated identity in review mode (`MaybeWriteActor`: browser session cookie or Mono PAT, returning `401` when unauthenticated), evaluated before any storage read/write or body read. All artifacts routes no longer run secondary lossy percent-decoding after Axum `Path`: valid single-encoded segments (such as `org%2Fproject`) preserve the unprefixed DB/readback key `org/project` while mapping to the canonical Cedar path `/org/project`, and double-encoded inputs, `.`/`..` traversal segments, empty/leading/trailing slash segments, or invalid UTF-8 are rejected with `400 Bad Request` before reading request bodies. All three review write routes (including `upload_object_fallback` prior to `into_data_stream` body reading) enforce three-state Cedar authorization via `authorize_http_action(..., ActionEnum::PushRepo)` against `/<repo>` with optional `Extension<RequestScope>` (`enforce` returns `403` with zero DB/object-store writes for readers or sibling-repo principals while allowing target/ancestor maintainers; `shadow` allows and logs `authz_would_deny`; `off` allows). `storage-only` (`push_policy=trunk`) keeps `git.push_auth` unchanged for valid single-encoded repos (`token` path-scoped Bearer verification; `none` permits anonymous writes). **Object-level cross-repo boundary (`DEFER-CPS-05`):** the underlying `artifact_objects` table remains globally UUID-addressed without a `repo` foreign key; repo-level `PushRepo` authorization is fully enforced across all three write routes, while per-repo object ownership binding and cross-repo OID reuse isolation are deferred to a dedicated migration plan.
- **Review Buck upload sessions (CPS-12 / CPS-26 / CPS-27 / CPS-28):** All four write routes—`POST /api/v1/buck/session/start`, `POST /api/v1/buck/session/{cl_link}/manifest`, `POST /api/v1/buck/session/{cl_link}/file`, and `POST /api/v1/buck/session/{cl_link}/complete`—require a browser session (`LoginUser`, returning `401` before Cedar when unauthenticated) and enforce three-state Cedar authorization via `authorize_http_action(..., ActionEnum::EditChangeList)` against `payload.path` (on `/start`) or the target CL's `cl.path` (on `/manifest`, `/file`, and `/complete`, with unknown `cl_link` failing closed via `GuardResource::UnknownLink`) plus optional `Extension<RequestScope>`. **Anti-dead-session design:** `/start` evaluates `EditChangeList` before creating any Draft CL or `buck_session` row so unauthorized callers cannot leave orphaned sessions; `/file` evaluates Cedar before acquiring upload permits (`try_acquire_upload_permits`) or reading the request body (`to_bytes`); `enforce` `403` rejections on `/manifest` and `/complete` leave zero `buck_session_file` rows and zero Git commits or CL refs respectively (maintainers on the target or an ancestor path succeed across the full `/start -> /manifest -> /file -> /complete` workflow; `shadow` allows and logs `authz_would_deny`; `off` allows).
- **Review LFS authentication and upload grants (BRH-20 / BRH-23 / BRH-25):** in review mode, all authenticated LFS operations (upload batch, download batch and lock read/verify when `anonymous_access=false`, and `POST /locks` / `POST /locks/{id}/unlock`) verify PATs through the unique non-empty owner query (`authenticate_traces_access_token`: `limit 2`, no-subscriber SQL suppression), preserving both Basic (PAT in password field) and Bearer credentials; duplicate-owner PATs return `401` uniformly and plaintext PATs are never emitted to debug logs. When a review upload batch falls back to mega2 itself, it issues a 32-byte random upload grant (`X-Mega-LFS-Upload-Grant`, stored in Redis under its SHA-256 hash with `{oid, size, username}` and 3600s TTL, aligned with `expires_at`). In review mode, both mega2 transfer PUT aliases (`PUT /info/lfs/objects/{oid}` and `PUT /api/v1/lfs/objects/{oid}`) verify that grant before reading the request body or writing object storage (regardless of whether the backend supports presigned URLs), returning `401` when missing, expired, invalid, or mismatched to the OID; `storage-only` static `git.push_auth` and grantless PUT paths remain unchanged.
- **`pushRepo`:** maintainer / admin only; reader / anonymous cannot push to a public repository.
- **Merge surface:** `/api/v1/cl/{link}/merge` and merge queue are subject to the guard and principal decision under enforce (the legacy anonymous `POST /api/v1/cl/{link}/merge-no-auth` route was deleted in BRH-08 and returns `404`); both `POST /api/v1/merge-queue/add` and `POST /api/v1/merge-queue/retry/{cl_link}` (review-only, BRH-09 / CPS-06 / CPS-25) require an authenticated identity (`WriteActor`: browser session cookie or Mono PAT, returning `401` when unauthenticated) and enforce three-state Cedar authorization via `authorize_http_action(..., ActionEnum::ApproveChangeList)` against the target CL's `cl.path` (with unknown `cl_link` failing closed via `GuardResource::UnknownLink`) and optional `Extension<RequestScope>` (`enforce` returns `403` with zero `push_queue` inserts/mutations for readers, unauthorized sibling principals, or unknown links while allowing target/ancestor maintainers; `shadow` allows and logs `authz_would_deny`; `off` allows), evaluated before enqueueing or retrying; a CL that changes `/.mega_cedar.json` can be merged **only by admin** (UN-19).
- **Anonymous principal:** the anonymous fallback is the reserved `User::"__anonymous__"`; it must not be claimed in ACL/config.
- **`ServicePrincipal` policy ceiling and symmetric `collaborateChangeList` split (ADR-SPB-02 / SPB-02):** `mega.cedarschema` adds the standalone `entity ServicePrincipal;` principal type and `action "collaborateChangeList"` (`viewRepo` and `collaborateChangeList` accept `principal: [User, ServicePrincipal]`, while all remaining 14 `User`-only actions — `deleteRepo`/`forkRepo`/`pullRepo`/`pushRepo`, `createChangeList`/`editChangeList`/`deleteChangeList`/`approveChangeList`, `openIssue`/`assignIssue`/`deleteIssue`/`editIssue`, `addMaintainer`/`addAdmin` — remain strictly `principal: [User]`). `mega_policies.cedar` narrows `anyoneCanViewPublicRepo` and all role rules (`readers`/`maintainers`/`admins`) to `principal is User` so `ServicePrincipal` never inherits implicit public-repo or group-role access; `collaborateChangeList` is granted **only** in the `maintainers` rule symmetrically alongside `editChangeList` (preserving 100% identical permissions for human `maintainers` and seeded `admins` inheriting `maintainers`, without widening standalone `admins`, `readers`, or anonymous principals). `guarded_endpoints.json` remaps only `POST /cl/{link}/{comment,title,status}` to `collaborateChangeList` (leaving `update-branch`/`close`/`reopen` on `editChangeList`). The `ServicePrincipal` policy rule establishes only the static action ceiling — no permit-all fallback is introduced and empty-`EntityStore` fail-closed semantics under `enforce` remain unchanged.
- **Unified delegated bot three-way intersection (`cedar_guard.rs::evaluate_delegated_bot_action`, SPB-11):** Production module `src/contract/policy/guard/cedar_guard.rs` exports the sole pure-synchronous evaluator `evaluate_delegated_bot_action(snapshot, ctx, action, target_path)`, permitting a request **only** when all three checks hold: (1) `ServicePrincipal::<bot_slug>` passes the static Cedar ceiling (`OnceLock` cached engine; `viewRepo` / `collaborateChangeList` only); (2) `ctx.request_scope.allows(action, target_path)` passes (action allowlist and `CanonicalPathPrefix` component-boundary prefix matching — e.g. `/app` matches `/app` and `/app/src` but never `/app2` or `/`); and (3) `User::<delegator_username>` passes live additive ancestor-chain Cedar authorization (`evaluate_additive_path_action`) on the current `EntitySnapshot` (taking effect immediately upon snapshot refresh when a delegator is revoked). Missing/empty/dirty snapshots, non-`enforce` runtime mode, `UnknownLink`, or any scope/ceiling/delegator mismatch fail closed with `403 Forbidden` (never falling back to `OptionalSessionUser`, anonymous principals, or any `permit-all` rule).

After syncing with contract.md, the development source of truth is that file's sections; this manual gives only an operator-readable summary.

---

## Operating enforcement

### Three states and rollout order

Config key: `[cedar].enforcement` = `off` | `shadow` | `enforce`, **default `off`**.

| State | Behavior |
|---|---|
| `off` | Does not build or consume authorization data; apart from the announced trunk-deletion safety fix, external behavior is the same as before the upgrade |
| `shadow` | Builds the store on first use, evaluates for real, logs would-deny, **does not change what is allowed** |
| `enforce` | Builds the store on first use, actually denies (HTTP 403 / protocol error) |

**Mandatory order:** ACL trusted-baseline audit passes → start `shadow` and pass the quantified release gate → only then `enforce`. Shadow must not be skipped. Rollback = set back to `off` and restart the process (downgrade in seconds); the trunk-deletion refusal is **not** reverted by the downgrade.

### Supported topologies

- **Supported:** `service multi`; a plain single-process `service http`.
- **Not supported:** a standalone `service ssh` refuses to start at the command layer when `enforcement != off` (move to multi, or keep the ssh side at `off`).
- The multiple URLs probed by the Kill Switch may only be multiple entry points of the **same process**, sharing the same log directory.

### enforce prerequisites

Before enabling `enforce` in production, all of the following must hold:

1. All of the following task cards are released: UN-11, UN-02, UN-03, UN-13, UN-16, UN-21, UN-10, UN-18, UN-22, UN-20, UN-23, UN-08, UN-24, UN-25, UN-17, UN-09, UN-04, UN-19, UN-26, UN-27, UN-31, UN-34, UN-30, UN-43, UN-32, UN-38, UN-49, UN-51, UN-54, UN-60, UN-58, UN-57, UN-59, UN-39, UN-35, UN-40, UN-29, UN-37, UN-52, UN-55, UN-56, UN-33, UN-48, UN-41, UN-46, UN-50, UN-36, UN-53, UN-47, UN-42, UN-44, UN-45.
2. The ACL trusted-baseline audit has passed (once, before entering shadow; see the plan's "shadow→enforce quantified release gate" section).
3. The shadow quantified release gate is met (see below).

### Snapshot propagation and ACL change protection

- **Snapshot propagation (UN-16):** trunk `/.mega_cedar.json` is rebuilt when triggered by entry/exit points such as the merge funnel, import mounting, and receive-pack deletion; revoking and granting take effect immediately. receive-pack **refuses to delete** `refs/heads/main` (a safety fix, not gated by enforcement).
- **Rebuild semantics:** **build-then-swap** under the write lock — the complete new snapshot is built first, then swapped in as a whole; if the build fails, the **old snapshot is kept** and a **dirty** flag is set. `enforce` + dirty = protected decisions **all deny** (fail-closed) until a successful rebuild clears dirty. Under `shadow`, dirty still logs would-deny / alert events without changing what is allowed.
- **ACL change protection (UN-19):** merges that touch the ACL file can be merged only by admin; a failed decision is fail-closed under enforce (for the external 503 / queue-freeze semantics see contract.md).

### Quantified release gate (go / no-go)

Consistent with the plan's "Milestone acceptance and rollback" / "shadow→enforce quantified release gate":

| Item | Criterion |
|---|---|
| Observation window | `shadow` runs continuously on the target deployment for **≥ 7 days** (covering at least one full work week) |
| would-deny triage frequency | Every would-deny in the window is **triaged one by one down to zero**; anything untriaged is no-go; a confirmed false positive counts as triaged once recorded in the appendix allowlist ledger |
| Alerts | ① `event=authz_rebuild_failed` ② `event=merge_queue_authz_frozen` ③ `event=merge_authz_unavailable`; query: `rg -n 'event=…' "${MEGA_CACHE_DIR}/logs/"`; any single hit ≥ 1 triggers |
| On-call owner | The notification channel and a named on-call owner are recorded in the appendix "Deployment registry"; shadow must not start until they are recorded |
| go criterion | Window met + triage cleared + the enforce prerequisites above |

Shadow log evidence: structured fields include `event=authz_would_deny` (the shared HTTP authorization entry `authorize_http_action` records `reason=request_scope_denied` / `cedar_denied` / `unknown_link` / `store_dirty` / `store_not_built`, alongside the alert event names in the table above; the `/cl/*` `cedar_guard` middleware delegates directly to `authorize_http_action` and reads optional `Extension<RequestScope>`, defaulting to `Unconstrained`); never put raw tokens/cookies into evidence.

### Kill Switch (emergency switch back to off)

Operator entry point (the same file for production and fixtures, atomically released through UN-45 since v0.2.65):

```bash
bash scripts/authz_kill_switch.sh --branch systemd|compose|file --restart -- <restart argv...>
```

- **Change command:** the command above; the branch is chosen from the deployment registry (`KILL_SWITCH_BRANCH`).
- **Restart scope:** the argv after `--restart --` is executed **exactly once** (no second word-splitting through environment variables); usually the restart command for that process/unit.
- **Post-rollback verification:** the script runs read-only probes against HTTP / would-deny logs / Git ls-remote / SSH and records evidence; it **does not claim recovery is green** — the final go/no-go is confirmed independently by the operator from the evidence and service health.
- **Recovery go/no-go:** after fixing the list or the resource, reopen `shadow` for ≥ 3 days with no new untriaged would-deny before `enforce` again.
- **Safe direction on failure:** T1 restart failure → exit 4, config stays off; T3 fsync failure after rename → exit 5, no rollback to on; T2 probe failure → exit 6; cross-channel binding failure → exit 7, zero writes.

The appendix "Deployment registry" must be complete before entering shadow (incomplete = no-go). For implementation details see [`../refactoring/integration.md`](../refactoring/integration.md).

---

## Two-system boundary

| System | Responsibility |
|---|---|
| website | Sign-in/sign-up, session cookie, product-surface `role=admin` |
| mega2 | Cedar ACL, HTTP guard, Git push authorization, admin group membership |

website `role=admin` and mega2 `UserGroup::"admin"` are **independent systems**. A user who needs the grant on both sides must be **written to both**; automatic sync is not implemented (DEP-02 / DEFER-UN-03). Recommended operating procedure: when changing admins, update config `monorepo.admin` / ACL first, then sync the website admin role (or the reverse), and verify both sides within the change window; see the DEP-02 pointer and the "Converging the admin source of truth" section of contract.md.

---

## Current identity key

The current identity key is the website **display name** `name` → mega2 `username` (not a stable unique ID). Display-name collisions can conflate actors / Cedar principals; uniqueness is carried by operational constraints on the website side (website-auth.md §2).

Migrating the identity key to the website's unique `username` has been **handed off** per the handoff to `plan-long.md` PT-12 (DEP-04 outgoing, actual handoff date **2026-08-17**; ADR-UN-04 Withdrawn; for the binding constraints on the receiving plan see DEFER-UN-04). Authorization work in this plan continues on the current `name` key; GAP-05 closes according to the PT-12 receiving plan.

---

## Appendix: Deployment registry

Fill in each item before entering shadow (parameterized environment variables; incomplete = no-go). Fields match step 0 of the plan's Kill Switch runbook:

| Field | Description |
|---|---|
| `KILL_SWITCH_UNIT` or `KILL_SWITCH_COMPOSE` + `KILL_SWITCH_SERVICE` | systemd unit, or compose file and service name |
| `KILL_SWITCH_ENV_FILE` | EnvironmentFile path (systemd branch) |
| `KILL_SWITCH_CONFIG` | Path of the config.toml actually loaded (file branch) |
| `KILL_SWITCH_BIN` | Released `mega2` binary (fsync / provenance) |
| `MEGA_PROFILE` | Effective profile |
| `KILL_SWITCH_URLS` | List of probe URLs (space-separated; must be the same process) |
| `KILL_SWITCH_LOG_DIR` | Log directory (usually `MEGA_CACHE_DIR`) |
| `KILL_SWITCH_EXPECT_CODE` | Baseline status code of the unauthenticated probe endpoint under off |
| `KILL_SWITCH_RESTRICTED_DIR` | Root directory for the restricted ledger / evidence |
| `KILL_SWITCH_GIT_REMOTE` / `KILL_SWITCH_GIT_ASKPASS` | Git HTTP read-only probe |
| `KILL_SWITCH_SSH_HOST` / `PORT` / `USER` / `KEY` / `KNOWN_HOSTS` | SSH read-only probe and pinned host key |
| `KILL_SWITCH_DEPLOY_HTTP` / `GIT` / `SSH` | Canonical endpoint binding for the three channels |
| Notification channel / named on-call owner | Contacts for shadow alerts and Kill Switch escalation |
| Expected ACL baseline digest, etc. | Fields on the independent trusted medium for the baseline audit |

Topology boundary: multiple URLs are only multiple entry points of the same process, sharing the same `KILL_SWITCH_LOG_DIR`.

---

## Appendix: would-deny allowlist ledger

Record only confirmed false positives, after approval by the security owner; validity ≤ 90 days, then re-review or remove.

| Entry (principal / action / resource) | Reason | Approver | Recorded on | Validity |
|---|---|---|---|---|

---

## Related documents

- [`../cedar-access-control.md`](../cedar-access-control.md) — user-facing Cedar access control & `/.mega_cedar.json` configuration guide
- [`../refactoring/website-auth.md`](../refactoring/website-auth.md) — authentication contract
- [`../refactoring/contract.md`](../refactoring/contract.md) — development contract for authorization / policy / admin / Kill Switch
- [`../refactoring/integration.md`](../refactoring/integration.md) — Kill Switch script and integration coverage
- [`../plan/plan-20260812.md`](../plan/plan-20260812.md) — dated plan for this capability (authoritative rules for the quantified release gate and runbook)
- [`monorepo-init.md`](./monorepo-init.md) — monorepo initialization (including `admin` seeding)
