English · [中文](cedar-access-control.zh.md)

# Cedar Access Control Guide

This guide explains how teams deploying and operating Mega2 in **`review` mode** initialize administrators, write and update `/.mega_cedar.json`, configure path-scoped permissions, and roll out `[cedar].enforcement`.

For production release gates, the emergency Kill Switch, and internal engineering contracts, see the [Authentication and Authorization Manual](manual/authz.en.md).

---

## 1. Scope: when to use Cedar vs. Push Tokens

Mega2 has two distinct authorization models, selected by `monorepo.push_policy`:

| Deployment mode | `monorepo.push_policy` | Access control mechanism | `[cedar].enforcement` |
| --- | --- | --- | --- |
| Standalone storage / trunk (`storage-only`) | `trunk` (default) | `[git].push_auth = "token"` + `[[git.push_tokens]]` (path-scoped static tokens) | **Must be `off`** (any other value blocks startup) |
| Review workspace (`review` / paired with MegaUI) | `review` | Cedar access control (`/.mega_cedar.json` + built-in policies) | Supports `off`, `shadow`, or `enforce` |

- For static token configuration in `trunk` mode, see the [Deployment Guide](deployment.md) and [trunk deployment manual](deploy-trunk.en.md).
- Before setting `[cedar].enforcement` to `shadow` or `enforce`, ensure the instance runs with **`push_policy = "review"`** (see [`../config/config-review.toml`](../config/config-review.toml)).

---

## 2. How Cedar authorization is structured

Cedar access control in Mega2 has three layers:

1. **Enforcement switch (config / environment)**: `[cedar].enforcement` (or `MEGA_CEDAR__ENFORCEMENT`) has three states:
   - `off` (default): does not build or consume the authorization snapshot for business routes (admin routes still check `UserGroup::"admin"` in `/.mega_cedar.json` via the legacy check).
   - `shadow`: builds the snapshot at startup, evaluates every protected request, and logs `event=authz_would_deny` **without blocking requests**.
   - `enforce`: requires a valid snapshot before binding listeners and enforces denials (HTTP `403` or protocol errors). Missing or dirty snapshots fail closed.
2. **In-repo entity store (`/.mega_cedar.json`)**: the single source of truth on the `main` branch root. It defines users (`User`), groups (`UserGroup` and group inheritance), and repository path entities (`Repository::"/"` and optional subpath entries such as `Repository::"/project/app"`).
3. **Built-in policy rules vs. reviewer files**:
   - The core Cedar schema and policy rules are compiled into the `mega2` binary from [`../src/contract/policy/mega.cedarschema`](../src/contract/policy/mega.cedarschema) and [`../src/contract/policy/mega_policies.cedar`](../src/contract/policy/mega_policies.cedar).
   - In-repo `.cedar/policies.cedar` files (such as `/.cedar/policies.cedar` or `/project/app/.cedar/policies.cedar`) control **default Change List reviewers (`code:review`)** only; they do not replace repository access enforcement.

---

## 3. Built-in roles and actions

The compiled policy defines the following grants (default group hierarchy: `admin → matainer → reader`):

| Role / condition | Permitted Cedar actions | Typical operations |
| --- | --- | --- |
| Any authenticated `User` on a public repository (`is_private: false`) | `viewRepo`, `pullRepo`, `forkRepo`, `openIssue`, `createChangeList` | Browse/pull code, open issues, create Change Lists (**does not** include `pushRepo`) |
| `readers` group (default `UserGroup::"reader"`) | `viewRepo`, `pullRepo`, `forkRepo`, `openIssue`, `createChangeList` | Read access and proposing work on private repositories |
| `maintainers` group (default `UserGroup::"matainer"`, inherits `reader`) | `pushRepo`, `editIssue`, `editChangeList`, `collaborateChangeList`, `assignIssue`, `approveChangeList` | Push code, file-edit APIs, tag writes, artifact writes, Buck upload sessions, edit/review/merge CLs |
| `admins` group (default `UserGroup::"admin"`, inherits `matainer`) | `pushRepo`, `addMaintainer`, `addAdmin`, `deleteRepo`, `deleteIssue`, `deleteChangeList` | Root `/` `addAdmin` also gates merging CLs that edit `/.mega_cedar.json`, `/api/v1/admin/*`, webhooks, and third-party repo imports |
| `ServicePrincipal` (delegated bots) | Static ceiling: `viewRepo`, `collaborateChangeList` only | Requires `[bot_auth].enabled = true` and `cedar.enforcement = "enforce"`, intersected with request scope and the delegating user's live Cedar permissions |

