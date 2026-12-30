//! One validated path set per request, retained by delayed response bodies.

use std::sync::{Arc, OnceLock};

use super::*;
use crate::{
    ceres::snapshot::{frame_cache::FrameBinding, runtime::SnapshotContext},
    config::PushPolicy,
    contract::policy::{
        ActionEnum,
        enforcement::Enforcement,
        guard::cedar_guard::snapshot_reader_allowed,
        scope::{CanonicalPathPrefix, RequestScope},
    },
};

#[derive(PartialEq)]
enum Reader {
    Deployment,
    Anonymous,
    Session(String),
}

async fn authenticate_reader(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
) -> Result<Reader, SnapshotError> {
    let config = state.storage.config();
    if let Some(token) = &config.mst2.auth_token
        && bearer_ok(headers, token.expose_secret())
    {
        return Ok(Reader::Deployment);
    }
    // A build view can contain unmerged changes. The same service principal
    // must authenticate both resolve and every read or renewal of its lease.
    if config.mst2.fixed_build_views {
        return Err(unauthenticated("build snapshot service token required"));
    }
    match Enforcement::parse(&config.cedar.enforcement) {
        Some(Enforcement::Enforce) => {
            let cookie = headers
                .get(axum::http::header::COOKIE)
                .and_then(|v| v.to_str().ok())
                .ok_or_else(|| unauthenticated("missing credentials"))?;
            let user = state
                .session_store
                .load_user(Some(cookie))
                .await
                .ok()
                .flatten()
                .ok_or_else(|| unauthenticated("invalid credentials"))?;
            Ok(Reader::Session(user.username))
        }
        Some(_)
            if config.mst2.auth_token.is_none()
                && config.monorepo.push_policy == PushPolicy::Trunk =>
        {
            Ok(Reader::Anonymous)
        }
        _ => Err(unauthenticated("missing or invalid bearer credentials")),
    }
}

fn forbidden() -> SnapshotError {
    SnapshotError::new(SnapshotErrorCode::ScopeForbidden, "snapshot access denied")
}

pub(super) struct Targets {
    scope: RequestScope,
    paths: Vec<String>,
}

pub(super) struct RequestAccess {
    headers: HeaderMap,
    reader: Reader,
    targets: OnceLock<Targets>,
    hint_members: OnceLock<Targets>,
}

impl RequestAccess {
    pub(super) fn authorize_snapshot_reader(
        &self,
        state: &MonoApiServiceState,
        targets: &Targets,
    ) -> Result<(), SnapshotError> {
        if let Reader::Session(username) = &self.reader
            && !snapshot_reader_allowed(state, username, &targets.scope, &targets.paths)
        {
            return Err(forbidden());
        }
        Ok(())
    }

    pub(super) async fn recheck(&self, state: &MonoApiServiceState) -> Result<(), SnapshotError> {
        if authenticate_reader(state, &self.headers).await? != self.reader {
            return Err(forbidden());
        }
        self.authorize_snapshot_reader(state, self.targets.get().ok_or_else(forbidden)?)?;
        if let Some(members) = self.hint_members.get() {
            self.authorize_snapshot_reader(state, members)?;
        }
        Ok(())
    }
}

pub(super) fn request_access() -> Result<Arc<RequestAccess>, SnapshotError> {
    REQUEST_ACCESS
        .try_with(Arc::clone)
        .map_err(|_| unauthenticated("request authentication context missing"))
}

/// Called only after the complete path set has passed Cedar. No token,
/// cookie, lease or request body is stored in the cache.
pub(super) fn frame_binding(ctx: &SnapshotContext) -> Result<FrameBinding, SnapshotError> {
    let access = request_access()?;
    access.targets.get().ok_or_else(forbidden)?;
    Ok(match &access.reader {
        Reader::Session(name) => FrameBinding::new(ctx, b"cedar-session", name.as_bytes()),
        Reader::Deployment => FrameBinding::new(ctx, b"deployment", b""),
        Reader::Anonymous => FrameBinding::new(ctx, b"trunk-public", b""),
    })
}

