# Mega2 User Guide

English · [中文](user-guide.zh.md)

Mega2 is the second-generation Mega engine built for Agents. Its core capabilities are the Monorepo engine and Agent Traces archive. The recommended Agent workflow combines Mega2 with ScorpioFS for local filesystem mounts and Libra for version-control workflows. This guide covers everyday Git, HTTP API, large-file, optional-service, and CLI operations. For deployment instructions, see the [Deployment Guide](./deployment.md); the commented [`config.toml`](../config/config.toml) is the authoritative list of configuration keys.

> **Scope:** this guide focuses on Mega2's default **trunk / storage-only** standalone mode, which has no built-in Web UI or Change List (CL). Use Libra's `libra mega2 browser` for terminal browsing and directory or tag operations (see §6), or pair Mega2 in `review` mode with the open-source [MegaUI](https://github.com/gitmono-dev/megaui) web workspace (`*-megaui-compose.yml`) for browser code browsing, Change Lists, Issues, collaborative docs, chat, and agent sessions.

## 1. Product shape and boundaries

Repository behavior depends on the path you use:

- **Monorepo paths** (the root path and paths outside `import_dir`) expose only the public branch `main`. Git-client tag writes and pushes to other branches are rejected. Create, list, and delete tags through the HTTP API (§4.2) or Libra's `libra mega2 browser` command (§6).
- **ImportRepo paths** under `[monorepo].import_dir` (default `/third-party`) follow ordinary Git semantics: they allow multiple branches and Git-client tag operations, accept later pushes, and can be removed (§2.6). Use them when migrating or hosting third-party repositories.
- An old ImportRepo's `refs/libra/traces` is hidden from ordinary code refs and is never selected as the code `HEAD`; a repository with only that legacy ref has an unborn code `HEAD`.
  - **Polluted refs.** If a code ref descends from a legacy traces commit, ordinary reads isolate that ref while clean refs remain discoverable; an explicit request for its commit returns 409 `trace_history_in_code`. A maintainer with code push rights can explicitly delete or reset the polluted ref through receive-pack. Only callers that pass the push permission check see that ref in receive discovery; standard Git clients cannot discover the hidden legacy traces ref's old value for updates.
  - **Ordinary clone/fetch.** Ordinary code clone/fetch builds the requested closure in the current authorized code view, accounting for legal haves and negotiated shallow/filter options. Traces-only objects are not included merely because they share storage; content shared with code may remain in its legitimate closure. The [traces protocol](./refactoring/traces.md#6-普通代码-clone-与旧-git-traces) defines the exact object and tag boundaries.
  - **Read budgets.** The legacy view returns 413 `response_budget` when its published code-ref/tag, commit, or authorized-object limits are exceeded, and 503 `query_timeout` when the read budget expires or a database read fails. For ImportRepos without a legacy traces ref, ordinary code advertisement uses a limited ref read in place of the previous read, while fetch authorisation adds a ref read. At 4098 refs or more, a named lookup and a full ref read may also be needed. Those read views have a 10-second budget and return 503 `query_timeout` on timeout or database read failure. A database read failure in receive advertisement also returns 503.
  - **Data integrity.** A missing ancestor or non-commit branch tip rejects the repository with 409 `object_integrity`; repair the data before retrying.
- The shipped storage-only service has no Web UI or Change List (CL). Its OpenAPI document omits CL, issue, reviewer, and user routes.
- On Monorepo paths, Git pushes and product API writes share the same write queue and path-tip authority; edit/save inside a live ImportRepo writes that repository directly, see §4.1. The [architecture guide](./architecture.md) describes the write path.

## 2. Git client operations

### 2.1 Smart HTTP: clone / fetch / push

Git smart HTTP (`info/refs`, `git-upload-pack`, `git-receive-pack`) is mounted under the repository path and supports sub-path clones. See the [Deployment Guide](./deployment.md) for local Compose endpoints:

```bash
git clone http://127.0.0.1:9000/project
git fetch && git reset --hard origin/main   # client alignment after a trunk push
```

Push behavior in trunk mode (Monorepo paths; for ImportRepos see §2.6):

- Push to `refs/heads/main`; pushes to other branches and Git-client tag writes are rejected on Monorepo paths.
- A single-commit push lands unchanged. A push containing multiple commits is squashed into one commit on `main`. Afterward, run `git fetch && git reset --hard origin/main`; otherwise, the next push may be rejected as non-fast-forward.
- Push to a repository subpath. Pushing from the root path `/` is unsupported in storage-only mode.

The protocol endpoints and write surfaces are listed in the [Architecture Guide](./architecture.md).

### 2.2 SSH: read-only code and traces admission

Storage-only **does not expose SSH receive-pack for ordinary code repositories** (`git.ssh_receive_pack=false` remains mandatory; omitting it refuses startup). Ordinary code SSH supports clone, fetch, and pull. With traces enabled, a TraceRepo has a limited command-admission exception only after credential binding, owner, and project-write checks, as described in §5.3; SSH receive-pack and upload-pack transfer scoped traces over the same authorized data model. See the [Deployment Guide](./deployment.md) for ordinary-code authentication modes.

SSH public-key authentication checks that the declared algorithm matches the actual signature algorithm. For example, a request declaring `rsa-sha2-512` with a SHA-1 signature is rejected; matching RSA-SHA2-512 authentication remains supported. Existing standard OpenSSH key storage, reload, and public-key fingerprint interfaces remain unchanged. This dependency update does not enable SSH agent service or forwarding. See the [protocol document](./refactoring/protocol.md#ssh-dependency-security) for upstream security fixes and key compatibility.

### 2.3 Push auth: token or none

Ordinary-code write surfaces (Git receive-pack, LFS batch/lock writes, product API writes) share `git.push_auth`:

- `token`: HTTP Basic takes only the password (= the token secret); the username is ignored. `paths` prefixes authorize on component boundaries.
- `none`: credential-less writes, only for controlled networks (loopback / Unix socket / intranet front); the HTTP ImportRepo removal endpoint is the exception and answers 403 to every valid request under `none` (see §2.6).

See the [Deployment Guide](./deployment.md) for token setup, credential injection, and security guidance; this guide does not reproduce token values. Traces separately checks a verified credential, principal binding, and target authorization; `push_auth=none` does not remove those checks.

### 2.4 Object format

`[monorepo].object_format` defaults to `sha1`, which works with standard Git clients. The `sha256` and `blake3` formats are Libra extensions and require the Libra client; standard Git interoperability is not supported for those formats. Configuration options are listed in [`config.toml`](../config/config.toml).

### 2.5 Monorepo path policy and first use

This section is the single authoritative description of creating a new path in the monorepo; the Quick Start, the README and the initialization manual link here.

**Allowed roots.** The first-level directories listed in `[monorepo].root_dirs` (values in [`config/config.toml`](../config/config.toml), shape rules in the [Configuration Guide](./configuration.md)) are the allow-list for creating paths: a new path can only be created under one of them; `.view` and `.filter` are exact-case reserved names and cannot be first-level directories. Paths under `import_dir` (default `/third-party`) are ImportRepos (see §1); a Git push creates them directly and this section does not apply; §2.6 covers their updates and removal. Adding a first-level root requires a config change and a restart; the new root is then still missing from the root tree, and only a push that adds commits on top of existing history can create it, because provisioning and product writes never land at `/`.

**First push to a new path.** If the path already exists (it was pushed, provisioned or written through the API), push as described in §2.1. If it does not exist yet, trunk mode handles the push as follows; both path-policy rejections in the table stay the same on a verbatim retry:

| Case | Result | Next step |
|---|---|---|
| The path is not under any allowed root | Rejected with `MONO_PATH_NOT_ALLOWED`, listing the allowed roots | Use a path under one of the roots; for a new root see "Allowed roots" above |
| The path is under an allowed root and the pushed history starts from nothing (e.g. the first commit after `git init`), or is another path's history pushed unchanged | Rejected with `MONO_PATH_UNINITIALIZED`, naming the provisioning command | Provision the path as below, clone it, commit on top and push; for a new root that is not in the root tree yet see "Allowed roots" above |
| The path is under an allowed root and the push adds at least one commit on top of a commit the server already has (e.g. committing in a clone of another path) | Accepted and created | After the push, run `git fetch && git reset --hard origin/main` to align |

In the second and third cases the new path advertises no refs, so Git sends the whole source history: if it carries more than `[monorepo].max_push_commits` (default 250) commits, the push is rejected with that limit (no path-policy code; a verbatim retry may show a different text). Provision the path instead under an existing root; a root added after initialization cannot be provisioned, so clone a path with a short history, commit on top and push that to the new root.

**Provisioning a path.** Provisioning only creates the directory (one `.gitkeep` commit) and is safe to repeat:

- CLI: `mega2 path provision --server <URL> <PATH>`. It reads the push token only from the environment variable `MEGA2_TOKEN` (omit it under `push_auth=none`) and reads no config file. On success it prints `created <path> (<commit>)` or `already exists <path>` and exits 0; when the server refuses, it writes the error text to stderr and exits 1.
- HTTP: `POST /api/v1/path/provision` with body `{"path": "<PATH>"}`; authentication, status codes and the response shape are in the runtime OpenAPI (§4.4) and in the contract page [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md) (Chinese).

After provisioning, `git clone <URL><PATH>`, commit on top and push. Product writes (§4.1) under an allowed root that is already in the root tree create the path themselves and need no provisioning.

**Error codes.** Path-policy error texts start with a stable code, so clients can branch on the code before the colon; the exact text format, HTTP status and where each code occurs are in the [error model](./errors.en.md) (Chinese). The four codes and what to do:

- `MONO_PATH_NOT_ALLOWED`: use a path under an allowed root (provisioning, and product writes where no ImportRepo is live, also return it for paths under `import_dir`).
- `MONO_PATH_UNINITIALIZED`: provision the path first.
- `MONO_PATH_INVALID`: use a canonical path (absolute, no `.` / `..`, repeated or trailing `/`); a path beginning with `.view` or `.filter` also receives this code from provisioning, product writes, and trunk pushes that create the path.
- `MONO_PATH_CONFLICT`: a component of the path is a file; choose another path (returned only by provisioning, through the API or the CLI).

### 2.6 ImportRepo lifecycle

This section is the authoritative description of how ImportRepos are updated, removed and retained, including the operator CLI `mega2 import-repo remove`. ImportRepos live under `[monorepo].import_dir` (default `/third-party`); the [initialization manual](./manual/monorepo-init.md) explains how `import_dir` classifies paths.

**Creation and later pushes.** A push to a path under `import_dir` that does not exist yet creates an ImportRepo and mounts it in the Monorepo root tree. The path must lie strictly below `import_dir`: the server rejects a push to `import_dir` itself with a 400 `IMPORT_REPO_PATH_INVALID`, which the Git client shows only as `The requested URL returned error: 400`. From then on the ImportRepo is an ordinary Git repository that you can keep updating: creating, updating and deleting branches and tags, and `--force` non-fast-forward updates, are all accepted. Later pushes only update refs and add no commit to the Monorepo root tree, so the squash and the `git fetch && git reset --hard origin/main` alignment step of §2.1 do not apply to ImportRepos.

**Concurrency and failure granularity.** Every ref update in a push is conditional on the value the server advertised: if another push or API write changed the ref after the advertisement, that update is rejected with `IMPORT_REPO_STALE_REF` (more often, the Git client rejects the push with `fetch first` before sending it): get the ImportRepo's latest refs (for example `git fetch mega2`), merge or rebase, and push again, or use `--force` when you mean to overwrite; a conflicting tag has to be resolved on its own. The product API's `edit/save` writes the default branch directly without this check and can overwrite a concurrent push (§4.1). Within one push, tags are written one by one and succeed or fail independently; all branches are written as one batch, and if the batch fails every branch reports the same reason and none of them moves. The push report always starts with `unpack ok`; the server does not support `git push --atomic`. The full text, HTTP status and occurrences of each error code are in the "ImportRepoError" section of the [error model](./errors.en.md) (Chinese).

**Nested ImportRepos.** Pushing a parent path first and then a child path below it works, and the parent can still be updated afterwards (except when the parent is a legacy mount from before the upgrade with no mount-provenance record, see "Compatibility" below). In the reverse order, when a child already exists, the parent's branches are rejected with `IMPORT_REPO_PATH_OCCUPIED`. Children must be removed before their parent; otherwise removal is rejected with `IMPORT_REPO_HAS_CHILDREN`.

**Removal.** Removal detaches the ImportRepo from the service: it deletes the repository record and its refs, removes the mount this repository owns from the Monorepo root tree (with a root commit `Remove ImportRepo <P>`; mount content that is not its own stays, see "Compatibility" below), and then sweeps the repository's commit, tree, blob and tag metadata in batches. After the detach, clone and fetch of the path return 404.

**Pushes in flight.** For a push still in progress when the detach commits, the refs it has yet to write are rejected with `IMPORT_REPO_REMOVED` and its branches do not land (tags are written one by one; a tag written before the detach belongs to the old repository and is swept with it); a push that starts after the detach — even while the sweep is unfinished — imports the path as a new repository.

**Trace targets.** The detach transaction also deactivates an active trace target whose path and backing import repository match this ImportRepo, and records a binding generation one higher than before. A new ImportRepo at the same path gets a new target UUID. Resuming an older cleanup does not change that new target. Product create, delete, and move under an import directory still return 409 and do not create a target.

There are two entry points that use the same cleanup mechanism:

- HTTP `POST /api/v1/import-repo/remove` (§4.6): requires `git.push_auth = "token"` and a token that covers the path (§2.3); deployments with `push_auth = "none"` get 403 for every valid removal request (a malformed body or path is answered first with 400 / 422). Request fields, outcomes (`removed` / `pending` / `absent`), the continuation protocol and error codes are in the "ImportRepo 叶子清理" section of the contract page [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md) (Chinese).
- The operator CLI `mega2 import-repo remove`: runs on the server with the service's own config, for deployments such as `push_auth = "none"` that cannot use HTTP removal; being able to read the service's config and the database credentials in it is the authorization.

For both entry points `absent` means the path has no unfinished cleanup left, and so does the CLI's `removed` (a run drains the path's other cleanups before it finishes); the HTTP `removed` only guarantees that the cleanup the request refers to is complete, and older unfinished cleanups of the same path may remain for later requests (see the contract page).

**Operator CLI.** On a Compose stack, run it inside the mega2 container (the image sets `MEGA_CONFIG`; use the same `-f` / `-p` as when the stack was started). On a bare-metal deployment, use the service's config file, `--profile` / `MEGA_PROFILE` and `MEGA_*` environment variables (for example a database URL injected through the environment), and put `--config` before `import-repo`:

```bash
docker compose -f <compose file> [-p <project>] exec -T -e MEGA_LOG__PRINT_STD=false mega2 mega2 import-repo remove --path /third-party/<repo> --yes
mega2 --config /etc/mega2/config.toml import-repo remove --path /third-party/<repo> --yes
```

- Prerequisites: version 0.40.11 or later; the service is running (it reclaims write-queue rows an interrupted run leaves behind); the same image or binary as the service — a binary whose schema does not match the database is refused, and the command never migrates the database. Only storage-only deployments are accepted (`git.push_auth` is `token` or `none`). The config must be named with `--config` or `MEGA_CONFIG`; no default config is generated. For this run, `redis.url` and the S3 credentials must be literal values (`vault://` references are refused; override them with `MEGA_REDIS__URL`, `MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID` and `MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY`); the command never opens the vault. Before running alongside the service, inventory assigned fixed IDs. Reserve a different unused ID in `48..=63` for each `import-repo remove` job and set `MEGA_ID_GENERATOR_WORKER_ID` only in that command’s environment. Each fixed ID needs an exclusive Redis lease. An empty value, an invalid ID, a conflict or unavailable Redis prevents startup. Leaving the variable unset selects the dynamic pool `0..=47`. Exhaustion fails without a hash fallback. Without `--yes`, nothing is done. [Database admission](deployment.md#snowflake-id-allocation) precedes cleanup and audit writes. Deletion never starts if the cutover marker, generation or lease checks fail.
- Output: the last line of stdout is the outcome line, with control characters in the path escaped; when logs go to stdout (`MEGA_LOG__PRINT_STD=true`), the lines before it are logs. With exit codes 1 and 2 there is no outcome line and stderr gives the reason; with exit codes 3 and 130, stdout has the outcome line and stderr explains it.
- Ctrl-C: the 130 rows below apply when the CLI runs in the foreground directly. Under `docker compose exec -T`, Ctrl-C only ends the Compose client (which exits 130 with no outcome line) while the command in the container keeps running to the end: do not rerun right away; confirm it has finished as described below, then check the ledger.

| Outcome line / situation | Exit code | Meaning and next step |
|---|---|---|
| `removed <P> (repo_id=R, cleanup_id=C)` | 0 | Detached and fully swept. When the path has no live repository and only unfinished cleanups remain, R and C can refer to an earlier removed repository |
| `absent <P>` | 0 | This path has neither a live repository nor an unfinished cleanup. `--path` matches the stored repository path exactly as given: it does not strip `.git` (a Git URL does) and does not correct spelling, so before running, look it up with the `psql` form under "Checking the ledger" below, `SELECT id, repo_path FROM git_repo WHERE repo_path = '<P>'`, and confirm the path and repository id |
| `pending <P> (repo_id=R, cleanup_id=C)` | 3 | Detached, sweep not finished (`--max-rounds` reached, 1000 rounds by default, or a failure after the detach); continue with `--cleanup-id C` |
| `interrupted <P> (repo_id=R, cleanup_id=C)` | 130 | Interrupted with Ctrl-C after the detach committed; continue with `--cleanup-id C` |
| `interrupted <P>` | 130 | Interrupted with Ctrl-C before a cleanup was recorded; the repository is unchanged, rerun the same command; if stderr says the ledger could not be read, see below |
| stderr gives the error (for example `<CODE>: …`, `import-repo remove: …`, `Other error: …`, `Database error: …`) | 1 | No cleanup was recorded by this run: act on the error code (for example, remove the children first for `IMPORT_REPO_HAS_CHILDREN`) or fix the prerequisite and rerun; if the ledger could not be read, see below |
| Usage error such as a missing `--yes` | 2 | Nothing was done |

- Continuing: `--cleanup-id <C>` (with the same `--path`) only continues sweeping that ledger row and never detaches a live repository, so it is safe even after the path was pushed again; rerunning without `--cleanup-id` detaches whatever repository is live at that moment, including one imported in the meantime. Once the primary cleanup is complete, a run also sweeps the path's other unfinished cleanups from the ledger (with `--cleanup-id`, possibly newer rows too), again without detaching any repository; a run that ends `pending` may leave those rows untouched.
- Ledger could not be read: after a failure or an interrupt, the CLI reads the cleanup ledger to print a continuation handle; if stderr says the ledger could not be read (exit 1, or 130 with an outcome line without ids), the detach may have committed, so check the ledger as described next before continuing or rerunning.
- Checking the ledger: if the process received `SIGTERM` (immediate exit 143, possibly without printing a resume handle), was terminated by `SIGHUP` or `SIGKILL`, crashed, or got Ctrl-C under `exec -T`, first confirm the command has finished (on a Compose stack, `docker compose -f <compose file> [-p <project>] top mega2` shows whether `mega2 import-repo remove` is still running in the container), then query the path's cleanup ledger (the evaluation stack's database user and name are both `mega2`; other deployments use the database from the service's config):

  ```bash
  docker compose -f <compose file> [-p <project>] exec -T postgres psql -U mega2 -d mega2 -c "SELECT id, repo_id, state FROM import_repo_cleanups WHERE path = '/third-party/<repo>' ORDER BY id"
  ```

  Continue each row whose `state` is `detached` with `--cleanup-id <id>`; no `detached` row means no cleanup is unfinished. If the path still clones, it may be the original repository (the detach never committed) or a repository imported again in the meantime; check first (for example, its latest commits) before deciding to rerun, since a rerun detaches whichever repository is live.

**Retention.** Removal deletes metadata: the repository record and refs, the mount it owns in the Monorepo root tree, and the repository's commit, tree, blob and tag rows (the latter are swept in rounds, so a large repository can take several). Blob bytes in object storage are kept; the server has no garbage collection. The cleanup ledger `import_repo_cleanups` and the audit log (`kind = import_repo.remove`) are kept permanently and record the requester: the token name for HTTP, `operator-cli` for the CLI. Removal cannot be undone; pushing the same path again imports it as a new repository (a new `repo_id`). Known limitations are listed in the "ImportRepo 叶子清理" section of the contract page (Chinese).

**Compatibility.** Existing ImportRepos accept later pushes without any data migration: a legacy mount whose mount point holds only `.gitkeep` and whose repository has at least one branch gets its mount-provenance record filled in by the next push that creates or updates a branch. Two other legacy shapes reject pushes that create or update a branch with `IMPORT_REPO_PATH_OCCUPIED` (tag pushes and branch-delete-only pushes are not affected):

- A parent mounted before the upgrade that already has a nested child ImportRepo, in this order: (1) back up (`git clone --mirror`) and remove the children; (2) push a branch create or update to the parent, which records its mount (with nothing new to push, push a temporary branch and then delete it); (3) only then push the children back. Pushing a child back before step 2 gets the parent rejected again.
- A legacy mount without any branch: removal deletes only its records and leaves the placeholder directory in the root tree, so the path still cannot be imported afterwards; use another path. Until a legacy mount has its provenance record, do not delete all of its branches with a delete-only push, or it ends up in this shape.

The cleanup ledger table is created by the automatic database migration on upgrade; from 0.40.4, upgrades also normalize existing ImportRepo alias paths, see section 9.2 of [`deploy-trunk.md`](./deploy-trunk.en.md) (Chinese).

### 2.7 View URLs (read-only)

For enablement and registration, see the `[views]` entry in the [Configuration Guide](./configuration.md) and the views operations section of the [Deployment Guide](./deploy-trunk.en.md). HTTP and SSH can clone and fetch `/.filter/<filter_id>.git`, `/.view/<name>.git`, and `/.view/<name>@<version>.git`. The unversioned named URL is for human browsing; agents and automation must use `@version`. Views are not a read security boundary; read authorization is the same as for `/<path>.git`.

View history is projected from the repository beginning. Commits have different hashes from `/<path>.git` even when file contents match, so do not mix these URLs in one remote. Creating a new version replaces the history served by the unversioned named URL. Existing clones may see a non-fast-forward fetch and should be cloned again.

View URLs are read-only: HTTP push returns 403; SSH push returns one line, `ERR view URLs are read-only`. Over HTTP, `--depth` with v0 or v2, and `--filter` with v2, return 400 and git reports `RPC failed; HTTP 400`. V0 does not advertise filter, so git ignores `--filter` and performs a full clone. SSH rejects depth and v2 filter too, but currently writes plain `error: …` text, so git may only report a protocol error.

When a view is not ready, HTTP returns 503 with `Retry-After`; SSH returns `ERR view <filter_id> unavailable: <reason>` and exits with code 75, while git stderr contains `remote error: view <filter_id> unavailable`. Retry later.

## 3. Large files: LFS

- **Git LFS (standard)**: endpoints `/info/lfs` and `/api/v1/lfs` work with standard `git-lfs` clients. LFS writes use the same `git.push_auth` setting as Git receive-pack; see the [Deployment Guide](./deployment.md) for authentication modes.

## 4. HTTP API usage

The base URL is the HTTP service listen address. Write endpoints authenticate via `git.push_auth`: missing/bad credentials get 401, path-scope violations get 403 (same as the Git write surface).

### 4.1 Product writes (directories and files)

`POST /api/v1/create-entry`, `POST /api/v1/delete-entry`, `POST /api/v1/move-entry`, and `POST /api/v1/edit/save` write files and directories. On Monorepo paths, the path tip advances through the same write queue used by `git push`. Product writes inside a live ImportRepo are handled by that repository: `edit/save` writes the default branch directly, without the write queue and without the ref check a push makes; create, delete, and move are not supported and return 409. A successful response carries `cl_link: null` (no CL is created), and a same-stack `git clone` or `git pull` can read the committed content immediately. Index-backed browse results may take a short time to catch up after a write. The runtime OpenAPI document describes request fields and response schemas.

### 4.2 Tags API

Monorepo paths forbid Git-client tag pushes, so tags are managed through this entry point (ImportRepos can also push tags directly from Git clients, see §2.6):

| Operation | HTTP |
|---|---|
| Create | `POST /api/v1/tags` |
| List | `GET /api/v1/tags/list` (GET-only; `POST` returns 405) |
| Get | `GET /api/v1/tags/{name}` |
| Delete | `DELETE /api/v1/tags/{name}` |

Create and delete requests authenticate through `git.push_auth`; list and get requests do not require authorization. The runtime OpenAPI document describes request fields and response schemas.

### 4.3 Read-only browsing

`GET /api/v1/status`, `GET /api/v1/file/blob/{object_id}`, `GET /api/v1/file/tree`, and the blob / tree / blame preview read paths remain available; read authorization follows `git.anonymous_access`. The full path list is the runtime OpenAPI (see §4.4); this guide does not duplicate the endpoint table.

### 4.4 OpenAPI and Swagger UI

- Machine-readable contract: `GET /api/openapi.json` (under storage-only it truthfully omits CL / issue / user routes).
- Interactive docs: `/swagger-ui`.

### 4.5 Error contract

Error types and HTTP status mapping are centralized in `crate::common::errors`.

### 4.6 ImportRepo removal

`POST /api/v1/import-repo/remove` detaches and sweeps one ImportRepo under `import_dir`; it is mounted only in the storage-only morphology. It requires `git.push_auth = "token"` and a token that covers the path; with `push_auth = "none"` it answers 403 to every valid request, so use the operator CLI `mega2 import-repo remove` instead. Removal semantics, retention and continuation are in §2.6; the request and response contract is in the "ImportRepo 叶子清理" section of [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md) (Chinese).

## 5. Optional service surfaces

Both mounted surfaces require storage-only mode and their own config switch. If either condition is missing, the route is not mounted and returns 404; enabling either switch outside storage-only mode prevents startup. Traces HTTP Git is controlled separately by `[traces].enabled`; configure the deployment identity, credential bindings and target permissions before enabling it.

- **OCI Distribution `/v2`**: mounted when storage-only and `[oci].enabled=true`; serves as a container registry (docker login accepts a push token or a Mono access token; there is no separate token service — static tokens are checked first and `/v2` accepts `access_token` on a miss. With push_auth=token, a user token reads and writes only a repository whose first path segment equals its username). See the [Deployment Guide](./deployment.md) for enablement and usage.
- **Legacy Agent Session Capture `/api/v1/agent-capture`**: retired, including its `[agent_capture]` configuration; a configuration that carries the section or a `MEGA_AGENT_CAPTURE__*` environment variable is explicitly rejected at startup (fail-closed). The 12 legacy HTTP routes are no longer mounted in any profile and no longer appear in the runtime OpenAPI document. Agent history is uploaded through scoped traces Git (`refs/libra/traces`) and queried through `/api/v1/traces`. See the [traces protocol](./refactoring/traces.md).
- **Traces archive**: `[traces].enabled` stays `false` in the sample profiles. Turning it on requires an operator UUID in `server_id`; mega2 does not mint that id at startup. This switch controls scoped traces entry points: HTTP Git is described in §5.2 and SSH identity, discovery, and Git transfer in §5.3.
  - **Errors.** HTTP traces failures use stable codes: missing authentication is 401 `unauthenticated`; an unknown or unauthorized scope is 404 `unknown_scope`; a bad parameter or cursor is 400 `invalid_parameter` or `invalid_cursor`; `unsupported_schema`, `invalid_capture`, `object_integrity`, and `trace_history_in_code` are 409; `response_budget` is 413; `query_timeout` and `search_unavailable` are 503. The error text does not include an object key or transcript body.
  - **Rebinding a target.** A named maintenance operator moves an existing target with `mega2 --config <existing-config> traces rebind-target --target <UUID> --path <canonical-path>` (`MEGA_CONFIG` may name the config instead). The path must already be canonical and must already be a directory. A missing target, a non-canonical path, or a missing directory does not write. The command does not generate a default config, and a config found only in the working directory is refused.
  - **Publication rechecks.** HTTP publication rechecks, in that same database transaction, that the credential is still active, the target is still active on the authorized path, the binding generation is unchanged, and the caller still has write permission on the current path. Retiring the credential or rebinding the target while the pack is unpacked rejects the publication and leaves the tip, membership, and journal unchanged. A missing credential is `unauthenticated`. Every other failed recheck is `unknown_scope`.
  - **Cedar snapshot.** A Mono account write check reads the process's current Cedar snapshot during that transaction. A snapshot copied before unpack does not grant the publication, and a missing or dirty snapshot is rejected. `off` does not grant that write. `shadow` follows the current Cedar decision and does not turn a code-push shadow allow into a traces write. See the [Configuration Guide](./configuration.md).
  - **Checkpoint validation.** When a published checkpoint manifest declares resources, mega2 checks each part's path, OID, Git type, and `byte_len` in the declared order, plus the total resource length and content hash. Any mismatch marks that checkpoint invalid and does not delete the archived objects. Metadata schema 2, manifest schema 1, and lifecycle schema 2 are the recognized capture schemas. Any other schema stays archived and is marked unsupported. `created_at` is Unix seconds, not milliseconds. `Libra-Parent-Commit` is stored only as a code-link string and is not a Git parent.
  - **Search index repair.** For a controlled GIN recovery, run `mega2 --config <existing-config> traces search-index --action inspect --descriptor-file <path>` and then `--action repair --execution-timeout 1800` with `MEGA2_TRACES_PG_ADMIN_URL` pointing at the target database. The timeout must be between 60 and 7200 seconds. Repair builds a missing index or rebuilds an exact own invalid index; it never drops an unknown or mismatched object.
  - **Keyset indexes.** `mega2 --config <existing-config> traces storage prepare-indexes` builds `trace_object_visible_keyset` on `trace_object (stream_id, hash_kind, oid)` and `trace_ref_update_journal_keyset` on `trace_ref_update (stream_id, ref_sequence)`. Text columns use `COLLATE "C"`. The command uses its own database connection, sets `lock_timeout` to 30 seconds and `statement_timeout` to 1800 seconds, and drops only an INVALID index of those two names before rebuilding it. Other indexes stay in place. It does not migrate the schema. A failure leaves the legacy tables readable.
  - **Maintenance begin.** `mega2 --config <existing-config> traces storage begin --maintenance-id <ID>` records the journal and visible watermarks in the same transaction that moves legacy storage to importing. Both keyset indexes must already be valid. The maintenance id is stored with that generation. Lock wait is limited to 30 seconds and the scan to 1800 seconds. Production begin stays closed until a later release.
  - **Maintenance abort.** `mega2 --config <existing-config> traces storage abort` returns importing or ready storage to legacy. It takes the same table locks as begin, then clears this round's watermarks, import cursors, and recovery record. Typed rows and legacy objects stay. Active storage cannot abort. Lock wait is limited to 30 seconds and the statement to 1800 seconds.
  - **Historical import.** `mega2 --config <existing-config> traces storage import` copies visible historical objects into typed rows. Process startup does not run it. All six limits are required and have no defaults: `--wal-increment-limit` (bytes), `--archive-delay-limit` (seconds), `--data-probe-id`, `--data-free-floor` (bytes), `--sample-max-age` (seconds), and `--orphan-threshold` (typed blob rows that have no visible membership). A missing flag refuses the command before import starts. Only membership rows with `visible = true` are copied, and membership and `visible` stay as they were. Each page commits its typed rows and its cursor rows in one transaction. A capacity stop, a corrupt object, a tag, or a missing old key leaves the cursor at the last committed page.
  - **Historical verify.** `mega2 --config <existing-config> traces storage verify` checks every visible member in pages. Commit and tree typed bytes must match the old object key. A blob witness must match the body size, and the body is hashed again as that type and size. Membership stays unchanged. `--read-only` only compares and leaves storage state unchanged. A failed identity check does not move storage to ready. An empty inventory is accepted only when the visible source count is zero. On active storage, `--read-only` reads commit and tree bytes from `trace_git_object` and does not require an old object key for objects written after activation; it rehashes each typed commit/tree and each blob body, prints invisible orphan blob counts grouped by stream, and compares an optional recovery-replica visible digest with the sealed backup value.
  - **Ready recheck.** After that historical verify succeeds without `--read-only`, the ready gate locks the same maintenance tables as begin. It recomputes the journal watermark and accepts the move only when that watermark and its count still equal the values recorded at begin, and when the visible digest and count equal the verify result. The match moves importing storage to ready in that transaction and keeps the watermarks. A mismatch leaves importing. `--read-only` does not enter ready. On ready storage, `--read-only` repeats the historical comparison and leaves the state unchanged. A verify without `--read-only` is rejected while storage is ready or active, and the state stays.
  - **Admission set.** `mega2 --config <existing-config> traces storage admission set` writes the single admission row. It requires the in-flight byte limit, an explicit `--archive-gate open|closed`, the instance limit, WAL and data coefficients, external WAL and data bytes, and the four fixed per-publish/per-object costs. An open gate also requires a positive `--archive-delay-limit`; a closed gate accepts a null delay. Missing assumptions, negative fixed costs, a zero instance limit, or a coefficient below one are refused. The row is created when absent. `--wal-reflected-bytes <BYTES>` is an operator statement that the WAL directory has reflected the recorded unconfirmed bytes; it clears the WAL unconfirmed count and records the seen directory bytes without reading the directory and without changing data unconfirmed bytes. `traces storage admission reconcile` deletes expired reservation rows and subtracts each row's counted bytes once. The same `set` accepts `--data-volume-margin`, `--wal-volume-margin`, `--data-probe-id`, `--wal-probe-id`, and `--probe-fresh-seconds`; a zero margin is legal and only means the operator added no low-water mark. A volume-only write updates an existing row and never creates one. After activation, missing fresh data-volume and WAL-volume samples make TypedV2 publishes fail closed with `admission_rejected`.
  - **Activate.** `mega2 --config <existing-config> traces storage activate` runs the activation transaction. It requires the admission singleton, fresh data and WAL samples, both volume margins, the in-flight limit, and the five assumption values. The production build refuses while the typed write mode is `LegacyOnly`. A refusal leaves the state `ready`.
  - **Recovery record.** After storage is ready, `mega2 --config <existing-config> traces storage record-recovery --maintenance-id <ID> --evidence-fd <FD> --source-digest <HEX> --db-backup-digest <HEX> --object-backup-digest <HEX>` writes this generation's journal and visible watermarks together with the two backup digests the operator supplies. It does not activate storage and it does not change the storage state. The receipt is the bytes of the already-open `--evidence-fd`. Those bytes must be UTF-8, their SHA-256 must equal `--source-digest`, and they must contain three non-empty lines: `continuous-archive:` or `point-in-time-recovery:`, `rpo:`, and `restore-drill:`. A digest that does not match, a receipt missing one of those lines, a state other than ready, an evidence descriptor that cannot be opened, or a maintenance id that is already recorded writes no success row and leaves the state unchanged. This command does not produce a backup.
  - **In-flight typed bytes.** Counting an in-flight typed object adds the commit or tree payload length to `reserved_bytes` on the admission singleton and writes that same number to `counted_bytes` on `trace_typed_reservation`. The reservation key is the stream, the idempotency key, and the object id. While that row remains, a repeat does not add again. `expires_at` is the write time plus `TracesProtocolLimits::INGEST_TIMEOUT_SECONDS`. A blob body is not counted. An object that is already visible does not increase the total. A failed count leaves no reservation row and does not change the import cursor.
  - **Import page stop.** Before the next import page, mega2 compares WAL growth, archive delay, database-volume free bytes, and the number of typed blob rows without a visible membership with the six limits the caller passes. It does not invent defaults. The WAL limit is not the page's byte count. The volume statement is `SELECT free_bytes, used_bytes, sampled_at, volume_id FROM mega2_volume_sample($1)` with only the data-volume probe id. That statement does not read the application host disk. A missing reading, a `volume_id` that differs from the probe id, or a `sampled_at` older than `--sample-max-age` seconds stops at the committed cursor. `free_bytes` below `--data-free-floor` also stops; once free bytes are back at that floor, import continues from the same cursor. More orphan rows than `--orphan-threshold` does not start a new page. A missing object-store free-space reading does not stop the page. In-flight reservation bytes are not an orphan count.
  - **Filters.** Capture filters match `agent` by `metadata.agent_kind` verbatim and `code_commit` by the code-link string. `since` and `until` are RFC3339 timestamps normalized to UTC with `[since, until)` semantics; a reversed interval is rejected. A session is included when any of its checkpoints matches, and sessions are ordered by the newest matching checkpoint first.
  - **Capability limits.** The capability limits `max_object_bytes`, `max_metadata_bytes`, `max_manifest_bytes`, `max_pack_bytes`, `max_decoded_bytes`, `max_objects`, `max_new_commits`, and `max_delta_depth` are projected only from the fixed `TracesProtocolLimits` constants, not from operator configuration. The same DTO also carries `max_tree_depth`, `ingest_timeout_seconds`, `metadata_limit_default`, `search_limit_default`, `text_bytes_default`, `metadata_limit_max`, `search_limit_max`, and `text_bytes_max`, likewise projected only from those constants. Query and scan fields `query_bytes_min`, `query_bytes_max`, `response_bytes_max`, `candidate_fragments_max`, `scan_bytes_max`, and `query_timeout_ms` are projected only from those constants too.
  - **Capabilities endpoint.** `GET /api/v1/traces/capabilities` uses the same credentials as traces Git over HTTP and returns `libra-traces/v1`, the configured `server_id`, `http`/`ssh`, `sha1`/`sha256`, and those same 22 limits. When the process index is ready, `search_ready` and `bounded_scan_supported` are true and there is no unavailable reason; when it is unavailable, both are false and the reason is the stable index reason.
  - **Target resolution.** `GET /api/v1/traces/targets/resolve` returns an existing readable target and does not create one. The credential needs an active traces binding; an unknown path, an unreadable path, or an unbound credential is 404. An authenticated request with a missing or non-canonical `path` is 400 `invalid_parameter`.
  - **Stream list.** `GET /api/v1/traces/targets/{target_id}/streams` lists only that target. `source`, `owner`, and `epoch` are exact filters. The default limit is 50 and the maximum is 200. Each item reports `accepted_tip`, `indexed_tip`, and `status` (`empty`, `indexed`, or `index_pending`). An unknown or unreadable target is 404.
  - **Route mounting.** The traces read routes are registered by `api_router::merge_traces` and mounted on both trunk and review only while `[traces].enabled` is true. While disabled they are absent, including from the runtime OpenAPI document.
  - **Projection state.** Read projection state reports `accepted_seq`, `accepted_watermark`, `indexed_seq`, `indexed_watermark`, `index_state`, `unsupported`, `invalid`, `coverage_complete`, and validated `completeness`; an empty result while indexing is behind never reports `complete`, and a redacted-only transcript is never marked `missing_raw`.
  - **Sessions, checkpoints and transcripts.** `GET /api/v1/traces/streams/{stream_id}/sessions` and `GET /api/v1/traces/streams/{stream_id}/sessions/{session_id}` expose the sessions of one stream, use the same read decision as traces Git, and keep the fixed list budget: the default limit is 50 and the maximum is 200. `GET /api/v1/traces/streams/{stream_id}/sessions/{session_id}/checkpoints` and its checkpoint detail route expose the checkpoints of one session with the same read decision and the same fixed list budget. `GET /api/v1/traces/streams/{stream_id}/sessions/{session_id}/checkpoints/{checkpoint_id}/transcript` reads the transcript text of one checkpoint within the fixed byte budget, truncating on UTF-8 character boundaries and returning a continuation cursor.
  - **Search.** A keyword search matches literally: the query is compared byte for byte after ASCII letters are folded, `%`, `_` and `\` are never treated as wildcards, and a query longer than 256 UTF-8 bytes is rejected. The capabilities response also reports the search readiness: `search_ready` and `bounded_scan_supported` are true when the process index is ready, and `cjk_index_supported` is measured from the deployed locale.
  - **Paging snapshot.** A paged query pins the accepted and indexed watermarks when it starts, and its cursor keeps that snapshot, so a later page reads the same results even when a new push arrives. The coverage verdict is taken at the pinned snapshot: it reports separately whether the scan read the whole scope and whether the index caught up, so a later push does not change it.
  - **Response budgets.** The read surfaces share one budget: search returns 20 results by default and at most 100, a body is 16 KiB by default and at most 128 KiB, and a whole JSON response is at most 1 MiB. An over-budget response is rejected whole, so the JSON a client reads is always valid.
  - **Search route.** `GET /api/v1/traces/streams/{stream_id}/search?q=...` runs the keyword search: each hit carries one representative piece of evidence with an occurrence count, and the page reports whether it covered the whole scope.

**HTTP disabled guard.** When `[traces].enabled=false`, HTTP GET/POST requests entering the root `.traces` reserved namespace return HTTP 404 with the JSON error message `traces locator not found` before application authentication, request decompression, or reading the request body. This covers discovery, upload-pack, receive-pack, and aliases that enter the namespace after one percent-decoding pass or dot-segment folding. The guard neither checks scope existence nor falls back to ordinary Native/Import repositories. Ordinary code paths that do not enter the reserved root keep their existing dispatch.

**Original URL.** The rule also checks the original URL retained by the server before LFS rewriting: even if an existing code repository has the literal root name `%2etraces`, its `/%2etraces/…` URL returns 404 while traces is disabled because one decoding pass enters the reserved namespace. When traces is enabled, this disabled guard preserves that literal root’s existing dispatch.

**SSH disabled guard.** After the existing connection authentication, SSH checks the literal repository path in exec. With traces disabled, upload-pack/receive-pack paths entering the root `.traces` namespace return `ERR traces locator not found`, exit status 1, and close the channel before protocol advertisement, stdin consumption, or ordinary repository dispatch. SSH paths do not undergo HTTP percent decoding; ordinary nested paths, similar root names, and literal `%2etraces` keep their existing dispatch. Ordinary SSH authentication and storage-only write restrictions retain their existing semantics.

**When enabled.** Enabled HTTP Git uses the authentication and scope boundaries below; SSH identity, discovery, and Git transfer are described in §5.3. See the [traces protocol](./refactoring/traces.md).

HTTP traces supports standard Git v0 push and v0/v2 ref discovery and fetch. A valid credential must pass authentication, principal binding and target authorization before any advertisement or request-body read. Missing or invalid credentials receive 401 with `WWW-Authenticate`; authenticated unauthorized and unknown scopes both receive 404. Discovery for an empty scope creates no database records. SHA-1 and SHA-256 use the scope’s actual object format, and fetch preserves the original object bytes. The [traces protocol](./refactoring/traces.md) defines identities and locator syntax; see §5.3 for the current candidate's `libra-traces-*` extension advertisements. The SSH object data surface remains a separate delivery.

### 5.1 Traces credential maintenance

Run maintenance commands on the server with an explicitly named existing configuration; `MEGA_CONFIG` can also name it. The operator needs access to that configuration's database. Credentials must already exist: pass a name or record ID, never a token or private key. Replace the angle-bracket placeholders below with actual values:

```bash
mega2 --config config/config.toml traces credentials bind \
  --principal '<principal-uuid>' --namespace static_push_token \
  --credential '<configured-token-name>'
mega2 --config config/config.toml traces credentials bind \
  --principal '<principal-uuid>' --namespace mono_account \
  --credential 'ssh-key:<ssh-key-record-id>'
mega2 --config config/config.toml traces credentials rotate \
  --binding '<binding-uuid>' --namespace mono_account \
  --credential 'access-token:<record-id>'
mega2 --config config/config.toml traces credentials retire \
  --binding '<binding-uuid>'
```

Keep the binding UUID from successful output for later rotation or retirement. The command requires the database schema to match the current binary and never runs migrations. The [Traces protocol](./refactoring/traces.md), §2.6, defines credential keys, principals, idempotency, conflicts and retirement; these maintenance commands do not change `[traces].enabled`. The SSH-key example uses the actual ID of an existing stored Mono SSH public-key record. The SSH login, account display name, and fingerprint are not that record ID and do not determine the principal. Never use a token secret or private key as the credential key.

**Website accounts and snapshots.** Enable Cedar enforcement in Website session mode. Run `traces credentials bind --principal <UUID> --namespace web_account --credential <user.id>` with a single session cookie on noninteractive standard input (`name=value`, at most 8192 bytes). Keep cookies out of arguments, environment variables and logs. The callback must return the specified stable user ID. Grant `viewRepo` on the target to `web_<user.id>`. Rotate with the new user's cookie or revoke with `retire --binding <UUID>`. Website bindings allow reads only. Git pushes still require their existing credentials.

Check `snapshot_read_version=2` on `GET /api/v1/traces/capabilities` before browsing projects, streams, sessions and redacted checkpoint transcripts. Retry transient 503 responses with the same cursor. Reopen the resource if the cursor expires. To repair a projection after applying migrations, run `mega2 --config <path> traces rebuild-snapshots --stream <UUID>`. It resumes by default. If validation fails, inspect the archive and journal before using `--restart` to discard the unpublished candidate and verification copy and replay from the beginning. The live generation remains readable until the switch succeeds.

### 5.2 HTTP traces Git

HTTP upload-pack accepts only uncompressed (identity) or gzip request bodies; both the compressed bytes and decoded commands are limited to 64 KiB. Receive-pack accepts only uncompressed bodies. Other encodings or malformed gzip return 400, and exceeding the request budget returns 413. Mono account reads and writes both require valid Cedar authorization; `cedar.enforcement=off` does not grant traces access.

Traces v1 accepts only PACKs without deltas. Set `git config pack.window 0` in the pushing repository, keep objects loose and avoid gc/repack before pushing; `--no-thin` alone does not prevent internal deltas. A delta request is rejected as a whole without publishing a partial ref update. Each push may update only `refs/libra/traces`; deletion and other refs are rejected. The first successful push creates the scope.

Fetch the traces ref explicitly, for example `git -c protocol.version=2 fetch <traces-url> refs/libra/traces:refs/libra/traces`; set the version to `0` to check v0. Ordinary clone selects heads by default and does not establish whether a traces ref exists. Supply the Basic password or Bearer token through credential management; keep real tokens out of URLs and logs.

An upload-pack `want` outside the selected scope returns 404 `unknown_scope` without a PACK. A `have` from another scope is ignored: it is not acknowledged or used as a delta base. The server returns a pack that can be indexed independently for the in-scope `want`.

Receive and fetch have independent capacity limits. A 503 `query_timeout` indicates retryable overload or temporary unavailability; back off before retrying and inspect server capacity. A disconnected transfer or failed PACK checksum is not a successful fetch. See the [Deployment Guide](./deployment.md) for provisioning and occupancy recovery.

**Manifest and preflight.** A legacy Capture purge starts only from a controlled maintenance manifest: the running object-storage backend, the legacy database scopes, every historical deployment location and the operator declaration must all agree, and any unknown location or conflicting source blocks the freeze. See the [traces protocol](./refactoring/traces.md#7-旧-capture-全量清除与接口退场) for the provenance rules. Before any irreversible delete, the whole database is preflighted: every legacy scope across all 12 tables must belong to exactly one authorized owner with a completed receipt, and unknown or unlisted scopes block the run.

**Ownership and fence.** Before the fence is activated, a DBA moves ownership of the 12 legacy tables and the barrier function to a dedicated maintenance role and proves the old app role is a plain role that cannot ALTER the tables or disable their triggers. After ownership preparation, the old app role loses effective INSERT, UPDATE and DELETE on the 12 legacy tables (directly and through PUBLIC), proved by `has_table_privilege` and by a refused write while the fence is inactive. The deployment maintainer then runs the perimeter probe (`scripts/traces_legacy_fence_probe.sh`) against every real backend: the old role's database INSERT and object PUT must both be refused, and a missing fixture or an unexpected success fails the run. The frozen maintenance entry point is `mega2 --config <existing> traces purge-legacy-capture --action fence --journal <UUID> --maintenance-manifest <path>`; activation re-runs the whole-database preflight, is idempotent per journal and, while active, refuses legacy Capture writes with the stable `legacy_capture_fenced` conflict.

**Inventory and deletion.** Inventory runs with `--action inventory`: it enumerates only the manifest's frozen prefixes (the three legacy visibilities plus trusted extras), stores one journal item per object, is idempotent, requires the journal's active fence, and blocks a cloud backend whose native version inventory cannot be proved. Deletion runs with `--action delete`: it removes the frozen inventory objects and advances the journal after each one, so an interrupted run resumes from the first unmarked item. Only frozen manifest prefixes are touched, `traces/` and unauthorized shared prefixes are never addressed, the rescan must find every prefix empty, and the legacy tables are not dropped.

**DROP.** A guarded DROP only accepts a verified completion receipt: the journal must be frozen, its fence active, every inventory object deleted and rescanned empty, every historical location known and the backend fingerprint matching the manifest; a cloud backend whose historical versions cannot be proved and an empty installation without an explicit empty-inventory claim are refused.

**Interop check.** For the two-repository interop check, run `MEGA2_TRACES_INTEROP=1 scripts/traces_interop_smoke.sh --case http` or `--case ssh` `--case agent`, `--case history` or `--case ref-reject` against an operator-provided fixture. The driver performs a real Libra scoped push and explicit fetch, rejects an unauthenticated protocol request (401 with a Basic challenge), and rejects a cross-scope want and a cross-scope delta. A missing fixture value is a failure, never a skip; see the [traces protocol](./refactoring/traces.md#81-双仓互操作-smoke-drivermtr-5869) for the fixture names and exit codes.

### 5.3 SSH traces Git

SSH traces supports scoped Git receive-pack and upload-pack after credential binding and authorization. Use the reserved SSH login `traces`, the same locator and `refs/libra/traces` ref described in §5.2, and a verified key bound to the intended principal. For example, use `git push --no-thin <ssh-traces-url> HEAD:refs/libra/traces` and `git -c protocol.version=2 fetch <ssh-traces-url> refs/libra/traces:refs/libra/traces`; the no-delta PACK rule in §5.2 applies to SSH too. A successful handshake or advertisement alone does not prove an object transfer.

Authorized HTTP/SSH discovery advertises `libra-traces-v1` and `libra-traces-server=<server_id>`. Only an existing scope advertises `libra-traces-scope=<stream UUID>`; a valid empty scope omits it without inventing a UUID. The server ID comes from persistent deployment configuration. The `object-format` and 40/64-digit zero OID width of an empty advertisement follow the SHA-1/SHA-256 format selected by authorized metadata. Protocol v2 discovery is upload-pack/read only. An authorized existing scope advertises its actual traces tip; an empty scope does not invent one. An advertised scope UUID alone does not prove a PACK transfer completed. Ordinary code discovery does not advertise these traces-specific capabilities.

- The reserved SSH login `traces` rejects none-auth. Other logins allowed to read ordinary code anonymously still cannot access traces anonymously. The principal comes from a verified credential and explicit binding, not the login or a same-named Mono account.
- Bind a static push token as `static_push_token / <configured-token-name>` and a Mono SSH public key as `mono_account / ssh-key:<actual-record-id>`. Public-key signature authentication must complete; merely offering a key does not establish an admission identity. An ambiguous fingerprint source, deleted key, or replacement of the source at the same ID rejects further traces commands using the old identity.
- The connection credential is verified and its current source confirmed valid before any scope or target lookup. Every traces command requires an active binding and the corresponding target permission before admission or advertisement: upload-pack requires target project-read permission and permits shared reads by nonowners with that permission; receive-pack on an existing scope requires both scope ownership and target project-write permission. For existing-scope receive, ownership alone is insufficient, as is write permission without ownership. A valid empty scope follows Create write authorization without fabricating an existing owner. A static token must cover the target path. A Mono SSH key without the scoped mapping below uses the current valid Cedar decision for that command: `off` does not grant access, and `shadow` follows the real Cedar decision rather than ordinary code's shadow allow.
- Only a real traces locator that passes these checks receives the limited storage-only TraceRepo receive-pack command-admission exception. Ordinary code and other views do not receive it. The mandatory `git.ssh_receive_pack=false` setting and ordinary-code write denial remain, as do the disabled reserved-root rejection and no-fallback boundary.

**Scoping an SSH key.** In a storage-only deployment with `git.push_auth="token"`, an operator can explicitly scope a saved SSH key using an existing static token. For an actual SSH key record ID `123`, configure a static token named `trace-ssh-key:123`, with a protected token secret and allowed paths such as `paths = ["/project"]`. Use `traces credentials bind` to bind both `mono_account / ssh-key:123` and `static_push_token / trace-ssh-key:123` **to the same principal UUID**.

**Bindings and access.** Both bindings must remain active, and the signature-verified key may read or write traces only within the token's paths. Missing, retired, or differently owned bindings reject access without falling back to Mono Cedar; writing an existing scope still requires its owner. The SSH key client does not send the token secret, but that static token remains usable through the existing HTTP and SSH password authentication, so protect it.

**Paths and changes.** Omitted or empty paths retain the static-token whole-repository scope; list paths explicitly to restrict access. Configuration changes require a restart, and rotation to a different key record ID requires a new token name and bindings. Without this configured name, the existing Mono SSH key Cedar behavior is unchanged; ordinary code SSH does not use the mapping.

HTTP and SSH in the same service process share one receive slot and one separate fetch slot. A disconnect does not establish whether a database commit already in progress completed; check the resulting ref before deciding what to do. The ingest deadline does not guarantee a bound on COMMIT or rollback cleanup.

SSH reports rejection through authentication failure or controlled channel error, exit, and closure. An unknown scope and an authenticated but unauthorized request produce the same controlled ERR without disclosing scope existence. The HTTP status codes in §5 are not SSH handshake statuses. The [Traces protocol](./refactoring/traces.md), §2.6, defines credential maintenance and identity sources.

## 6. Using mega2 with Libra

Mega2 itself has no built-in Web UI (use the open-source [MegaUI](https://github.com/gitmono-dev/megaui) workspace for a browser UI). For terminal usage against a standalone Mega2 server, Libra's `libra mega2 browser` command provides basic remote directory browsing and supported directory and tag operations. These operations do not replace Git client clone, fetch, or push:

```bash
libra mega2 browser
```

The TUI browses remote directories one level at a time and supports creating, deleting, moving, and renaming directories. Its Tag panel lists, creates, and deletes root tags; creating or deleting requires write credentials. It reads remote directory and tag data from Mega2 and does not replace a Git client's clone, fetch, or push. The sha256 / blake3 object formats are likewise only available with the Libra client (see §2.4).

## 7. CLI quick reference

[Automatic registration during first migration](deployment.md#snowflake-id-allocation) applies only to new environments with no prior issuance. Both `authz bootstrap-admin` and `debug storage-smoke` create the full application context. Set `MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER` consistently for these jobs and all service replicas as described in the deployment guide. Migrated databases, `service init` and `import-repo remove` require existing admission records. If you see `marker_missing`, verify the database identity and cutover status first.

Before moving from a pre-v2 release, upgrading after rollback, restoring or cloning, disable scheduling, isolate all legacy instances and drain slots `0..=63` for every database in the shared Redis domain, including legacy processes without leases. Follow the [offline cutover procedure](deployment.md#snowflake-id-allocation) to audit history, recover the first database and join the others in order. Start only after all members are verified.

`service migrate` never opens Vault. For a Redis reference, securely inject `MEGA_REDIS__URL` for the same endpoint and logical database only into the [confirmation process](deployment.md#snowflake-id-allocation). Remove the override before `service init`.

On success, error or a handled signal, `service init` and `import-repo remove` spend at most one second returning the Snowflake slot. Normal cleanup preserves the command's exit code. A lost lease causes the process to exit with code 1. SIGINT returns 130 and SIGTERM returns 143. If an interrupted removal prints `--cleanup-id`, resume with the same path and that ID. SIGTERM or a forced kill can leave no hint, so check the cleanup record as described in [section 2.6](#26-importrepo-lifecycle) before retrying. After a release timeout or a forced kill, leave the reservation intact and wait for the lease to expire before retrying a fixed slot. Never delete the lease manually or lower the high-water mark.

Global flags: `--config <PATH>` (env `MEGA_CONFIG`) and `--profile <NAME>` (env `MEGA_PROFILE`, loading the sibling `config.<profile>.toml`). See the [Configuration Guide](./configuration.md) for load order, environment overrides (`MEGA_<SECTION>__<KEY>`), unknown-field rejection, and hot reload. After [cutover](deployment.md#snowflake-id-allocation) for a new database, `mega2 service init --yes` creates the initial Monorepo from the configured `root_dirs` and exits without starting listeners; the commented [`config.toml`](../config/config.toml) shows the directory defaults.

| Command | Purpose |
|---|---|
| `mega2 service migrate [--confirm-snowflake-cutover]` | Plain migration does not access Redis. Only a full application migrating an empty database first can register automatically. Before standalone initialization, stop writers and verify a healthy binding or confirm that an unbound database has never issued IDs before using the explicit option. |
| `mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through <epoch_ms>` | [Single-database recovery](deployment.md#snowflake-id-allocation) rotates the generation for the whole domain. Fence and drain all writers, supply the audited UTC millisecond bound and verify the new generation before startup. |
| `mega2 service migrate --confirm-snowflake-cutover --recover-snowflake-through <epoch_ms> --join-snowflake-generation <uuid>` | [Other databases in the domain](deployment.md#snowflake-id-allocation) use the first receipt’s generation and the same bound. Register all members before claiming the first lease. |
| `mega2 service init --yes` | Initialize an empty Monorepo and exit (no listeners started); the fixed bootstrap action for an empty volume. Migrate and complete explicit cutover for this database first. Even repeat calls require Redis admission. |
| `mega2 service http --host 0.0.0.0 -p 8000` | Start the HTTP surface (Git smart HTTP + LFS + `/api/v1` + optional OCI / Traces); matches the Dockerfile default CMD |
| `mega2 service ssh [--ssh-port 2222]` | Start the SSH surface (ordinary code is read-only under storage-only; scoped traces Git and identity are described in §5.3); standalone requires `cedar.enforcement=off`, otherwise use `multi` |
| `mega2 service multi http ssh` | Start HTTP + SSH in one process (shared authorization snapshot) |
| `mega2 path provision --server <URL> <PATH>` | Provision a monorepo path (before its first push, see §2.5); the token comes only from the environment variable `MEGA2_TOKEN`, no config file is read |
| `mega2 import-repo remove --path <P> --yes [--cleanup-id <ID>] [--max-rounds <N>]` | Remove an ImportRepo on the server (storage-only; put `--config` before `import-repo` or set `MEGA_CONFIG`); outcome lines and exit codes in §2.6 |
| `mega2 --config <existing> traces rebind-target --target <UUID> --path <canonical-path>` | Move an existing trace target onto a directory that is already canonical (§5). No default config is generated |
| `mega2 --config <existing> traces rebuild-index --stream <UUID> --index-version <N>` | Rebuild the selected stream's indexed prefix into a new index version |
| `mega2 --config <path> traces rebuild-snapshots --stream <UUID> [--restart]` | Rebuild one stream’s snapshot projection from its Git archive |
| `mega2 --config <existing> traces storage prepare-indexes` | Build `trace_object_visible_keyset` and `trace_ref_update_journal_keyset` with `COLLATE "C"` on an independent connection (§5) |
| `mega2 --config <existing> traces storage begin --maintenance-id <ID>` | Record watermarks and move legacy storage to importing. Production begin stays closed until a later release (§5) |
| `mega2 --config <existing> traces storage abort` | Return importing or ready storage to legacy and drop this round's watermarks, cursors, and recovery record (§5) |
| `mega2 --config <existing> traces storage import --wal-increment-limit <BYTES> --archive-delay-limit <SECONDS> --data-probe-id <PROBE> --data-free-floor <BYTES> --sample-max-age <SECONDS> --orphan-threshold <COUNT>` | Import visible historical objects from the committed cursor. All six limits are required (§5) |
| `mega2 --config <existing> traces storage record-recovery --maintenance-id <ID> --evidence-fd <FD> --source-digest <HEX> --db-backup-digest <HEX> --object-backup-digest <HEX>` | Record this ready generation's watermarks and the operator's backup digests. The storage state stays ready (§5) |
| `mega2 --config <existing> traces credentials bind --principal <UUID> --namespace <NAMESPACE> --credential <KEY>` | Explicitly bind an existing credential (§5.1) |
| `mega2 --config <existing> traces credentials rotate --binding <UUID> --namespace <NAMESPACE> --credential <KEY>` | Rotate an existing binding's credential (§5.1) |
| `mega2 --config <existing> traces credentials retire --binding <UUID>` | Retire a binding while keeping its history (§5.1) |
| `mega2 config validate [--resolve-secrets] [--show-sources]` | Validate configuration before startup; add `--deny-warnings` in automation |
| `mega2 config init [-o PATH] [--force]` | Generate a safe starter configuration file |
| `mega2 config secret ref/set/check/rotate` | Manage vault-backed config secrets (SecretRef) |
| `mega2 config vault backup/restore/rekey/reset` | Vault core-key operations (the last three are destructive and require `--force`) |
| `mega2 debug storage-smoke [--key ...]` | Hidden command: object-storage read / write / delete smoke; absent from top-level help |

The `authz-audit` subcommand audits authorization in review mode. Under storage-only, `cedar.enforcement` is always `off`, so this command is not part of day-to-day use. The [Architecture Guide](./architecture.md) summarizes the authorization modes.

`traces rebuild-index` requires an existing config named with `--config` or `MEGA_CONFIG`. It fixes and reports the `accepted_seq` and `indexed_seq` watermarks, then replays only that stream's contiguous indexed prefix. Each sequence commits independently, so rerunning the same command after an interruption is safe. It does not change raw objects, the accepted tip, or journal state.

`traces storage begin` requires an existing config named with `--config` or `MEGA_CONFIG` and a `--maintenance-id`. It records the journal and visible watermarks in the same transaction that moves legacy storage to importing. Both keyset indexes must already be valid. Lock waits are limited to 30 seconds and the scan to 1800 seconds. Production begin stays closed until a later release.

`traces storage abort` requires an existing config named with `--config` or `MEGA_CONFIG`. From importing or ready it returns storage to legacy in one transaction, using the same lock order as begin, and clears this round's watermarks, import cursors, and recovery record. Typed rows and legacy objects stay. Active storage cannot abort.

`traces storage import` requires an existing config named with `--config` or `MEGA_CONFIG` and all six limits in the command table. It does not run at process startup. It copies only historical objects whose membership is visible, and it does not change membership or `visible`. The typed rows and the cursor rows for one page commit together. A stop leaves the cursor at the last committed page.

`traces storage record-recovery` requires an existing config named with `--config` or `MEGA_CONFIG`, the maintenance id of the ready generation, an open evidence descriptor, and three lowercase SHA-256 hex digests. It copies the stored watermarks into the recovery row with the two backup digests. The evidence SHA-256 must equal `--source-digest`. The receipt must name a continuous archive or a point-in-time recovery, an RPO, and one restore drill. It does not activate storage and does not change the storage state. A mismatch or a repeated maintenance id writes no success row.

The full flag list lives in `--help` and `src/commands/`. See the [Deployment Guide](./deployment.md) for Compose setup and the [Contributing Guide](./contributing.md) for the development workflow and required checks.

## 8. Related documents

| Topic | Document |
|---|---|
| Guides (quick start / recipes / config / deployment / architecture / contributing) | [`quick-start.md`](./quick-start.md) · [`recipes.md`](./recipes.md) · [`configuration.md`](./configuration.md) · [`deployment.md`](./deployment.md) · [`architecture.md`](./architecture.md) · [`contributing.md`](./contributing.md) |
| Repository paths, branches, tags, push behavior, and the ImportRepo lifecycle | Sections 1–2 of this guide |
| Initial directory layout and its configuration | [`manual/monorepo-init.md`](./manual/monorepo-init.md) |
| Trunk / storage-only deployment and the Compose stack | [`deployment.md`](./deployment.md) · [`deploy-trunk.en.md`](./deploy-trunk.en.md) |
| Config keys and environment variables | [`config/config.toml`](../config/config.toml) (commented sample), [`refactoring/config.md`](./refactoring/config.md) |
| Git protocol compatibility | [`refactoring/protocol.md`](./refactoring/protocol.md) |
| Trunk push design and MonoWriteQueue | [`refactoring/trunk-push.md`](./refactoring/trunk-push.md) |
| Directory / file write and tag contracts | [`refactoring/directory-entry-api.md`](./refactoring/directory-entry-api.md) |
| OCI registry | [`refactoring/oci.md`](./refactoring/oci.md) |
| Agent Traces archive | [`refactoring/traces.md`](./refactoring/traces.md) (legacy Agent Capture is retired; history in [`refactoring/agent-capture.md`](./refactoring/agent-capture.md)) |
| Error model | [`errors.en.md`](./errors.en.md) |
| Authentication and authorization boundary (review mode) | [`manual/authz.en.md`](./manual/authz.en.md) |
| Local development and testing | [`development.en.md`](./development.en.md) · [`contributing.md`](./contributing.md) |


### Preparing a legacy Capture acceptance deployment

For a new dedicated acceptance deployment, pin a Capture-capable image digest and write identifiable sample sessions and objects through its legacy HTTP API. Record the deployment, tenant, instances and storage locations. The resulting evidence covers only that deployment. Remove `[agent_capture]` and legacy event filters when upgrading; the current version cannot re-enable legacy Capture.

Explicitly name the maintenance configuration. Prepare the schema through the normal upgrade step first: these commands only check it and never migrate. Prepare and verify three JSON inputs (see the [traces protocol](./refactoring/traces.md#7-旧-capture-全量清除与接口退场)): a provenance manifest with deployment, backend, historical locations, scopes and operator declaration; a scope manifest with `bucket_scope`, owner authorizations and receipts; and a role plan with distinct `app_role` and `maintenance_role` values. The DBA must create both roles first; the old app role must not be a superuser.

```bash
mega2 --config maintenance.toml traces prepare-legacy-capture --action freeze --input provenance.json
mega2 --config maintenance.toml traces prepare-legacy-capture --action preflight --input scopes.json
mega2 --config maintenance.toml traces prepare-legacy-capture --action prepare-roles --input roles.json
mega2 --config maintenance.toml traces prepare-legacy-capture --action revoke-dml --input roles.json
```

Use the journal UUID actually returned by `freeze`; do not invent it or insert journal rows manually. Resolve owner coverage before proceeding if `preflight` fails. Prepare ownership and revoke DML before activating the fence, then use the existing `purge-legacy-capture --action fence|inventory|delete|drop` workflow with the same journal. Preparation deletes neither objects nor tables, and failures never count as completed preparation. Retain separate actual receipts for preventing old writers from restarting, denied DB/object writes after restarting the old image, absence of all 12 tables, and continued traces reads and writes. The existing perimeter script only probes credentials; by itself it does not prove that the old image ran.

### GitHub Outbound Sync Operator API

Storage-only HTTP servers mount read-only status inspection under `/api/v1/github-sync/bindings/{id}/status` (`OX-15`, `OX-77`, `OX-53`). Requests must authenticate with an operator token configured in `[[github_sync.operator_tokens]]` (via `Authorization: Bearer <token>` or `Authorization: Basic <base64(user:token)>`) with scope covering both the target binding ID (or `"*"`) and the `status` action. `git.push_tokens`, browser sessions, and `push_auth = "none"` are never accepted. The GET endpoint returns `binding_id`, `state`, `reason`, local native `main` OID (`local_main_oid`), persisted remote tip observation (`last_observed_remote_tip`, `observed_at` — `null` when never observed), and a closed `cursor` recovery projection (`last_pushed`, `in_flight_new_oid`, `generation`) read from the same persisted cursor snapshot as write CAS. `last_observed_remote_tip` reflects only the last persisted cursor observation and does not perform live SSH advertisement or imply real-time freshness; unknown binding IDs return `404`.

To abort an in-flight push without rewriting remote history, send `POST /api/v1/github-sync/bindings/{id}/abort` with an operator token granted `abort` on that binding (`OX-16`). Inactive bindings (`idle`, `parked`, `disabled`) return an idempotent `200` no-op without modifying the cursor. Active `in_flight` bindings record a fail-closed named audit event first, park the cursor (`park_reason = "operator_abort"`) via generation CAS while preserving `in_flight` intent for Q4 self-completion, and cancel the active local worker send (`409` on concurrent generation conflict, `500` if audit recording fails).

After resolving remote divergence out of band so GitHub `refs/heads/main` matches the local monorepo `main` OID, send `POST /api/v1/github-sync/bindings/{id}/cursor-reset` with an operator token granted `cursor_reset` on that binding and JSON body `{ "expected_remote_tip": "<40-hex>", "expected_local_oid": "<40-hex>" }` (optional `expected_generation`) (`OX-17`). The server validates `parked` state and generation (`OX-45`), re-runs a live SSH `advertise` and fresh local `main` read (`OX-78`), verifies both tips are equal and non-zero, records a fail-closed named audit event (`OX-46`), and updates `last_pushed`, clears `in_flight`, and unparks to `idle` via generation CAS (`OX-137`) without sending any `receive-pack` command (`409` on tip/state/CAS conflict, `500` on audit failure).

When remote divergence must be overwritten explicitly from local monorepo `main`, send `POST /api/v1/github-sync/bindings/{id}/force` with an operator token explicitly granted `force` on that binding (`cursor_reset` alone returns `403`) and JSON body `{ "expected_remote_tip": "<40-hex>", "expected_local_oid": "<40-hex>" }` (optional `expected_generation`) (`OX-18`). The server requires a parked binding and a third-OID divergence (neither equal to `local_oid` nor equal to `last_pushed`), re-validates both tips live (`OX-45`/`OX-78`), records a fail-closed named audit event (`OX-46`) before sending `old=expected_remote_tip new=expected_local_oid refs/heads/main` (`OX-79`), and converges the cursor to `idle` only on `unpack ok` + `ok refs/heads/main` + exit 0 (`OX-106`/`OX-102`). Remote `ng` returns `409` and unpack/timeout failures return `500` while preserving the `parked` cursor and original `last_pushed`.


**Maintenance stop conditions.**

- Do not start maintenance when the DEP-03 receipt lacks continuous archive, an RPO, and one restore drill
- Do not begin when the isolation level is not read committed
- Do not begin when a GIN index build is in progress
- Do not begin when the index is not indisvalid
- Do not begin when the DEP-05 volume sample receipt is missing
- Each sampled_at admits at most the instance limit times 4, counting publishes that already ended, a later sample does not clear the count while a counted publish is still running, and the next admission waits for a sampled_at strictly later than the latest end, with the probe write interval not above the freshness seconds, an expired reservation is not an end, and a budget-only free_bytes does not admit while typed relation growth has not covered the data unconfirmed bytes, or the free_bytes sample is not strictly later than every included publish end, or the WAL unconfirmed bytes have not been cleared by an operator statement