> **Note on spelling**: the default seeded maintainer group uses the historical literal `UserGroup::"matainer"`. Policies evaluate whatever group is referenced by each repository's `maintainers` attribute, so you may either keep `UserGroup::"matainer"` or define custom group names (for example `UserGroup::"app-maintainers"`) and bind them in `repos`.

---

## 4. Initial setup: seeding administrators

When initializing an empty database (via `mega2 --config <file> service init --yes` or the first startup before a root `/` ref exists), Mega2 reads `[monorepo].admin` and seeds both `/.mega_cedar.json` and `/.cedar/policies.cedar` (see the [Initialization Manual](manual/monorepo-init.md)).

### Option 1: TOML configuration

```toml
[monorepo]
admin = ["alice", "bob"] # default: ["mega2"]
push_policy = "review"

[cedar]
enforcement = "off" # verify logins under off or shadow first, then switch to enforce
```

### Option 2: Environment variables

`monorepo.admin` accepts a comma-separated environment override:

```bash
export MEGA_MONOREPO__ADMIN="alice,bob"
export MEGA_MONOREPO__PUSH_POLICY="review"
export MEGA_CEDAR__ENFORCEMENT="off"
```

Validation rules and caveats:
- Entries cannot be empty and must never contain the reserved anonymous principal `User::"__anonymous__"`.
- **Username matching**: when paired with MegaUI, Mega2 maps the session's `name` field to `LoginUser.username` (`User::"<username>"`), so make sure the seeded names match your actual login usernames.
- **Separate admin systems**: MegaUI's `MEGAUI_SYSTEM_ADMIN_EMAILS` only controls web-side admin privileges; it is independent from Mega2's `/.mega_cedar.json` and does not sync automatically.
- **One-time seed only**: once the root `/` ref exists, changing `monorepo.admin` later **does not** overwrite `/.mega_cedar.json`. Manage permissions by editing `/.mega_cedar.json` directly in the repository.

---

## 5. Editing `/.mega_cedar.json`

### 5.1 Default seeded root ACL

On first initialization, `generate_entity` marks `Repository::"/"` private (`is_private: true`) and places the seeded admins in `UserGroup::"admin"`:

```json
{
  "users": {
    "User::\"alice\"": {
      "euid": "User::\"alice\"",
      "parents": ["UserGroup::\"admin\""]
    }
  },
  "repos": {
    "Repository::\"/\"": {
      "euid": "Repository::\"/\"",
      "is_private": true,
      "admins": "UserGroup::\"admin\"",
      "maintainers": "UserGroup::\"matainer\"",
      "readers": "UserGroup::\"reader\"",
      "parents": []
    }
  },
  "user_groups": {
    "UserGroup::\"admin\"": {
      "euid": "UserGroup::\"admin\"",
      "parents": ["UserGroup::\"matainer\""]
    },
    "UserGroup::\"matainer\"": {
      "euid": "UserGroup::\"matainer\"",
      "parents": ["UserGroup::\"reader\""]
    },
    "UserGroup::\"reader\"": {
      "euid": "UserGroup::\"reader\"",
      "parents": []
    }
  },
  "changelists": {},
  "issues": {}
}
```

### 5.2 Common configuration patterns

#### Adding global users and roles
Add entries under `users` with `parents` set to the appropriate group:
- Read-only member: `["UserGroup::\"reader\""]`
- Global maintainer: `["UserGroup::\"matainer\""]`
- Global admin: `["UserGroup::\"admin\""]`

#### Allowing public read access across the monorepo
Set `"is_private": false` on `Repository::"/"`. Authenticated users can then view, pull, fork, open issues, and create Change Lists, while `pushRepo` remains restricted to `maintainers` and `admins`.

#### Adding path-scoped access control
Create team-specific groups under `user_groups` and add a canonical repository entry under `repos` (for example `Repository::"/project/payments"`):