pub(super) async fn authenticate_request(
    state: &MonoApiServiceState,
    headers: &HeaderMap,
    rest: &str,
) -> Result<(Arc<RequestAccess>, Option<SnapshotContext>), SnapshotError> {
    let reader = authenticate_reader(state, headers).await?;
    let context = match rest.split('/').next() {
        Some("resolve" | "leases") => None,
        Some(snapshot_id) => {
            let lease = headers
                .get(LEASE_HEADER)
                .and_then(|v| v.to_str().ok())
                .ok_or_else(|| unauthenticated("missing X-Mega-Snapshot-Lease header"))?;
            Some(state.storage.snapshot_context(snapshot_id, lease).await?)
        }
        None => return Err(unauthenticated("invalid snapshot route")),
    };
    Ok((
        Arc::new(RequestAccess {
            headers: headers.clone(),
            reader,
            targets: OnceLock::new(),
            hint_members: OnceLock::new(),
        }),
        context,
    ))
}

fn scope_contains_path(scope: &str, target: &str) -> bool {
    scope == "/"
        || target == scope
        || target
            .strip_prefix(scope)
            .is_some_and(|rest| rest.starts_with('/'))
}

// Validate the entire batch before looking up even its first member.
pub(super) fn authorize_paths<'a>(
    state: &MonoApiServiceState,
    scope: &str,
    paths: impl IntoIterator<Item = &'a String>,
) -> Result<(), SnapshotError> {
    let access = request_access()?;
    let targets = checked_targets(&access, state, scope, paths)?;
    access.targets.set(targets).map_err(|_| forbidden())
}

pub(super) fn authorize_hint_members<'a>(
    state: &MonoApiServiceState,
    scope: &str,
    paths: impl IntoIterator<Item = &'a String>,
) -> Result<(), SnapshotError> {
    let access = request_access()?;
    let targets = checked_targets(&access, state, scope, paths)?;
    access.hint_members.set(targets).map_err(|_| forbidden())
}

pub(super) fn checked_targets<'a>(
    access: &RequestAccess,
    state: &MonoApiServiceState,
    scope: &str,
    paths: impl IntoIterator<Item = &'a String>,
) -> Result<Targets, SnapshotError> {
    validate_scope_relative_path(scope)?;
    let invalid = || SnapshotError::new(SnapshotErrorCode::ScopeInvalid, "invalid snapshot path");
    let session_prefix = matches!(access.reader, Reader::Session(_))
        .then(|| CanonicalPathPrefix::new(scope).map_err(|_| invalid()))
        .transpose()?;
    let mut absolute = vec![scope.to_owned()];
    for path in paths {
        validate_scope_relative_path(path)?;
        let target = abs_view_path(scope, path);
        let contained = match &session_prefix {
            Some(prefix) => prefix.matches_path(&target),
            None => scope_contains_path(scope, &target),
        };
        if !contained {
            return Err(invalid());
        }
        if target != scope {
            absolute.push(target);
        }
    }
    let request_scope = match session_prefix {
        Some(prefix) => RequestScope::restricted([ActionEnum::ViewRepo].into(), vec![prefix]),
        None => RequestScope::Unconstrained,
    };
    let targets = Targets {
        scope: request_scope,
        paths: absolute,
    };
    access.authorize_snapshot_reader(state, &targets)?;
    Ok(targets)
}

pub(super) async fn authorize_lease_control(
    state: &MonoApiServiceState,
    lease: &str,
) -> Result<(), SnapshotError> {
    let access = request_access()?;
    if matches!(access.reader, Reader::Deployment | Reader::Anonymous) {
        return authorize_paths(state, "/", []);
    }
    let (sid, _) = state
        .storage
        .snapshot_lease_authorization(lease)
        .await?
        .ok_or_else(|| SnapshotError::new(SnapshotErrorCode::LeaseUnknown, "unknown lease_id"))?;
    let ctx = state.storage.snapshot_context(&sid, lease).await?;
    authorize_paths(state, &ctx.built.descriptor.scope, [])
}