```json
{
  "users": {
    "User::\"alice\"": { "euid": "User::\"alice\"", "parents": ["UserGroup::\"admin\""] },
    "User::\"bob\"":   { "euid": "User::\"bob\"",   "parents": ["UserGroup::\"payments-maintainers\""] },
    "User::\"carol\"": { "euid": "User::\"carol\"", "parents": ["UserGroup::\"payments-readers\""] }
  },
  "user_groups": {
    "UserGroup::\"admin\"":                { "euid": "UserGroup::\"admin\"",                "parents": ["UserGroup::\"matainer\""] },
    "UserGroup::\"matainer\"":             { "euid": "UserGroup::\"matainer\"",             "parents": ["UserGroup::\"reader\""] },
    "UserGroup::\"reader\"":               { "euid": "UserGroup::\"reader\"",               "parents": [] },
    "UserGroup::\"payments-maintainers\"": { "euid": "UserGroup::\"payments-maintainers\"", "parents": ["UserGroup::\"payments-readers\""] },
    "UserGroup::\"payments-readers\"":     { "euid": "UserGroup::\"payments-readers\"",     "parents": [] }
  },
  "repos": {
    "Repository::\"/\"": {
      "euid": "Repository::\"/\"",
      "is_private": true,
      "admins": "UserGroup::\"admin\"",
      "maintainers": "UserGroup::\"matainer\"",
      "readers": "UserGroup::\"reader\"",
      "parents": []
    },
    "Repository::\"/project/payments\"": {
      "euid": "Repository::\"/project/payments\"",
      "is_private": true,
      "admins": "UserGroup::\"admin\"",
      "maintainers": "UserGroup::\"payments-maintainers\"",
      "readers": "UserGroup::\"payments-readers\"",
      "parents": []
    }
  },
  "changelists": {},
  "issues": {}
}
```

### 5.3 Path rules and ancestor-chain evaluation

Keep these constraints in mind when editing `/.mega_cedar.json`:

1. **Keep the root repository**: `Repository::"/"` is mandatory; removing it causes fail-closed denials.
2. **Canonical path keys**: subpath repository IDs must start with `/` and omit any trailing slash (e.g. `Repository::"/project/payments"`), with no `//`, `.`, `..`, or control characters. The outer JSON key must exactly match the inner `"euid"` string.
3. **Additive ancestor-chain union**: a request targeting `/project/payments/api` evaluates `Repository::"/project/payments/api"` (if present) → `Repository::"/project/payments"` → `Repository::"/"` and allows the action if **any** repository in that chain grants it.
   - Global admin `alice` retains access on every subpath.
   - Subpath maintainer `bob` can write under `/project/payments/...`, while requests against sibling paths (`/project/web`) or root `/` admin endpoints are denied.
   - Setting `is_private: false` on `Repository::"/"` grants public read actions across all descendant paths.
4. **Valid group references**: every group referenced in `parents`, `admins`, `maintainers`, or `readers` must exist in `user_groups`; `User::"__anonymous__"` is forbidden.

### 5.4 Applying changes without restarting

Update `/.mega_cedar.json` through the normal Git / Change List workflow — **no restart is required**:

```bash
git clone http://127.0.0.1:9000/ mega-root
cd mega-root
# Edit .mega_cedar.json
git add .mega_cedar.json
git commit -m "chore(authz): add bob as /project/payments maintainer"
git push origin HEAD:refs/heads/main
```

- In `review` mode, pushing opens a Change List. **Only an administrator holding root `/` `addAdmin` may merge a CL that touches `/.mega_cedar.json`** (maintainers cannot self-promote).
- Once merged, Mega2 atomically builds and swaps the in-memory `EntitySnapshot` and clears the Redis admin list cache so grants and revocations take effect immediately.
- If an invalid `/.mega_cedar.json` is committed, the rebuild fails, keeps the previous snapshot, marks the store `dirty`, and logs `event=authz_rebuild_failed`. Under `enforce`, a `dirty` store denies protected requests fail-closed until a fixed `/.mega_cedar.json` is merged.

---

## 6. Enabling `[cedar].enforcement` step by step

Changing `[cedar].enforcement` **requires a process restart** (it is not hot-reloaded). Roll out in order: `off → shadow → enforce`.

### Step 1: Verify mode and initial admin login
1. Confirm `[monorepo].push_policy = "review"`.
2. Authenticate as a seeded admin and verify `GET /api/v1/admin/me` returns `is_admin: true` and `GET /api/v1/admin/list` returns the expected usernames.
3. Run `mega2 service http` or `mega2 service multi` (standalone `mega2 service ssh` refuses to start when `enforcement != off`).

### Step 2: Run in `shadow` mode first
Update the configuration (or set `MEGA_CEDAR__ENFORCEMENT=shadow`):

```toml
[monorepo]
push_policy = "review"

[cedar]
enforcement = "shadow"
```

Validate and restart:

```bash
mega2 --config /etc/mega2/config-review.toml config validate
# Restart the mega2 container or process
```

Monitor logs for `event=authz_would_deny`, `event=authz_rebuild_failed`, and `event=merge_authz_unavailable`. Use the recorded reasons (`cedar_denied`, `request_scope_denied`, `store_dirty`) to fill in missing users or subpath roles in `/.mega_cedar.json`.

### Step 3: Switch to `enforce`
Once no unexpected `authz_would_deny` events remain, switch to `enforce` (or `MEGA_CEDAR__ENFORCEMENT=enforce`), run `config validate`, and restart:

```toml
[cedar]
enforcement = "enforce"
```

Verify the enforcement gate:
- A non-admin request to `GET /api/v1/admin/list` returns `403 Forbidden`.
- A `reader` attempting a push or write API call is rejected.
- A path `maintainer` or root `admin` performing the same write succeeds.

### Step 4: Emergency rollback
To disable enforcement immediately, set `enforcement = "off"` and restart `mega2`. For scripted production rollbacks with verification probes, see the Kill Switch section in [manual/authz.en.md](manual/authz.en.md#kill-switch-emergency-switch-back-to-off).

---

## 7. Directory-level Code Review policies (`.cedar/policies.cedar`)

Alongside `/.mega_cedar.json`, you can place `.cedar/policies.cedar` at the repository root or any subdirectory to configure default Change List reviewers:

```cedar
permit(action == "code:review", principal, resource)
    when { resource.path.startsWith("") }
    to ["alice", "bob"];
```

- Initial bootstrap creates `/.cedar/policies.cedar` with `monorepo.admin` as default reviewers.
- Adding a subdirectory file (such as `/project/payments/.cedar/policies.cedar`) applies reviewer rules hierarchically from root down to the changed paths.

---

## 8. Troubleshooting

| Symptom / error | Cause | Fix |
| --- | --- | --- |
| Startup fails with `push_policy=trunk requires cedar.enforcement="off"` | `trunk` mode has no Cedar gate | Keep `cedar.enforcement = "off"` and use `git.push_auth = "token"`, or switch to `push_policy = "review"` |
| Updating `monorepo.admin` and restarting has no effect | The repository is already initialized and is not re-seeded | Edit and merge `/.mega_cedar.json` in the repository |
| Merging a CL that edits `/.mega_cedar.json` is refused | ACL changes require root `/` `addAdmin` | Merge the CL using an administrator listed in `UserGroup::"admin"` (or root `admins`) |
| Every protected request returns `403` under `enforce` | `/.mega_cedar.json` failed rebuild (`dirty`) or `Repository::"/"` is missing | Inspect `event=authz_rebuild_failed` in logs and merge a fixed `/.mega_cedar.json`; revert to `off` + restart if urgent |
| Standalone `mega2 service ssh` refuses to start | Standalone SSH is blocked when `enforcement != off` | Switch to `mega2 service multi` |
| `config validate` rejects `[bot_auth].enabled = true` | Delegated bots require `review` + `cedar.enforcement = "enforce"` | Enable `review` and `enforce` first and supply a ≥32-byte HMAC secret (see [Configuration Reference](configuration.md)) |

---

## Related documents

- [Authentication and Authorization Manual](manual/authz.en.md) — production release gates, `authz-audit`, Kill Switch, and service boundaries
- [Monorepo Initialization Manual](manual/monorepo-init.md) — initial tree artifacts and `monorepo.admin` seeding
- [Configuration Reference](configuration.md) — `[cedar]`, `[monorepo]`, `[bot_auth]`, and configuration precedence
- [Deployment Guide](deployment.md) — `trunk / storage-only` vs. `review + MegaUI` deployment shapes
