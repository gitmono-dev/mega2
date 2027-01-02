use std::{
    collections::HashMap,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
};

use async_trait::async_trait;
use bytes::BytesMut;
use git_internal::{
    errors::GitError,
    hash::HashKind,
    internal::{
        metadata::{EntryMeta, MetaAttached},
        object::tree::Tree,
        pack::entry::Entry,
    },
};
use sea_orm::{ColumnTrait, DatabaseConnection, EntityTrait, FromQueryResult, QueryFilter};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio_stream::wrappers::ReceiverStream;
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use crate::{
    callisto::{access_token, ssh_keys, trace_stream, trace_target},
    ceres::{
        api_service::state::ProtocolApiState,
        pack::RepoHandler,
        protocol::{
            ServiceType, TransportProtocol,
            import_refs::{RefCommand, Refs},
            smart, v2,
        },
        traces::{
            admission::TRACE_REQUEST_CAPACITY,
            auth::{
                PublishAuthority, TracesAction, TracesAuthDecision, TracesAuthRequest,
                TracesCaller, authorize_traces,
            },
            checkpoint_history::validate_checkpoint_history,
            ingest::decode_wire_pack_with_control,
            pack_encode::RawPackStream,
            publication::{PublicationProposal, prepare},
        },
    },
    common::errors::{MegaError, ProtocolError, TracesError},
    config::TracesConfig,
    contract::git_protocol::path::{TracesLocator, TracesObjectFormat},
    jupiter::{
        service::{
            trace_fetch_service::fetch_raw_objects,
            trace_object_service::TraceObjectService,
            trace_publish_service::{PreparedScopeRequest, TracePublishService},
        },
        storage::{
            base_storage::StorageConnector,
            trace_stream_storage::{ExpectedOldTip, ScopeFacts},
            trace_target_storage::strict_canonical_project_path,
        },
    },
    orbit_api::object_storage::MultiObjectByteStream,
};

const CODE_WRITE_REFUSED: &str = "trace repository does not write code objects";

/// Request-local advertisement data obtained through the traces authorization
/// gate. This is not authority for a later fetch or publication.
#[derive(Debug)]
pub(crate) struct TraceDiscovery {
    server_id: Uuid,
    scope_id: Option<Uuid>,
    hash_kind: HashKind,
    service_type: ServiceType,
}

impl TraceDiscovery {
    pub(crate) fn server_id(&self) -> Uuid {
        self.server_id
    }

    pub(crate) fn scope_id(&self) -> Option<Uuid> {
        self.scope_id
    }

    pub(crate) fn hash_kind(&self) -> HashKind {
        self.hash_kind
    }

    pub(crate) fn service_type(&self) -> ServiceType {
        self.service_type
    }
}

fn discovery_uuid(raw: &str) -> Result<Uuid, MegaError> {
    let id = Uuid::parse_str(raw).map_err(|_| TracesError::UnknownScope)?;
    if id.to_string() != raw {
        return Err(TracesError::UnknownScope.into());
    }
    Ok(id)
}

async fn discovery_principal(
    db: &DatabaseConnection,
    caller: TracesCaller<'_>,
    action: TracesAction<'_>,
    target_path: &str,
) -> Result<String, MegaError> {
    match authorize_traces(
        db,
        &TracesAuthRequest {
            caller,
            action,
            canonical_target_path: target_path,
            commit_author: None,
        },
    )
    .await?
    {
        TracesAuthDecision::Allow { principal_id } => Ok(principal_id),
        TracesAuthDecision::Unauthenticated => Err(TracesError::Unauthenticated.into()),
        TracesAuthDecision::NotFound => Err(TracesError::UnknownScope.into()),
    }
}

pub(crate) async fn resolve_trace_discovery(
    db: &DatabaseConnection,
    config: &TracesConfig,
    locator: &TracesLocator,
    caller: TracesCaller<'_>,
    service_type: ServiceType,
) -> Result<TraceDiscovery, MegaError> {
    if !config.enabled {
        return Err(TracesError::UnknownScope.into());
    }
    if let TracesCaller::MonoSshKey { key, .. } = caller
        && !key.is_current(db, false).await?
    {
        return Err(TracesError::UnknownScope.into());
    }
    match caller {
        TracesCaller::Anonymous => return Err(TracesError::Unauthenticated.into()),
        TracesCaller::StaticPushToken {
            credential_id: "", ..
        } => {
            return Err(TracesError::Unauthenticated.into());
        }
        #[cfg(test)]
        TracesCaller::MonoAccount {
            credential_id,
            username,
            ..
        } if credential_id.is_empty() || username.is_empty() => {
            return Err(TracesError::Unauthenticated.into());
        }
        _ => {}
    }
    let server_id = config
        .deployment_server_id()
        .and_then(|raw| Uuid::parse_str(raw).ok())
        .filter(|id| !id.is_nil())
        .ok_or(TracesError::UnknownScope)?;
    let (scope_id, hash_kind) = match locator {
        TracesLocator::ByPath {
            target_path,
            source_id,
            epoch,
            hash_kind,
        } => {
            if target_path.contains(['\0', '\\'])
                || strict_canonical_project_path(target_path).is_err()
                || source_id.is_empty()
                || source_id.contains('\0')
            {
                return Err(TracesError::UnknownScope.into());
            }
            discovery_uuid(epoch)?;
            let action = match service_type {
                ServiceType::UploadPack => TracesAction::Read,
                ServiceType::ReceivePack => TracesAction::Create,
            };
            // Resolve permissions before looking for either target or stream.
            let principal_id = discovery_principal(db, caller, action, target_path).await?;
            let target = trace_target::Entity::find()
                .filter(trace_target::Column::ProjectPath.eq(target_path))
                .filter(trace_target::Column::Active.eq(true))
                .one(db)
                .await?;
            let kind = match hash_kind {
                TracesObjectFormat::Sha1 => HashKind::Sha1,
                TracesObjectFormat::Sha256 => HashKind::Sha256,
            };
            let stream = if let Some(target) = target {
                trace_stream::Entity::find()
                    .filter(trace_stream::Column::PrincipalId.eq(principal_id))
                    .filter(trace_stream::Column::TargetId.eq(target.id))
                    .filter(trace_stream::Column::SourceRepoId.eq(source_id))
                    .filter(trace_stream::Column::EpochId.eq(epoch))
                    .one(db)
                    .await?
            } else {
                None
            };
            let scope_id = match stream {
                Some(stream) => {
                    if stream.hash_kind != kind.as_str() {
                        return Err(TracesError::UnknownScope.into());
                    }
                    Some(discovery_uuid(&stream.id)?)
                }
                None => None,
            };
            (scope_id, kind)
        }
        TracesLocator::ByScope { stream_id } => {
            discovery_uuid(stream_id)?;
            let stream = trace_stream::Entity::find_by_id(stream_id)
                .one(db)
                .await?
                .ok_or(TracesError::UnknownScope)?;
            let target = trace_target::Entity::find_by_id(&stream.target_id)
                .filter(trace_target::Column::Active.eq(true))
                .one(db)
                .await?
                .ok_or(TracesError::UnknownScope)?;
            if target.project_path.contains(['\0', '\\'])
                || strict_canonical_project_path(&target.project_path).is_err()
            {
                return Err(TracesError::UnknownScope.into());
            }
            let action = match service_type {
                ServiceType::UploadPack => TracesAction::Read,
                ServiceType::ReceivePack => TracesAction::Update {
                    owner_principal_id: &stream.principal_id,
                },
            };
            discovery_principal(db, caller, action, &target.project_path).await?;
            let kind = match stream.hash_kind.as_str() {
                "sha1" => HashKind::Sha1,
                "sha256" => HashKind::Sha256,
                _ => return Err(TracesError::UnknownScope.into()),
            };
            (Some(discovery_uuid(&stream.id)?), kind)
        }
    };
    Ok(TraceDiscovery {
        server_id,
        scope_id,
        hash_kind,
        service_type,
    })
}

pub(crate) struct TraceReceiveScope {
    pub(crate) stream_id: String,
    pub(crate) principal_id: String,
    pub(crate) target_id: String,
    pub(crate) target_path: String,
    pub(crate) source_repo_id: String,
    pub(crate) epoch_id: String,
    pub(crate) hash_kind: HashKind,
    pub(crate) tip_oid: Option<String>,
    pub(crate) expected_generation: i64,
    pub(crate) first_scope: bool,
}

/// Request-local facts; the publication transaction must recheck the authority.
pub(crate) async fn resolve_trace_receive(
    db: &DatabaseConnection,
    config: &TracesConfig,
    locator: &TracesLocator,
    caller: TracesCaller<'_>,
) -> Result<TraceReceiveScope, MegaError> {
    let (_, scope) = resolve_trace_receive_with_discovery(db, config, locator, caller).await?;
    Ok(scope)
}

pub(crate) async fn resolve_trace_receive_with_discovery(
    db: &DatabaseConnection,
    config: &TracesConfig,
    locator: &TracesLocator,
    caller: TracesCaller<'_>,
) -> Result<(TraceDiscovery, TraceReceiveScope), MegaError> {
    let discovery =
        resolve_trace_discovery(db, config, locator, caller, ServiceType::ReceivePack).await?;
    let stream = match discovery.scope_id() {
        Some(id) => Some(
            trace_stream::Entity::find_by_id(id.to_string())
                .one(db)
                .await?
                .ok_or(TracesError::UnknownScope)?,
        ),
        None => None,
    };
    let (target, target_path, source_repo_id, epoch_id) = match locator {
        TracesLocator::ByPath {
            target_path,
            source_id,
            epoch,
            ..
        } => {
            let target = trace_target::Entity::find()
                .filter(trace_target::Column::ProjectPath.eq(target_path))
                .filter(trace_target::Column::Active.eq(true))
                .one(db)
                .await?;
            (
                target,
                target_path.clone(),
                source_id.clone(),
                epoch.clone(),
            )
        }
        TracesLocator::ByScope { .. } => {
            let stream = stream.as_ref().ok_or(TracesError::UnknownScope)?;
            let target = trace_target::Entity::find_by_id(&stream.target_id)
                .filter(trace_target::Column::Active.eq(true))
                .one(db)
                .await?
                .ok_or(TracesError::UnknownScope)?;
            let path = target.project_path.clone();
            (
                Some(target),
                path,
                stream.source_repo_id.clone(),
                stream.epoch_id.clone(),
            )
        }
    };
    let action = match &stream {
        Some(stream) => TracesAction::Update {
            owner_principal_id: &stream.principal_id,
        },
        None => TracesAction::Create,
    };
    let principal_id = discovery_principal(db, caller, action, &target_path).await?;
    let target_id = target
        .as_ref()
        .map(|target| target.id.clone())
        .unwrap_or_default();
    let expected_generation = if target_id.is_empty() {
        crate::jupiter::service::trace_target_service::INITIAL_BINDING_GENERATION
    } else {
        crate::jupiter::service::trace_target_service::binding_generation(db, &target_id).await?
    };
    if let Some(stream) = &stream
        && (stream.principal_id != principal_id
            || stream.target_id != target_id
            || stream.source_repo_id != source_repo_id
            || stream.epoch_id != epoch_id
            || stream.hash_kind != discovery.hash_kind().as_str())
    {
        return Err(TracesError::UnknownScope.into());
    }
    let tip_oid = stream.as_ref().and_then(|stream| stream.tip_oid.clone());
    if tip_oid.as_ref().is_some_and(|oid| {
        oid.len() != discovery.hash_kind().hex_len()
            || !oid.bytes().all(|byte| byte.is_ascii_hexdigit())
    }) {
        return Err(TracesError::ObjectIntegrity.into());
    }
    let scope = TraceReceiveScope {
        stream_id: stream
            .as_ref()
            .map(|stream| stream.id.clone())
            .unwrap_or_else(|| Uuid::new_v4().to_string()),
        principal_id,
        target_id,
        target_path,
        source_repo_id,
        epoch_id,
        hash_kind: discovery.hash_kind(),
        tip_oid: tip_oid.map(|oid| oid.to_ascii_lowercase()),
        expected_generation,
        first_scope: stream.is_none(),
    };
    Ok((discovery, scope))
}

/// A single request's authorized, published snapshot. No public constructor,
/// deserialization, or cloning: advertisement and bare locators are not grants.
pub(crate) struct TraceFetchGrant {
    db: DatabaseConnection,
    server_id: Uuid,
    stream_id: String,
    hash_kind: HashKind,
    tip_oid: Option<String>,
}

impl TraceFetchGrant {
    pub(crate) fn db(&self) -> &DatabaseConnection {
        &self.db
    }

    pub(crate) fn server_id(&self) -> Uuid {
        self.server_id
    }

    pub(crate) fn stream_id(&self) -> &str {
        &self.stream_id
    }

    pub(crate) fn hash_kind(&self) -> HashKind {
        self.hash_kind
    }

    pub(crate) fn tip_oid(&self) -> Option<&str> {
        self.tip_oid.as_deref()
    }
}

pub(crate) async fn resolve_trace_fetch(
    db: &DatabaseConnection,
    config: &TracesConfig,
    locator: &TracesLocator,
    caller: TracesCaller<'_>,
    policy: Option<&crate::contract::policy::entitystore::SharedEntityStore>,
) -> Result<TraceFetchGrant, MegaError> {
    resolve_trace_fetch_capture(db, config, locator, caller, policy, std::future::ready(())).await
}

async fn resolve_trace_fetch_capture(
    db: &DatabaseConnection,
    config: &TracesConfig,
    locator: &TracesLocator,
    caller: TracesCaller<'_>,
    policy: Option<&crate::contract::policy::entitystore::SharedEntityStore>,
    after_authorization: impl std::future::Future<Output = ()>,
) -> Result<TraceFetchGrant, MegaError> {
    use sea_orm::{ConnectionTrait, DatabaseBackend, Statement};

    let account = match caller {
        TracesCaller::MonoAccessToken { .. } | TracesCaller::MonoSshKey { .. } => true,
        #[cfg(test)]
        TracesCaller::MonoAccount { .. } => true,
        _ => false,
    };
    let live_snapshot = if account {
        let policy = policy.ok_or(TracesError::UnknownScope)?;
        if policy.is_dirty() {
            return Err(TracesError::UnknownScope.into());
        }
        Some(policy.snapshot().ok_or(TracesError::UnknownScope)?)
    } else {
        None
    };
    let caller = match caller {
        TracesCaller::MonoAccessToken {
            token, enforcement, ..
        } => TracesCaller::MonoAccessToken {
            token,
            enforcement,
            snapshot: live_snapshot.as_deref(),
        },
        TracesCaller::MonoSshKey {
            key, enforcement, ..
        } => TracesCaller::MonoSshKey {
            key,
            enforcement,
            snapshot: live_snapshot.as_deref(),
        },
        #[cfg(test)]
        TracesCaller::MonoAccount {
            credential_id,
            username,
            enforcement,
            ..
        } => TracesCaller::MonoAccount {
            credential_id,
            username,
            enforcement,
            snapshot: live_snapshot.as_deref(),
        },
        other => other,
    };
    let discovery = resolve_trace_discovery(db, config, locator, caller, ServiceType::UploadPack)
        .await
        .map_err(fetch_authority_error)?;
    let stream_id = discovery
        .scope_id
        .ok_or(TracesError::UnknownScope)?
        .to_string();
    let stream = trace_stream::Entity::find_by_id(&stream_id)
        .one(db)
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
        .ok_or(TracesError::UnknownScope)?;
    let target = trace_target::Entity::find_by_id(&stream.target_id)
        .filter(trace_target::Column::Active.eq(true))
        .one(db)
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
        .ok_or(TracesError::UnknownScope)?;
    if target.project_path.contains(['\0', '\\'])
        || strict_canonical_project_path(&target.project_path).is_err()
        || stream.hash_kind != discovery.hash_kind.as_str()
    {
        return Err(TracesError::UnknownScope.into());
    }
    if let TracesLocator::ByPath { target_path, .. } = locator
        && *target_path != target.project_path
    {
        return Err(TracesError::UnknownScope.into());
    }
    let principal = discovery_principal(db, caller, TracesAction::Read, &target.project_path)
        .await
        .map_err(fetch_authority_error)?;
    let (namespace, credential) = match caller {
        TracesCaller::StaticPushToken { credential_id, .. } => ("static_push_token", credential_id),
        TracesCaller::MonoAccessToken { token, .. } => ("mono_account", token.credential_id()),
        TracesCaller::MonoSshKey { key, .. } => ("mono_account", key.credential_id()),
        TracesCaller::StaticScopedSshKey { token, .. } => {
            ("static_push_token", token.name.as_str())
        }
        #[cfg(test)]
        TracesCaller::MonoAccount { credential_id, .. } => ("mono_account", credential_id),
        TracesCaller::DelegatedBot { .. } => return Err(TracesError::UnknownScope.into()),
        TracesCaller::Anonymous => return Err(TracesError::Unauthenticated.into()),
    };
    let authenticated_token = match caller {
        TracesCaller::MonoAccessToken { token, .. } => Some(token),
        _ => None,
    };
    let authenticated_key = match caller {
        TracesCaller::MonoSshKey { key, .. } | TracesCaller::StaticScopedSshKey { key, .. } => {
            Some(key)
        }
        _ => None,
    };
    let scoped_key_credential = match caller {
        TracesCaller::StaticScopedSshKey { key, .. } => Some(key.credential_id()),
        _ => None,
    };
    after_authorization.await;
    // One PostgreSQL statement observes target, stream and current credential
    // together. Publication after this statement cannot change this request's tip.
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT s.tip_oid, a.id AS credential_id, a.username AS credential_username, \
             a.token AS credential_token, a.created_at AS credential_created_at, \
             a.expires_at AS credential_expires_at, a.scopes AS credential_scopes, \
             k.id AS ssh_id, k.username AS ssh_username, k.title AS ssh_title, \
             k.ssh_key AS ssh_ssh_key, k.finger AS ssh_finger, \
             k.created_at AS ssh_created_at, \
             (SELECT count(*) FROM ssh_keys k2 WHERE k2.finger = $10) \
             AS ssh_fingerprint_count \
             FROM trace_stream s \
             JOIN trace_target t ON t.id = s.target_id \
             JOIN trace_credential_binding b ON b.namespace = $1 AND b.credential_id = $2 \
             AND b.retired_at IS NULL AND b.principal_id = $3 \
             LEFT JOIN access_token a ON a.id = $8 \
             LEFT JOIN ssh_keys k ON k.id = $9 \
             WHERE s.id = $4 AND s.target_id = $5 AND s.hash_kind = $6 \
             AND t.project_path = $7 AND t.active = TRUE \
             AND ($11::text IS NULL OR EXISTS (SELECT 1 FROM trace_credential_binding kb \
               WHERE kb.namespace = 'mono_account' AND kb.credential_id = $11 \
               AND kb.retired_at IS NULL AND kb.principal_id = $3))",
            [
                namespace.into(),
                credential.into(),
                principal.into(),
                stream_id.clone().into(),
                target.id.into(),
                stream.hash_kind.into(),
                target.project_path.into(),
                authenticated_token.map(|token| token.id()).into(),
                authenticated_key.map(|key| key.id()).into(),
                authenticated_key.map(|key| key.fingerprint()).into(),
                scoped_key_credential.into(),
            ],
        ))
        .await
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?
        .ok_or(TracesError::UnknownScope)?;
    if let Some(token) = authenticated_token {
        let current = access_token::Model::from_query_result(&row, "credential_")
            .map_err(|_| MegaError::Traces(TracesError::UnknownScope))?;
        if !token.matches_record(&current) {
            return Err(TracesError::UnknownScope.into());
        }
    }
    if let Some(key) = authenticated_key {
        let current = ssh_keys::Model::from_query_result(&row, "ssh_")
            .map_err(|_| MegaError::Traces(TracesError::UnknownScope))?;
        let fingerprint_count: i64 = row
            .try_get("", "ssh_fingerprint_count")
            .map_err(|_| MegaError::Traces(TracesError::UnknownScope))?;
        if fingerprint_count != 1 || !key.matches_record(&current) {
            return Err(TracesError::UnknownScope.into());
        }
    }
    let tip_oid: Option<String> = row
        .try_get("", "tip_oid")
        .map_err(|_| MegaError::Traces(TracesError::QueryTimeout))?;
    if tip_oid.as_ref().is_some_and(|oid| {
        oid.len() != discovery.hash_kind.hex_len()
            || !oid.bytes().all(|byte| byte.is_ascii_hexdigit())
    }) {
        return Err(TracesError::ObjectIntegrity.into());
    }
    Ok(TraceFetchGrant {
        db: db.clone(),
        server_id: discovery.server_id,
        stream_id,
        hash_kind: discovery.hash_kind,
        tip_oid: tip_oid.map(|oid| oid.to_ascii_lowercase()),
    })
}

fn fetch_authority_error(error: MegaError) -> MegaError {
    match error {
        MegaError::Traces(_) => error,
        _ => TracesError::QueryTimeout.into(),
    }
}

pub(crate) struct TraceGitRequest<'a> {
    pub(crate) state: &'a ProtocolApiState,
    pub(crate) locator: &'a TracesLocator,
    pub(crate) caller: TracesCaller<'a>,
    pub(crate) service_type: ServiceType,
    pub(crate) version2: bool,
    pub(crate) cancel: Arc<AtomicBool>,
}

const TRACE_GIT_COMMAND_BYTES: usize = 64 * 1024;
const TRACE_GIT_PKT_BYTES: usize = 65_520;
const TRACE_GIT_REF: &str = "refs/libra/traces";

fn trace_git_invalid() -> MegaError {
    TracesError::InvalidParameter.into()
}

fn trace_git_interrupted() -> MegaError {
    TracesError::QueryTimeout.into()
}

async fn trace_git_cancellable<T>(
    cancel: &AtomicBool,
    future: impl std::future::Future<Output = Result<T, MegaError>>,
) -> Result<T, MegaError> {
    tokio::pin!(future);
    let mut timer = tokio::time::interval(std::time::Duration::from_millis(5));
    loop {
        tokio::select! {
            biased;
            _ = timer.tick() => {
                if cancel.load(Ordering::Acquire) {
                    return Err(trace_git_interrupted());
                }
            }
            result = &mut future => return result,
        }
    }
}

async fn trace_git_write<W: AsyncWrite + Unpin>(
    writer: &mut W,
    bytes: &[u8],
    cancel: &AtomicBool,
) -> Result<(), MegaError> {
    trace_git_cancellable(cancel, async {
        writer
            .write_all(bytes)
            .await
            .map_err(|_| trace_git_interrupted())?;
        writer.flush().await.map_err(|_| trace_git_interrupted())
    })
    .await
}

enum TraceGitPacket {
    Flush,
    Delimiter,
    Data(Vec<u8>),
}

async fn trace_git_packet<R: AsyncRead + Unpin>(
    reader: &mut R,
    used: &mut usize,
    cancel: &AtomicBool,
) -> Result<Option<TraceGitPacket>, MegaError> {
    trace_git_cancellable(cancel, async {
        let mut header = [0; 4];
        if reader
            .read(&mut header[..1])
            .await
            .map_err(|_| trace_git_interrupted())?
            == 0
        {
            return Ok(None);
        }
        reader
            .read_exact(&mut header[1..])
            .await
            .map_err(|_| trace_git_invalid())?;
        if !header.iter().all(u8::is_ascii_hexdigit) {
            return Err(trace_git_invalid());
        }
        let length = usize::from_str_radix(
            std::str::from_utf8(&header).map_err(|_| trace_git_invalid())?,
            16,
        )
        .map_err(|_| trace_git_invalid())?;
        *used = used
            .checked_add(length.max(4))
            .ok_or(TracesError::ResponseBudget)?;
        if *used > TRACE_GIT_COMMAND_BYTES {
            return Err(TracesError::ResponseBudget.into());
        }
        match length {
            0 => Ok(Some(TraceGitPacket::Flush)),
            1 => Ok(Some(TraceGitPacket::Delimiter)),
            4..=TRACE_GIT_PKT_BYTES => {
                let mut data = vec![0; length - 4];
                reader
                    .read_exact(&mut data)
                    .await
                    .map_err(|_| trace_git_invalid())?;
                Ok(Some(TraceGitPacket::Data(data)))
            }
            _ => Err(trace_git_invalid()),
        }
    })
    .await
}

fn trace_git_line(bytes: &[u8]) -> Result<&str, MegaError> {
    let line = std::str::from_utf8(bytes).map_err(|_| trace_git_invalid())?;
    let line = line.strip_suffix('\n').unwrap_or(line);
    if line.is_empty() || line.contains(['\0', '\n', '\r']) {
        return Err(trace_git_invalid());
    }
    Ok(line)
}

fn trace_git_oid(raw: &str, kind: HashKind) -> Result<String, MegaError> {
    if raw.len() != kind.hex_len() || !raw.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err(trace_git_invalid());
    }
    Ok(raw.to_ascii_lowercase())
}

fn trace_git_capabilities<'a>(
    capabilities: impl Iterator<Item = &'a str>,
    kind: HashKind,
    allowed: &[&str],
    require_format: bool,
) -> Result<(), MegaError> {
    let mut format = None;
    let mut agent = false;
    for capability in capabilities {
        if let Some(value) = capability.strip_prefix("object-format=") {
            if format.replace(value).is_some() || value != kind.as_str() {
                return Err(trace_git_invalid());
            }
        } else if let Some(value) = capability.strip_prefix("agent=") {
            if agent || value.is_empty() || !value.is_ascii() {
                return Err(trace_git_invalid());
            }
            agent = true;
        } else if !allowed.contains(&capability) {
            return Err(trace_git_invalid());
        }
    }
    if require_format && kind != HashKind::Sha1 && format.is_none() {
        return Err(trace_git_invalid());
    }
    Ok(())
}

fn trace_git_advertisement_error(error: ProtocolError) -> MegaError {
    match error {
        ProtocolError::Traces(error) => error.into(),
        _ => trace_git_invalid(),
    }
}

async fn trace_git_read_discovery(
    request: &TraceGitRequest<'_>,
) -> Result<(TraceDiscovery, Option<String>), MegaError> {
    let mono = request.state.storage.mono_storage();
    let db = mono.get_connection();
    let config = request.state.storage.config();
    let account = match request.caller {
        TracesCaller::MonoAccessToken { .. } | TracesCaller::MonoSshKey { .. } => true,
        #[cfg(test)]
        TracesCaller::MonoAccount { .. } => true,
        _ => false,
    };
    let snapshot = if account {
        if request.state.entity_store.is_dirty() {
            return Err(TracesError::UnknownScope.into());
        }
        Some(
            request
                .state
                .entity_store
                .snapshot()
                .ok_or(TracesError::UnknownScope)?,
        )
    } else {
        None
    };
    // A channel can issue another ls-refs after policy changes. Even a legal
    // absent by-path scope must use the current policy before an early return.
    let caller = match request.caller {
        TracesCaller::MonoAccessToken {
            token, enforcement, ..
        } => TracesCaller::MonoAccessToken {
            token,
            enforcement,
            snapshot: snapshot.as_deref(),
        },
        TracesCaller::MonoSshKey {
            key, enforcement, ..
        } => TracesCaller::MonoSshKey {
            key,
            enforcement,
            snapshot: snapshot.as_deref(),
        },
        #[cfg(test)]
        TracesCaller::MonoAccount {
            credential_id,
            username,
            enforcement,
            ..
        } => TracesCaller::MonoAccount {
            credential_id,
            username,
            enforcement,
            snapshot: snapshot.as_deref(),
        },
        other => other,
    };
    let discovery = resolve_trace_discovery(
        db,
        &config.traces,
        request.locator,
        caller,
        ServiceType::UploadPack,
    )
    .await?;
    let Some(scope_id) = discovery.scope_id() else {
        return Ok((discovery, None));
    };
    let grant = resolve_trace_fetch(
        db,
        &config.traces,
        request.locator,
        caller,
        Some(&request.state.entity_store),
    )
    .await?;
    if grant.server_id() != discovery.server_id()
        || grant.hash_kind() != discovery.hash_kind()
        || grant.stream_id() != scope_id.to_string()
    {
        return Err(TracesError::UnknownScope.into());
    }
    Ok((discovery, grant.tip_oid().map(str::to_owned)))
}

/// Serve one authorized SSH trace channel. The transport owns status/EOF/close.
/// Ordinary code RepoHandler entry points remain closed for trace repositories.
pub(crate) async fn serve_trace_git<R, W>(
    request: TraceGitRequest<'_>,
    reader: &mut R,
    writer: &mut W,
) -> Result<(), MegaError>
where
    R: AsyncRead + Unpin,
    W: AsyncWrite + Unpin,
{
    match request.service_type {
        ServiceType::ReceivePack => trace_git_receive(&request, reader, writer).await,
        ServiceType::UploadPack => {
            let (discovery, tip) = trace_git_read_discovery(&request).await?;
            let kind = discovery.hash_kind();
            let advertisement = if request.version2 {
                v2::build_traces_v2_capability_advertisement(&discovery)
            } else {
                smart::build_traces_v0_advertisement(
                    &discovery,
                    TransportProtocol::Ssh,
                    tip.as_deref(),
                )
            }
            .map_err(trace_git_advertisement_error)?;
            trace_git_write(writer, &advertisement, &request.cancel).await?;
            if request.version2 {
                trace_git_upload_v2(&request, kind, reader, writer).await
            } else {
                trace_git_upload_v0(&request, kind, reader, writer).await
            }
        }
    }
}

struct TraceGitReceive {
    old: String,
    new: String,
    report: bool,
}

async fn trace_git_receive_command<R: AsyncRead + Unpin>(
    reader: &mut R,
    kind: HashKind,
    cancel: &AtomicBool,
) -> Result<Option<TraceGitReceive>, MegaError> {
    let mut used = 0;
    let mut command = None;
    loop {
        match trace_git_packet(reader, &mut used, cancel).await? {
            Some(TraceGitPacket::Flush) => {
                if command.is_none() {
                    let mut trailing = [0];
                    let count = trace_git_cancellable(cancel, async {
                        reader
                            .read(&mut trailing)
                            .await
                            .map_err(|_| trace_git_interrupted())
                    })
                    .await?;
                    if count != 0 {
                        return Err(trace_git_invalid());
                    }
                }
                return Ok(command);
            }
            Some(TraceGitPacket::Data(bytes)) if command.is_none() => {
                let line = std::str::from_utf8(&bytes).map_err(|_| trace_git_invalid())?;
                let line = line.strip_suffix('\n').unwrap_or(line);
                let (update, capabilities) = line.split_once('\0').unwrap_or((line, ""));
                let mut fields = update.split(' ');
                let old = trace_git_oid(fields.next().ok_or_else(trace_git_invalid)?, kind)?;
                let new = trace_git_oid(fields.next().ok_or_else(trace_git_invalid)?, kind)?;
                if fields.next() != Some(TRACE_GIT_REF)
                    || fields.next().is_some()
                    || new.bytes().all(|byte| byte == b'0')
                {
                    return Err(trace_git_invalid());
                }
                trace_git_capabilities(
                    capabilities.split_ascii_whitespace(),
                    kind,
                    &["report-status", "no-thin"],
                    true,
                )?;
                command = Some(TraceGitReceive {
                    old,
                    new,
                    report: capabilities
                        .split_ascii_whitespace()
                        .any(|capability| capability == "report-status"),
                });
            }
            _ => return Err(trace_git_invalid()),
        }
    }
}

async fn trace_git_receive<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    request: &TraceGitRequest<'_>,
    reader: &mut R,
    writer: &mut W,
) -> Result<(), MegaError> {
    let config = request.state.storage.config();
    let mono = request.state.storage.mono_storage();
    let db = mono.get_connection();
    let (discovery, scope) =
        resolve_trace_receive_with_discovery(db, &config.traces, request.locator, request.caller)
            .await?;
    let mut admission = TRACE_REQUEST_CAPACITY.try_receive()?;
    let advertisement = smart::build_traces_v0_advertisement(
        &discovery,
        TransportProtocol::Ssh,
        scope.tip_oid.as_deref(),
    )
    .map_err(trace_git_advertisement_error)?;
    admission
        .read_commands(trace_git_write(writer, &advertisement, &request.cancel))
        .await?;
    let command = admission
        .read_commands(trace_git_receive_command(
            reader,
            scope.hash_kind,
            &request.cancel,
        ))
        .await?;
    let Some(command) = command else {
        return Ok(());
    };
    let old = if command.old.bytes().all(|byte| byte == b'0') {
        "absent"
    } else {
        &command.old
    };
    let proposal = PublicationProposal {
        stream_id: scope.stream_id.clone(),
        expected_old_tip: if old == "absent" {
            ExpectedOldTip::Absent
        } else {
            ExpectedOldTip::At(command.old.clone())
        },
        new_tip: command.new.clone(),
        ref_names: vec![TRACE_GIT_REF.to_owned()],
        delete: false,
        idempotency_key: format!("git:{}:{old}:{}", scope.stream_id, command.new),
    };
    let objects = TraceObjectService::with_db(
        db.clone(),
        request.state.storage.git_service.obj_storage.clone(),
    );
    let decoded = decode_wire_pack_with_control(
        &mut admission,
        scope.hash_kind,
        reader,
        request.cancel.clone(),
    )
    .await?;
    let prepared =
        validate_checkpoint_history(prepare(db, &objects, decoded, proposal).await?).await?;
    let authority = PublishAuthority {
        caller: request.caller,
        principal_id: &scope.principal_id,
        target_id: &scope.target_id,
        authorized_path: &scope.target_path,
        expected_generation: scope.expected_generation,
        policy: Some(&request.state.entity_store),
    };
    let publisher =
        TracePublishService::production(request.state.storage.git_service.obj_storage.clone());
    // Do not select/drop this future on disconnect: a started COMMIT has an
    // unknown result until its actual completion. The existing prepared
    // continuation checks cancellation before the commit boundary.
    if scope.first_scope {
        let facts = ScopeFacts {
            stream_id: &scope.stream_id,
            principal_id: &scope.principal_id,
            target_id: &scope.target_id,
            source_repo_id: &scope.source_repo_id,
            epoch_id: &scope.epoch_id,
            hash_kind: scope.hash_kind.as_str(),
        };
        publisher
            .publish_prepared_first_scope(
                &config.monorepo,
                db,
                &mono,
                &PreparedScopeRequest {
                    path: &scope.target_path,
                    facts: &facts,
                    prepared: &prepared,
                    authority: &authority,
                },
            )
            .await?;
    } else {
        publisher
            .publish_prepared(db, &prepared, &authority)
            .await?;
    }
    drop(prepared);
    drop(admission);
    if command.report {
        let mut report = BytesMut::new();
        smart::add_pkt_line_string(&mut report, "unpack ok\n".to_owned());
        smart::add_pkt_line_string(&mut report, format!("ok {TRACE_GIT_REF}\n"));
        report.extend_from_slice(b"0000");
        trace_git_write(writer, &report, &request.cancel).await?;
    }
    Ok(())
}

async fn trace_git_fetch<W: AsyncWrite + Unpin>(
    request: &TraceGitRequest<'_>,
    kind: HashKind,
    wants: &[String],
    haves: &[String],
    writer: &mut W,
    done: bool,
) -> Result<(), MegaError> {
    let permit = TRACE_REQUEST_CAPACITY.try_fetch()?;
    let mono = request.state.storage.mono_storage();
    let grant = resolve_trace_fetch(
        mono.get_connection(),
        &request.state.storage.config().traces,
        request.locator,
        request.caller,
        Some(&request.state.entity_store),
    )
    .await?;
    if grant.hash_kind() != kind {
        return Err(TracesError::UnknownScope.into());
    }
    let objects = TraceObjectService::with_db(
        grant.db().clone(),
        request.state.storage.git_service.obj_storage.clone(),
    );
    let cancellation = CancellationToken::new();
    let source = trace_git_cancellable(
        &request.cancel,
        fetch_raw_objects(grant, &objects, wants, haves, cancellation.clone()),
    )
    .await;
    let source = match source {
        Ok(source) => source,
        Err(error) => {
            cancellation.cancel();
            return Err(error);
        }
    };
    let mut response = BytesMut::new();
    if !done {
        drop(source);
        drop(permit);
        if request.version2 {
            smart::add_pkt_line_string(&mut response, "acknowledgments\n".to_owned());
        }
        smart::add_pkt_line_string(&mut response, "NAK\n".to_owned());
        if request.version2 {
            response.extend_from_slice(b"0000");
        }
        return trace_git_write(writer, &response, &request.cancel).await;
    }
    let mut pack = RawPackStream::new(source, kind, permit)?;
    smart::add_pkt_line_string(
        &mut response,
        if request.version2 {
            "packfile\n"
        } else {
            "NAK\n"
        }
        .to_owned(),
    );
    let result = async {
        trace_git_write(writer, &response, &request.cancel).await?;
        loop {
            let chunk = trace_git_cancellable(&request.cancel, pack.next()).await?;
            let Some(chunk) = chunk else {
                if request.version2 {
                    trace_git_write(writer, b"0000", &request.cancel).await?;
                }
                return Ok(());
            };
            if request.version2 {
                for payload in chunk.chunks(TRACE_GIT_PKT_BYTES - 5) {
                    let mut framed = BytesMut::with_capacity(payload.len() + 5);
                    framed.extend_from_slice(format!("{:04x}", payload.len() + 5).as_bytes());
                    framed.extend_from_slice(&[1]);
                    framed.extend_from_slice(payload);
                    trace_git_write(writer, &framed, &request.cancel).await?;
                }
            } else {
                trace_git_write(writer, &chunk, &request.cancel).await?;
            }
        }
    }
    .await;
    cancellation.cancel();
    result
}

async fn trace_git_upload_v0<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    request: &TraceGitRequest<'_>,
    kind: HashKind,
    reader: &mut R,
    writer: &mut W,
) -> Result<(), MegaError> {
    let mut used = 0;
    let mut wants = Vec::new();
    loop {
        match trace_git_packet(reader, &mut used, &request.cancel).await? {
            None if wants.is_empty() => return Ok(()),
            Some(TraceGitPacket::Flush) if wants.is_empty() => return Ok(()),
            Some(TraceGitPacket::Flush) => break,
            Some(TraceGitPacket::Data(bytes)) => {
                let line = trace_git_line(&bytes)?;
                let mut fields = line
                    .strip_prefix("want ")
                    .ok_or_else(trace_git_invalid)?
                    .split(' ');
                wants.push(trace_git_oid(
                    fields.next().ok_or_else(trace_git_invalid)?,
                    kind,
                )?);
                if wants.len() == 1 {
                    trace_git_capabilities(fields, kind, &[], false)?;
                } else if fields.next().is_some() {
                    return Err(trace_git_invalid());
                }
            }
            _ => return Err(trace_git_invalid()),
        }
    }
    let mut haves = Vec::new();
    loop {
        match trace_git_packet(reader, &mut used, &request.cancel).await? {
            Some(TraceGitPacket::Data(bytes)) => {
                let line = trace_git_line(&bytes)?;
                if line == "done" {
                    return trace_git_fetch(request, kind, &wants, &haves, writer, true).await;
                }
                haves.push(trace_git_oid(
                    line.strip_prefix("have ").ok_or_else(trace_git_invalid)?,
                    kind,
                )?);
            }
            Some(TraceGitPacket::Flush) => {
                trace_git_fetch(request, kind, &wants, &haves, writer, false).await?;
            }
            _ => return Err(trace_git_invalid()),
        }
    }
}

async fn trace_git_upload_v2<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    request: &TraceGitRequest<'_>,
    kind: HashKind,
    reader: &mut R,
    writer: &mut W,
) -> Result<(), MegaError> {
    loop {
        let mut used = 0;
        let first = match trace_git_packet(reader, &mut used, &request.cancel).await? {
            None | Some(TraceGitPacket::Flush) => return Ok(()),
            Some(TraceGitPacket::Data(bytes)) => bytes,
            _ => return Err(trace_git_invalid()),
        };
        let command = trace_git_line(&first)?
            .strip_prefix("command=")
            .ok_or_else(trace_git_invalid)?;
        if command != "ls-refs" && command != "fetch" {
            return Err(trace_git_invalid());
        }
        let mut capabilities = Vec::new();
        loop {
            match trace_git_packet(reader, &mut used, &request.cancel).await? {
                Some(TraceGitPacket::Delimiter) => break,
                Some(TraceGitPacket::Data(bytes)) => {
                    capabilities.push(trace_git_line(&bytes)?.to_owned());
                }
                _ => return Err(trace_git_invalid()),
            }
        }
        trace_git_capabilities(capabilities.iter().map(String::as_str), kind, &[], true)?;
        let mut prefixes = Vec::new();
        let mut wants = Vec::new();
        let mut haves = Vec::new();
        let mut done = false;
        loop {
            let bytes = match trace_git_packet(reader, &mut used, &request.cancel).await? {
                Some(TraceGitPacket::Flush) => break,
                Some(TraceGitPacket::Data(bytes)) => bytes,
                _ => return Err(trace_git_invalid()),
            };
            let line = trace_git_line(&bytes)?;
            if command == "ls-refs" {
                match line {
                    "peel" | "symrefs" => {}
                    _ => prefixes.push(
                        line.strip_prefix("ref-prefix ")
                            .ok_or_else(trace_git_invalid)?
                            .to_owned(),
                    ),
                }
            } else if let Some(oid) = line.strip_prefix("want ") {
                wants.push(trace_git_oid(oid, kind)?);
            } else if let Some(oid) = line.strip_prefix("have ") {
                haves.push(trace_git_oid(oid, kind)?);
            } else {
                match line {
                    "done" if !done => done = true,
                    "thin-pack" | "ofs-delta" | "no-progress" | "include-tag" => {}
                    _ => return Err(trace_git_invalid()),
                }
            }
        }
        if command == "ls-refs" {
            let (discovery, tip) = trace_git_read_discovery(request).await?;
            if discovery.hash_kind() != kind {
                return Err(TracesError::UnknownScope.into());
            }
            let mut response = BytesMut::new();
            if let Some(tip) = tip
                && (prefixes.is_empty()
                    || prefixes
                        .iter()
                        .any(|prefix| TRACE_GIT_REF.starts_with(prefix)))
            {
                smart::add_pkt_line_string(&mut response, format!("{tip} {TRACE_GIT_REF}\n"));
            }
            response.extend_from_slice(b"0000");
            trace_git_write(writer, &response, &request.cancel).await?;
        } else {
            if wants.is_empty() {
                return Err(trace_git_invalid());
            }
            trace_git_fetch(request, kind, &wants, &haves, writer, done).await?;
            if done {
                return Ok(());
            }
        }
    }
}

/// Virtual repository selected before Native and ImportRepo.
///
/// Discovery of a legal locator returns an empty ref list. This handler does
/// not create `git_repo` or `.gitkeep`, and it does not call MonoWriteQueue,
/// PushChain, or CL writers.
pub struct TraceRepo {
    locator: TracesLocator,
    hash_kind: HashKind,
}

impl TraceRepo {
    pub fn new(locator: TracesLocator, session_hash_kind: HashKind) -> Self {
        let hash_kind = match &locator {
            TracesLocator::ByPath { hash_kind, .. } => match hash_kind {
                TracesObjectFormat::Sha1 => HashKind::Sha1,
                TracesObjectFormat::Sha256 => HashKind::Sha256,
            },
            TracesLocator::ByScope { .. } => session_hash_kind,
        };
        Self { locator, hash_kind }
    }

    fn zero_head(&self) -> String {
        match &self.locator {
            TracesLocator::ByPath { hash_kind, .. } => hash_kind.zero_id(),
            TracesLocator::ByScope { .. } => "0".repeat(self.hash_kind.hex_len()),
        }
    }
}

fn refused_mega() -> MegaError {
    MegaError::Other(CODE_WRITE_REFUSED.to_owned())
}

fn refused_git() -> GitError {
    GitError::CustomError(CODE_WRITE_REFUSED.to_owned())
}

#[async_trait]
impl RepoHandler for TraceRepo {
    fn is_monorepo(&self) -> bool {
        false
    }

    fn is_trace_repo(&self) -> bool {
        true
    }

    fn object_hash_kind(&self) -> Result<HashKind, MegaError> {
        Ok(self.hash_kind)
    }

    fn bind_tip_after_receive(&self) -> bool {
        false
    }

    async fn refs_with_head_hash(&self) -> Result<(String, Vec<Refs>), MegaError> {
        // A legal but absent scope advertises no refs and does not invent
        // `HEAD -> refs/heads/main`. Capability lines stay with the protocol.
        Ok((self.zero_head(), Vec::new()))
    }

    async fn finalize_receive_pack(&self) -> Result<(), MegaError> {
        Err(refused_mega())
    }

    async fn save_entry(
        &self,
        _entry_list: Vec<MetaAttached<Entry, EntryMeta>>,
    ) -> Result<(), MegaError> {
        Err(refused_mega())
    }

    async fn update_pack_id(&self, _temp_pack_id: &str, _pack_id: &str) -> Result<(), MegaError> {
        Err(refused_mega())
    }

    async fn check_entry(&self, _entry: &Entry) -> Result<(), GitError> {
        Err(refused_git())
    }

    async fn full_pack(&self, _want: Vec<String>) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        Err(refused_git())
    }

    async fn incremental_pack(
        &self,
        _want: Vec<String>,
        _have: Vec<String>,
    ) -> Result<ReceiverStream<Vec<u8>>, GitError> {
        Err(refused_git())
    }

    async fn get_trees_by_hashes(&self, _hashes: Vec<String>) -> Result<Vec<Tree>, MegaError> {
        Err(refused_mega())
    }

    async fn get_blobs_by_hashes(
        &self,
        _hashes: Vec<String>,
    ) -> Result<MultiObjectByteStream<'_>, MegaError> {
        Err(refused_mega())
    }

    async fn get_blob_metadata_by_hashes(
        &self,
        _hashes: Vec<String>,
    ) -> Result<HashMap<String, EntryMeta>, MegaError> {
        Err(refused_mega())
    }

    async fn update_refs(&self, _refs: &RefCommand) -> Result<(), GitError> {
        Err(refused_git())
    }

    async fn check_commit_exist(&self, _hash: &str) -> bool {
        false
    }

    async fn check_object_exist(&self, _hash: &str) -> bool {
        false
    }

    async fn check_default_branch(&self) -> bool {
        false
    }

    async fn traverses_tree_and_update_filepath(&self) -> Result<(), MegaError> {
        Err(refused_mega())
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use std::sync::Arc;

    use chrono::Utc;
    use sea_orm::{
        ActiveModelTrait, ColumnTrait, EntityTrait, IntoActiveModel, PaginatorTrait, QueryFilter,
        QueryOrder, Set,
    };
    use tempfile::TempDir;

    use super::*;
    use crate::{
        callisto::{
            git_repo, mega_blob, mega_cl, push_queue, trace_credential_binding,
            trace_ingest_attempt, trace_principal, trace_ref_update, trace_stream, trace_target,
        },
        ceres::{
            api_service::{cache::GitObjectCache, state::ProtocolApiState},
            protocol::{ServiceType, SmartSession, TransportProtocol},
        },
        common::utils::is_protocol_zero_id,
        config::{PushTokenConfig, testing::isolated_config},
        contract::{
            git_protocol::path::{TracesLocator, TracesObjectFormat},
            policy::entitystore::SharedEntityStore,
        },
        jupiter::{storage::base_storage::StorageConnector, tests::test_storage_with_config},
    };

    const STREAM_ID: &str = "abcdef01-2345-4678-89ab-cdef01234567";

    pub(crate) struct DiscoveryFixture {
        _temp: TempDir,
        pub(crate) db: DatabaseConnection,
        pub(crate) config: TracesConfig,
        pub(crate) token: PushTokenConfig,
        pub(crate) stream_id: String,
        pub(crate) locator: TracesLocator,
        principal_id: String,
        target_id: String,
    }

    impl DiscoveryFixture {
        pub(crate) async fn new(kind: HashKind, existing: bool) -> Self {
            let temp = tempfile::tempdir().unwrap();
            let db = crate::jupiter::tests::test_db_connection(temp.path()).await;
            crate::jupiter::migration::apply_migrations(&db, true)
                .await
                .unwrap();
            let principal_id = Uuid::new_v4().to_string();
            let target_id = Uuid::new_v4().to_string();
            let stream_id = Uuid::new_v4().to_string();
            trace_principal::ActiveModel {
                id: Set(principal_id.clone()),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .unwrap();
            let token = PushTokenConfig {
                name: "discovery-owner".to_owned(),
                token: "synthetic-discovery-secret".to_owned(),
                paths: Some(vec!["/team/app".to_owned()]),
            };
            discovery_binding(&db, &principal_id, "static_push_token", &token.name).await;
            trace_target::ActiveModel {
                id: Set(target_id.clone()),
                target_kind: Set("native".to_owned()),
                project_path: Set("/team/app".to_owned()),
                backing_import_repo_id: Set(None),
                active: Set(true),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&db)
            .await
            .unwrap();
            let epoch = Uuid::new_v4().to_string();
            let source_id = " legacy/repo id ".to_owned();
            if existing {
                trace_stream::ActiveModel {
                    id: Set(stream_id.clone()),
                    principal_id: Set(principal_id.clone()),
                    target_id: Set(target_id.clone()),
                    source_repo_id: Set(source_id.clone()),
                    epoch_id: Set(epoch.clone()),
                    hash_kind: Set(kind.as_str().to_owned()),
                    tip_oid: Set(None),
                    created_at: Set(Utc::now().fixed_offset()),
                }
                .insert(&db)
                .await
                .unwrap();
            }
            Self {
                _temp: temp,
                db,
                config: TracesConfig {
                    enabled: true,
                    server_id: Some("abcdef01-2345-4678-89ab-cdef01234567".to_owned()),
                    scope: Some("operator-label-not-scope-identity".to_owned()),
                    public_read: true,
                },
                token,
                stream_id,
                locator: TracesLocator::ByPath {
                    target_path: "/team/app".to_owned(),
                    source_id,
                    epoch,
                    hash_kind: match kind {
                        HashKind::Sha1 => TracesObjectFormat::Sha1,
                        HashKind::Sha256 => TracesObjectFormat::Sha256,
                        HashKind::Blake3 => panic!("traces fixture only supports SHA-1/SHA-256"),
                    },
                },
                principal_id,
                target_id,
            }
        }

        pub(crate) fn caller(&self) -> TracesCaller<'_> {
            TracesCaller::StaticPushToken {
                credential_id: &self.token.name,
                token: &self.token,
            }
        }

        pub(crate) async fn metadata(&self, service: ServiceType) -> TraceDiscovery {
            resolve_trace_discovery(
                &self.db,
                &self.config,
                &self.locator,
                self.caller(),
                service,
            )
            .await
            .unwrap()
        }

        fn by_scope(&self) -> TracesLocator {
            TracesLocator::ByScope {
                stream_id: self.stream_id.clone(),
            }
        }

        async fn rows(&self) -> serde_json::Value {
            serde_json::json!([
                trace_target::Entity::find()
                    .order_by_asc(trace_target::Column::Id)
                    .all(&self.db)
                    .await
                    .unwrap(),
                trace_stream::Entity::find()
                    .order_by_asc(trace_stream::Column::Id)
                    .all(&self.db)
                    .await
                    .unwrap(),
                trace_credential_binding::Entity::find()
                    .order_by_asc(trace_credential_binding::Column::Id)
                    .all(&self.db)
                    .await
                    .unwrap(),
                trace_ingest_attempt::Entity::find()
                    .count(&self.db)
                    .await
                    .unwrap(),
                trace_ref_update::Entity::find()
                    .count(&self.db)
                    .await
                    .unwrap()
            ])
        }
    }

    async fn discovery_binding(
        db: &DatabaseConnection,
        principal_id: &str,
        namespace: &str,
        credential_id: &str,
    ) {
        trace_credential_binding::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            principal_id: Set(principal_id.to_owned()),
            namespace: Set(namespace.to_owned()),
            credential_id: Set(credential_id.to_owned()),
            created_at: Set(Utc::now().fixed_offset()),
            retired_at: Set(None),
        }
        .insert(db)
        .await
        .unwrap();
    }

    async fn rejected(
        fixture: &DiscoveryFixture,
        locator: &TracesLocator,
        caller: TracesCaller<'_>,
        service: ServiceType,
    ) -> String {
        resolve_trace_discovery(&fixture.db, &fixture.config, locator, caller, service)
            .await
            .unwrap_err()
            .to_string()
    }

    #[tokio::test]
    async fn discovery_capability_existing_scope_identity_and_no_writes() {
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            let f = DiscoveryFixture::new(kind, true).await;
            let before = f.rows().await;
            for service in [ServiceType::UploadPack, ServiceType::ReceivePack] {
                for locator in [&f.locator, &f.by_scope()] {
                    let data =
                        resolve_trace_discovery(&f.db, &f.config, locator, f.caller(), service)
                            .await
                            .unwrap();
                    assert_eq!(data.scope_id().unwrap().to_string(), f.stream_id);
                    assert_eq!(
                        data.server_id().to_string(),
                        f.config.server_id.clone().unwrap()
                    );
                    assert_eq!(data.hash_kind(), kind);
                    assert_eq!(data.service_type(), service);
                }
            }
            assert_eq!(before, f.rows().await);
        }
    }

    #[tokio::test]
    async fn discovery_capability_empty_scope_and_missing_target_are_read_only() {
        let f = DiscoveryFixture::new(HashKind::Sha256, false).await;
        let before = f.rows().await;
        assert_eq!(f.metadata(ServiceType::ReceivePack).await.scope_id(), None);
        assert_eq!(before, f.rows().await);
        trace_target::Entity::delete_many()
            .exec(&f.db)
            .await
            .unwrap();
        let before = f.rows().await;
        assert_eq!(f.metadata(ServiceType::ReceivePack).await.scope_id(), None);
        assert_eq!(
            f.metadata(ServiceType::UploadPack).await.hash_kind(),
            HashKind::Sha256
        );
        assert_eq!(before, f.rows().await);
    }

    #[tokio::test]
    async fn discovery_capability_natural_key_isolation_and_hash_mismatch() {
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        for axis in 0..3 {
            let mut locator = f.locator.clone();
            let TracesLocator::ByPath {
                source_id,
                epoch,
                target_path,
                ..
            } = &mut locator
            else {
                unreachable!()
            };
            match axis {
                0 => *source_id = source_id.trim().to_owned(),
                1 => *epoch = Uuid::new_v4().to_string(),
                _ => *target_path = "/team/other".to_owned(),
            }
            let mut token = f.token.clone();
            token.paths = Some(vec!["/team".to_owned()]);
            let caller = TracesCaller::StaticPushToken {
                credential_id: &token.name,
                token: &token,
            };
            let data = resolve_trace_discovery(
                &f.db,
                &f.config,
                &locator,
                caller,
                ServiceType::ReceivePack,
            )
            .await
            .unwrap();
            assert_eq!(data.scope_id(), None);
        }
        let mut locator = f.locator.clone();
        if let TracesLocator::ByPath { hash_kind, .. } = &mut locator {
            *hash_kind = TracesObjectFormat::Sha256;
        }
        assert_eq!(
            rejected(&f, &locator, f.caller(), ServiceType::UploadPack).await,
            TracesError::UnknownScope.to_string()
        );
    }

    #[tokio::test]
    async fn discovery_capability_unauthorized_existence_is_indistinguishable() {
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        let mut absent = f.locator.clone();
        if let TracesLocator::ByPath { source_id, .. } = &mut absent {
            *source_id = "absent".to_owned();
        }
        let missing = TracesLocator::ByScope {
            stream_id: Uuid::new_v4().to_string(),
        };
        let locators = [&f.locator, &absent, &f.by_scope(), &missing];
        let before = f.rows().await;
        let mut denied = f.token.clone();
        denied.paths = Some(vec!["/forbidden".to_owned()]);
        let mut wrong_name = f.token.clone();
        wrong_name.name = "wrong-name".to_owned();
        for service in [ServiceType::UploadPack, ServiceType::ReceivePack] {
            for locator in locators {
                for token in [&denied, &wrong_name] {
                    let caller = TracesCaller::StaticPushToken {
                        credential_id: &f.token.name,
                        token,
                    };
                    assert_eq!(
                        rejected(&f, locator, caller, service).await,
                        TracesError::UnknownScope.to_string()
                    );
                }
                assert_eq!(
                    rejected(&f, locator, TracesCaller::Anonymous, service).await,
                    TracesError::Unauthenticated.to_string()
                );
                let empty = TracesCaller::StaticPushToken {
                    credential_id: "",
                    token: &f.token,
                };
                assert_eq!(
                    rejected(&f, locator, empty, service).await,
                    TracesError::Unauthenticated.to_string()
                );
                let unbound = TracesCaller::StaticPushToken {
                    credential_id: "unbound",
                    token: &f.token,
                };
                assert_eq!(
                    rejected(&f, locator, unbound, service).await,
                    TracesError::UnknownScope.to_string()
                );
            }
        }
        assert_eq!(before, f.rows().await);
    }

    #[tokio::test]
    async fn discovery_capability_nonowner_can_read_but_cannot_update() {
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        let other_id = Uuid::new_v4().to_string();
        trace_principal::ActiveModel {
            id: Set(other_id.clone()),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(&f.db)
        .await
        .unwrap();
        discovery_binding(&f.db, &other_id, "static_push_token", "other").await;
        let mut token = f.token.clone();
        token.name = "other".to_owned();
        let caller = TracesCaller::StaticPushToken {
            credential_id: &token.name,
            token: &token,
        };
        let read = resolve_trace_discovery(
            &f.db,
            &f.config,
            &f.by_scope(),
            caller,
            ServiceType::UploadPack,
        )
        .await
        .unwrap();
        assert_eq!(read.scope_id().unwrap().to_string(), f.stream_id);
        assert_eq!(
            rejected(&f, &f.by_scope(), caller, ServiceType::ReceivePack).await,
            TracesError::UnknownScope.to_string()
        );
        let own_empty = resolve_trace_discovery(
            &f.db,
            &f.config,
            &f.locator,
            caller,
            ServiceType::ReceivePack,
        )
        .await
        .unwrap();
        assert_eq!(own_empty.scope_id(), None);
    }

    #[tokio::test]
    async fn discovery_capability_retired_binding_and_recreated_target_do_not_alias() {
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        let mut old = trace_target::Entity::find_by_id(&f.target_id)
            .one(&f.db)
            .await
            .unwrap()
            .unwrap()
            .into_active_model();
        old.active = Set(false);
        old.update(&f.db).await.unwrap();
        trace_target::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            target_kind: Set("native".to_owned()),
            project_path: Set("/team/app".to_owned()),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(&f.db)
        .await
        .unwrap();
        assert_eq!(f.metadata(ServiceType::ReceivePack).await.scope_id(), None);
        assert_eq!(
            rejected(&f, &f.by_scope(), f.caller(), ServiceType::UploadPack).await,
            TracesError::UnknownScope.to_string()
        );
        let mut binding = trace_credential_binding::Entity::find()
            .one(&f.db)
            .await
            .unwrap()
            .unwrap()
            .into_active_model();
        binding.retired_at = Set(Some(Utc::now().fixed_offset()));
        binding.update(&f.db).await.unwrap();
        assert_eq!(
            rejected(&f, &f.locator, f.caller(), ServiceType::ReceivePack).await,
            TracesError::UnknownScope.to_string()
        );
    }

    #[tokio::test]
    async fn discovery_capability_mono_account_uses_real_policy_and_namespace() {
        use crate::contract::policy::{
            builder::build_from_json, enforcement::Enforcement, entitystore::generate_entity,
        };
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        discovery_binding(&f.db, &f.principal_id, "mono_account", "account").await;
        let mut value: serde_json::Value =
            serde_json::from_str(&generate_entity(&[], "/").unwrap()).unwrap();
        for (user, group) in [("reader", "reader"), ("admin", "admin")] {
            value["users"].as_object_mut().unwrap().insert(format!("User::\"{user}\""), serde_json::json!({
                "euid": format!("User::\"{user}\""), "parents": [format!("UserGroup::\"{group}\"")]
            }));
        }
        let snapshot = build_from_json(&value.to_string()).unwrap();
        for (user, enforcement, snap, read_ok, write_ok) in [
            ("reader", Enforcement::Enforce, Some(&snapshot), true, false),
            ("admin", Enforcement::Enforce, Some(&snapshot), true, true),
            ("admin", Enforcement::Off, Some(&snapshot), false, false),
            (
                "outsider",
                Enforcement::Shadow,
                Some(&snapshot),
                false,
                false,
            ),
            ("admin", Enforcement::Enforce, None, false, false),
        ] {
            let caller = TracesCaller::MonoAccount {
                credential_id: "account",
                username: user,
                enforcement,
                snapshot: snap,
            };
            for (service, allowed) in [
                (ServiceType::UploadPack, read_ok),
                (ServiceType::ReceivePack, write_ok),
            ] {
                let result =
                    resolve_trace_discovery(&f.db, &f.config, &f.by_scope(), caller, service).await;
                assert_eq!(
                    result.is_ok(),
                    allowed,
                    "{user} {enforcement:?} {service:?}"
                );
                if let Err(error) = result {
                    assert_eq!(error.to_string(), TracesError::UnknownScope.to_string());
                }
            }
        }
        let wrong_namespace = TracesCaller::MonoAccount {
            credential_id: &f.token.name,
            username: "admin",
            enforcement: Enforcement::Enforce,
            snapshot: Some(&snapshot),
        };
        assert_eq!(
            rejected(&f, &f.locator, wrong_namespace, ServiceType::UploadPack).await,
            TracesError::UnknownScope.to_string()
        );
    }

    #[tokio::test]
    async fn discovery_capability_invalid_locators_config_and_database_fail_closed() {
        let mut f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        let original = f.config.clone();
        for server_id in [
            None,
            Some("".to_owned()),
            Some("invalid".to_owned()),
            Some(Uuid::nil().to_string()),
        ] {
            f.config.server_id = server_id;
            assert!(
                resolve_trace_discovery(
                    &f.db,
                    &f.config,
                    &f.locator,
                    f.caller(),
                    ServiceType::UploadPack
                )
                .await
                .is_err()
            );
        }
        f.config = original.clone();
        f.config.enabled = false;
        assert_eq!(
            rejected(&f, &f.locator, f.caller(), ServiceType::UploadPack).await,
            TracesError::UnknownScope.to_string()
        );
        f.config = original;
        for axis in 0..6 {
            let mut locator = f.locator.clone();
            if let TracesLocator::ByPath {
                target_path,
                source_id,
                epoch,
                ..
            } = &mut locator
            {
                match axis {
                    0 => *target_path = "/team/../app".to_owned(),
                    1 => *target_path = "/team\\app".to_owned(),
                    2 => *target_path = "/team/\0app".to_owned(),
                    3 => *source_id = String::new(),
                    4 => *source_id = "source\0id".to_owned(),
                    _ => *epoch = "ABCDEF01-2345-4678-89AB-CDEF01234567".to_owned(),
                }
            }
            assert_eq!(
                rejected(&f, &locator, f.caller(), ServiceType::UploadPack).await,
                TracesError::UnknownScope.to_string()
            );
        }
        let mut target = trace_target::Entity::find_by_id(&f.target_id)
            .one(&f.db)
            .await
            .unwrap()
            .unwrap()
            .into_active_model();
        target.project_path = Set("/team/../app".to_owned());
        target.update(&f.db).await.unwrap();
        f.token.paths = None;
        assert_eq!(
            rejected(&f, &f.by_scope(), f.caller(), ServiceType::UploadPack).await,
            TracesError::UnknownScope.to_string()
        );
        f.db.close_by_ref().await.unwrap();
        let result = resolve_trace_discovery(
            &f.db,
            &f.config,
            &f.locator,
            f.caller(),
            ServiceType::UploadPack,
        )
        .await;
        assert!(
            matches!(result, Err(MegaError::Db(_))),
            "DB failure must not become empty discovery"
        );
    }

    struct WriterCounts {
        git_repo: u64,
        gitkeep: u64,
        push_queue: u64,
        mega_cl: u64,
        trace_stream: u64,
        trace_target: u64,
    }

    async fn protocol_state(temp: &TempDir) -> ProtocolApiState {
        let mut config = isolated_config(temp.path().join("cfg"));
        config.monorepo.import_dir = std::path::PathBuf::from("/.traces");
        let storage = test_storage_with_config(temp.path(), config).await;
        let redis_url = std::env::var("MEGA_REDIS__URL")
            .unwrap_or_else(|_| "redis://127.0.0.1:6379".to_string());
        ProtocolApiState {
            storage,
            git_object_cache: Arc::new(GitObjectCache {
                connection: crate::jupiter::redis::init_connection(&crate::config::RedisConfig {
                    url: redis_url,
                })
                .await
                .expect("redis connection"),
                prefix: "disabled".to_string(),
            }),
            entity_store: Arc::new(SharedEntityStore::new()),
        }
    }

    async fn writer_counts(state: &ProtocolApiState) -> WriterCounts {
        let git_db = state.storage.git_db_storage();
        let db = git_db.get_connection();
        WriterCounts {
            git_repo: git_repo::Entity::find().count(db).await.unwrap(),
            gitkeep: mega_blob::Entity::find()
                .filter(mega_blob::Column::Name.eq(".gitkeep"))
                .count(db)
                .await
                .unwrap(),
            push_queue: push_queue::Entity::find().count(db).await.unwrap(),
            mega_cl: mega_cl::Entity::find().count(db).await.unwrap(),
            trace_stream: trace_stream::Entity::find().count(db).await.unwrap(),
            trace_target: trace_target::Entity::find().count(db).await.unwrap(),
        }
    }

    fn assert_unchanged(before: &WriterCounts, after: &WriterCounts) {
        assert_eq!(before.git_repo, after.git_repo);
        assert_eq!(before.gitkeep, after.gitkeep);
        assert_eq!(before.push_queue, after.push_queue);
        assert_eq!(before.mega_cl, after.mega_cl);
        assert_eq!(before.trace_stream, after.trace_stream);
        assert_eq!(before.trace_target, after.trace_target);
        assert_eq!(before.git_repo, 0);
        assert_eq!(before.gitkeep, 0);
        assert_eq!(before.push_queue, 0);
        assert_eq!(before.mega_cl, 0);
        assert_eq!(before.trace_stream, 0);
        assert_eq!(before.trace_target, 0);
    }

    #[tokio::test]
    async fn trace_locator_dispatch_discovery_does_not_write_code_rows() {
        let temp = tempfile::tempdir().unwrap();
        let state = protocol_state(&temp).await;
        let path = format!("/.traces/by-scope/{STREAM_ID}");
        let session = SmartSession::from_state(
            std::path::PathBuf::from(&path),
            ServiceType::ReceivePack,
            TransportProtocol::Http,
            &state,
        )
        .unwrap();
        let before = writer_counts(&state).await;
        let handler = session
            .repo_handler_with_commands(&state, Vec::new())
            .await
            .unwrap();
        assert!(handler.is_trace_repo());
        assert!(!handler.is_monorepo());
        assert!(!handler.bind_tip_after_receive());
        let (head, refs) = handler.refs_with_head_hash().await.unwrap();
        assert!(is_protocol_zero_id(&head));
        assert!(refs.is_empty());
        assert!(
            refs.iter()
                .all(|git_ref| git_ref.ref_name != "refs/heads/main")
        );
        let save_err = handler.save_entry(Vec::new()).await.unwrap_err();
        assert!(save_err.to_string().contains(CODE_WRITE_REFUSED));
        let unpack_err = handler
            .unpack_stream(
                &state.storage.config().pack,
                Box::pin(futures::stream::empty()),
            )
            .await
            .expect_err("TraceRepo must refuse a pack before decoding it");
        assert!(matches!(
            unpack_err,
            crate::common::errors::ProtocolError::PackRejected(_)
        ));
        let finalize_err = handler.finalize_receive_pack().await.unwrap_err();
        assert!(finalize_err.to_string().contains(CODE_WRITE_REFUSED));
        let update_err = handler
            .update_refs(&RefCommand::new(
                "0".repeat(40),
                "1".repeat(40),
                "refs/heads/main".to_owned(),
            ))
            .await
            .unwrap_err();
        assert!(update_err.to_string().contains(CODE_WRITE_REFUSED));
        let tree_err = handler
            .traverses_tree_and_update_filepath()
            .await
            .unwrap_err();
        assert!(tree_err.to_string().contains(CODE_WRITE_REFUSED));
        assert!(!handler.check_default_branch().await);
        assert_unchanged(&before, &writer_counts(&state).await);

        let sha256 = TraceRepo::new(
            TracesLocator::ByPath {
                target_path: "/project/foo".to_owned(),
                source_id: "legacy/repo id".to_owned(),
                epoch: "22222222-2222-4222-8222-222222222222".to_owned(),
                hash_kind: TracesObjectFormat::Sha256,
            },
            HashKind::Sha1,
        );
        let (head, refs) = sha256.refs_with_head_hash().await.unwrap();
        assert_eq!(head.len(), 64);
        assert!(refs.is_empty());
        assert_eq!(sha256.object_hash_kind().unwrap(), HashKind::Sha256);
        assert_unchanged(&before, &writer_counts(&state).await);
    }
    fn fetch_rejected<T>(result: Result<T, MegaError>, expected: TracesError) {
        match result {
            Err(MegaError::Traces(actual)) => {
                assert_eq!(actual.code(), expected.code());
                assert_eq!(actual.http_status(), expected.http_status());
            }
            Err(other) => panic!("unexpected non-traces rejection: {other}"),
            Ok(_) => panic!("expected fetch rejection"),
        }
    }

    async fn fetch_target_state(f: &DiscoveryFixture, path: &str, active: bool) {
        trace_target::Entity::update_many()
            .col_expr(
                trace_target::Column::ProjectPath,
                sea_orm::sea_query::Expr::value(path),
            )
            .col_expr(
                trace_target::Column::Active,
                sea_orm::sea_query::Expr::value(active),
            )
            .filter(trace_target::Column::Id.eq(&f.target_id))
            .exec(&f.db)
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn scoped_fetch_authority_snapshot_and_indistinguishable_denial_both_hashes() {
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            let f = DiscoveryFixture::new(kind, true).await;
            let tip = "a".repeat(kind.hex_len());
            let grant = resolve_trace_fetch_capture(
                &f.db,
                &f.config,
                &f.by_scope(),
                f.caller(),
                None,
                async {
                    trace_stream::Entity::update_many()
                        .col_expr(
                            trace_stream::Column::TipOid,
                            sea_orm::sea_query::Expr::value(tip.clone()),
                        )
                        .filter(trace_stream::Column::Id.eq(&f.stream_id))
                        .exec(&f.db)
                        .await
                        .unwrap();
                },
            )
            .await
            .unwrap();
            assert_eq!(grant.stream_id(), f.stream_id);
            assert_eq!(grant.hash_kind(), kind);
            assert_eq!(
                grant.server_id().to_string(),
                f.config.server_id.clone().unwrap()
            );
            trace_stream::Entity::update_many()
                .col_expr(
                    trace_stream::Column::TipOid,
                    sea_orm::sea_query::Expr::value("b".repeat(kind.hex_len())),
                )
                .filter(trace_stream::Column::Id.eq(&f.stream_id))
                .exec(&f.db)
                .await
                .unwrap();
            assert_eq!(grant.tip_oid(), Some(tip.as_str()));
            let mut denied = f.token.clone();
            denied.paths = Some(vec!["/elsewhere".into()]);
            let caller = TracesCaller::StaticPushToken {
                credential_id: &f.token.name,
                token: &denied,
            };
            fetch_rejected(
                resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, None).await,
                TracesError::UnknownScope,
            );
            fetch_rejected(
                resolve_trace_fetch(
                    &f.db,
                    &f.config,
                    &TracesLocator::ByScope {
                        stream_id: Uuid::new_v4().to_string(),
                    },
                    caller,
                    None,
                )
                .await,
                TracesError::UnknownScope,
            );
            fetch_rejected(
                resolve_trace_fetch(
                    &f.db,
                    &f.config,
                    &f.by_scope(),
                    TracesCaller::Anonymous,
                    None,
                )
                .await,
                TracesError::Unauthenticated,
            );
            let mut off = f.config.clone();
            off.enabled = false;
            fetch_rejected(
                resolve_trace_fetch(&f.db, &off, &f.by_scope(), f.caller(), None).await,
                TracesError::UnknownScope,
            );
            assert!(
                resolve_trace_fetch(&f.db, &f.config, &f.locator, f.caller(), None)
                    .await
                    .is_ok()
            );
        }
    }

    #[tokio::test]
    async fn scoped_fetch_authority_move_rebind_and_retirement_races() {
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        for destination in ["/team/moved", "/import/rebound"] {
            fetch_rejected(
                resolve_trace_fetch_capture(
                    &f.db,
                    &f.config,
                    &f.by_scope(),
                    f.caller(),
                    None,
                    fetch_target_state(&f, destination, true),
                )
                .await,
                TracesError::UnknownScope,
            );
            fetch_rejected(
                resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), f.caller(), None).await,
                TracesError::UnknownScope,
            );
            // A different principal with permission at the current path may read.
            let other = Uuid::new_v4().to_string();
            trace_principal::ActiveModel {
                id: Set(other.clone()),
                created_at: Set(Utc::now().fixed_offset()),
            }
            .insert(&f.db)
            .await
            .unwrap();
            let mut reader = f.token.clone();
            reader.name = format!("reader-{other}");
            reader.paths = Some(vec![destination.into()]);
            discovery_binding(&f.db, &other, "static_push_token", &reader.name).await;
            let caller = TracesCaller::StaticPushToken {
                credential_id: &reader.name,
                token: &reader,
            };
            assert!(
                resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, None)
                    .await
                    .is_ok()
            );
            fetch_rejected(
                resolve_trace_fetch(&f.db, &f.config, &f.locator, caller, None).await,
                TracesError::UnknownScope,
            );
            fetch_target_state(&f, "/team/app", true).await;
        }
        fetch_rejected(
            resolve_trace_fetch_capture(
                &f.db,
                &f.config,
                &f.by_scope(),
                f.caller(),
                None,
                fetch_target_state(&f, "/team/app", false),
            )
            .await,
            TracesError::UnknownScope,
        );
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), f.caller(), None).await,
            TracesError::UnknownScope,
        );
        fetch_target_state(&f, "/team/app", true).await;
        assert!(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), f.caller(), None)
                .await
                .is_ok()
        );
        fetch_rejected(
            resolve_trace_fetch_capture(&f.db, &f.config, &f.by_scope(), f.caller(), None, async {
                trace_credential_binding::Entity::update_many()
                    .col_expr(
                        trace_credential_binding::Column::RetiredAt,
                        sea_orm::sea_query::Expr::value(Utc::now().fixed_offset()),
                    )
                    .filter(trace_credential_binding::Column::CredentialId.eq(&f.token.name))
                    .exec(&f.db)
                    .await
                    .unwrap();
            })
            .await,
            TracesError::UnknownScope,
        );
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), f.caller(), None).await,
            TracesError::UnknownScope,
        );
    }

    #[tokio::test]
    async fn scoped_fetch_authority_recreated_path_never_aliases_old_target() {
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        fetch_target_state(&f, "/team/app", false).await;
        trace_target::ActiveModel {
            id: Set(Uuid::new_v4().to_string()),
            target_kind: Set("native".into()),
            project_path: Set("/team/app".into()),
            backing_import_repo_id: Set(None),
            active: Set(true),
            created_at: Set(Utc::now().fixed_offset()),
        }
        .insert(&f.db)
        .await
        .unwrap();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), f.caller(), None).await,
            TracesError::UnknownScope,
        );
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.locator, f.caller(), None).await,
            TracesError::UnknownScope,
        );
    }

    #[tokio::test]
    async fn scoped_fetch_authority_uses_live_policy_not_stale_caller() {
        use crate::contract::policy::{enforcement::Enforcement, entitystore::generate_entity};
        let f = DiscoveryFixture::new(HashKind::Sha1, true).await;
        discovery_binding(&f.db, &f.principal_id, "mono_account", "account").await;
        let make = |group: Option<&str>| {
            let mut value: serde_json::Value =
                serde_json::from_str(&generate_entity(&[], "/").unwrap()).unwrap();
            if let Some(group) = group {
                value["users"].as_object_mut().unwrap().insert(
                    "User::\"current\"".into(),
                    serde_json::json!({
                        "euid": "User::\"current\"", "parents": [format!("UserGroup::\"{group}\"")]
                    }),
                );
            }
            value.to_string()
        };
        let store = SharedEntityStore::new();
        store.swap(&make(Some("admin"))).unwrap();
        let stale = store.snapshot().unwrap();
        let caller = TracesCaller::MonoAccount {
            credential_id: "account",
            username: "current",
            enforcement: Enforcement::Enforce,
            snapshot: Some(&stale),
        };
        store.swap(&make(None)).unwrap();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.swap(&make(Some("reader"))).unwrap();
        assert!(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store))
                .await
                .is_ok(),
            "current read permission suffices without ownership or write permission"
        );
        for policy in [None, Some(&SharedEntityStore::new())] {
            fetch_rejected(
                resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, policy).await,
                TracesError::UnknownScope,
            );
        }
        let off = TracesCaller::MonoAccount {
            credential_id: "account",
            username: "current",
            enforcement: Enforcement::Off,
            snapshot: Some(&stale),
        };
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), off, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.mark_dirty();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
    }
    async fn mono_fetch_token(
        f: &DiscoveryFixture,
    ) -> crate::jupiter::storage::user_storage::AuthenticatedAccessToken {
        use crate::jupiter::storage::{base_storage::BaseStorage, user_storage::UserStorage};
        let secret = "synthetic-fetch-mono-secret";
        access_token::ActiveModel {
            id: Set(8101),
            username: Set("publisher".into()),
            token: Set(secret.into()),
            created_at: Set(Utc::now().naive_utc()),
            ..Default::default()
        }
        .insert(&f.db)
        .await
        .unwrap();
        let token = UserStorage {
            base: BaseStorage::new(std::sync::Arc::new(f.db.clone())),
        }
        .authenticate_traces_access_token(secret)
        .await
        .unwrap()
        .unwrap();
        discovery_binding(
            &f.db,
            &f.principal_id,
            "mono_account",
            token.credential_id(),
        )
        .await;
        token
    }

    fn mono_fetch_policy(group: Option<&str>) -> String {
        use crate::contract::policy::entitystore::generate_entity;
        let mut value: serde_json::Value =
            serde_json::from_str(&generate_entity(&[], "/").unwrap()).unwrap();
        if let Some(group) = group {
            value["users"].as_object_mut().unwrap().insert("User::\"publisher\"".into(),
                serde_json::json!({"euid":"User::\"publisher\"", "parents":[format!("UserGroup::\"{group}\"")]}));
        }
        value.to_string()
    }

    #[tokio::test]
    async fn mono_token_fetch_snapshot_rechecks_revocation_and_replacement() {
        use crate::contract::policy::enforcement::Enforcement;
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            for mutation in 0..4 {
                let f = DiscoveryFixture::new(kind, true).await;
                let token = mono_fetch_token(&f).await;
                let store = SharedEntityStore::new();
                store.swap(&mono_fetch_policy(Some("reader"))).unwrap();
                let caller = TracesCaller::MonoAccessToken {
                    token: &token,
                    enforcement: Enforcement::Enforce,
                    snapshot: None,
                };
                let first_tip = "a".repeat(kind.hex_len());
                trace_stream::Entity::update_many()
                    .col_expr(
                        trace_stream::Column::TipOid,
                        sea_orm::sea_query::Expr::value(first_tip.clone()),
                    )
                    .filter(trace_stream::Column::Id.eq(&f.stream_id))
                    .exec(&f.db)
                    .await
                    .unwrap();
                let grant =
                    resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store))
                        .await
                        .unwrap();
                assert_eq!(grant.tip_oid(), Some(first_tip.as_str()));
                let rejected = resolve_trace_fetch_capture(
                    &f.db,
                    &f.config,
                    &f.by_scope(),
                    caller,
                    Some(&store),
                    async {
                        match mutation {
                            0 => {
                                access_token::Entity::delete_by_id(token.id())
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                            1 => {
                                access_token::Entity::update_many()
                                    .col_expr(
                                        access_token::Column::Token,
                                        sea_orm::sea_query::Expr::value(
                                            "synthetic-new-fetch-secret",
                                        ),
                                    )
                                    .filter(access_token::Column::Id.eq(token.id()))
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                            2 => {
                                access_token::Entity::update_many()
                                    .col_expr(
                                        access_token::Column::Username,
                                        sea_orm::sea_query::Expr::value("other"),
                                    )
                                    .filter(access_token::Column::Id.eq(token.id()))
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                            _ => {
                                access_token::Entity::update_many()
                                    .col_expr(
                                        access_token::Column::CreatedAt,
                                        sea_orm::sea_query::Expr::value(
                                            Utc::now().naive_utc() + chrono::Duration::seconds(1),
                                        ),
                                    )
                                    .filter(access_token::Column::Id.eq(token.id()))
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                        }
                        trace_stream::Entity::update_many()
                            .col_expr(
                                trace_stream::Column::TipOid,
                                sea_orm::sea_query::Expr::value("b".repeat(kind.hex_len())),
                            )
                            .filter(trace_stream::Column::Id.eq(&f.stream_id))
                            .exec(&f.db)
                            .await
                            .unwrap();
                    },
                )
                .await;
                fetch_rejected(rejected, TracesError::UnknownScope);
                fetch_rejected(
                    resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store))
                        .await,
                    TracesError::UnknownScope,
                );
                assert_eq!(
                    grant.tip_oid(),
                    Some(first_tip.as_str()),
                    "an already captured grant keeps its original point-in-time snapshot"
                );
            }
        }
    }

    #[tokio::test]
    async fn mono_token_fetch_uses_current_policy_and_retirement() {
        use crate::contract::policy::enforcement::Enforcement;
        let f = DiscoveryFixture::new(HashKind::Sha256, true).await;
        let token = mono_fetch_token(&f).await;
        let store = SharedEntityStore::new();
        store.swap(&mono_fetch_policy(Some("admin"))).unwrap();
        let stale = store.snapshot().unwrap();
        let caller = TracesCaller::MonoAccessToken {
            token: &token,
            enforcement: Enforcement::Enforce,
            snapshot: Some(&stale),
        };
        store.swap(&mono_fetch_policy(None)).unwrap();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.swap(&mono_fetch_policy(Some("reader"))).unwrap();
        assert!(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store))
                .await
                .is_ok()
        );
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, None).await,
            TracesError::UnknownScope,
        );
        let off = TracesCaller::MonoAccessToken {
            token: &token,
            enforcement: Enforcement::Off,
            snapshot: Some(&stale),
        };
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), off, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.mark_dirty();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.swap(&mono_fetch_policy(Some("reader"))).unwrap();
        trace_credential_binding::Entity::update_many()
            .col_expr(
                trace_credential_binding::Column::RetiredAt,
                sea_orm::sea_query::Expr::value(Utc::now().fixed_offset()),
            )
            .filter(trace_credential_binding::Column::Namespace.eq("mono_account"))
            .filter(trace_credential_binding::Column::CredentialId.eq(token.credential_id()))
            .exec(&f.db)
            .await
            .unwrap();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
    }

    async fn mono_fetch_ssh_key(
        f: &DiscoveryFixture,
    ) -> crate::ceres::traces::auth::AuthenticatedSshKey {
        use russh::keys::{HashAlg, PublicKey};

        let text =
            "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqvkVqjzI9K4TDbjKjktkiHFdBzxv88ZUFl/XtNwF";
        let public_key = PublicKey::from_openssh(text).unwrap();
        ssh_keys::ActiveModel {
            id: Set(8201),
            username: Set("publisher".into()),
            title: Set("synthetic fetch key".into()),
            ssh_key: Set(text.into()),
            finger: Set(public_key.fingerprint(HashAlg::Sha256).to_string()),
            created_at: Set(Utc::now().naive_utc()),
        }
        .insert(&f.db)
        .await
        .unwrap();
        let key = crate::ceres::traces::auth::authenticate_traces_ssh_key(&f.db, &public_key)
            .await
            .unwrap()
            .unwrap();
        discovery_binding(&f.db, &f.principal_id, "mono_account", key.credential_id()).await;
        key
    }

    #[tokio::test]
    async fn static_scoped_ssh_key_fetch_snapshot_rechecks_both_bindings_and_key() {
        for kind in [HashKind::Sha1, HashKind::Sha256] {
            for mutation in 0..3 {
                let f = DiscoveryFixture::new(kind, true).await;
                let key = mono_fetch_ssh_key(&f).await;
                let mut token = f.token.clone();
                token.name = format!("trace-ssh-key:{}", key.id());
                discovery_binding(&f.db, &f.principal_id, "static_push_token", &token.name).await;
                let caller = TracesCaller::StaticScopedSshKey {
                    key: &key,
                    token: &token,
                };
                let tip = "a".repeat(kind.hex_len());
                trace_stream::Entity::update_many()
                    .col_expr(
                        trace_stream::Column::TipOid,
                        sea_orm::sea_query::Expr::value(tip.clone()),
                    )
                    .filter(trace_stream::Column::Id.eq(&f.stream_id))
                    .exec(&f.db)
                    .await
                    .unwrap();
                let grant = resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, None)
                    .await
                    .unwrap();
                assert_eq!(grant.tip_oid(), Some(tip.as_str()));
                let rejected = resolve_trace_fetch_capture(
                    &f.db,
                    &f.config,
                    &f.by_scope(),
                    caller,
                    None,
                    async {
                        match mutation {
                            0 | 1 => {
                                let (namespace, id) = if mutation == 0 {
                                    ("static_push_token", token.name.as_str())
                                } else {
                                    ("mono_account", key.credential_id())
                                };
                                trace_credential_binding::Entity::update_many()
                                    .col_expr(
                                        trace_credential_binding::Column::RetiredAt,
                                        sea_orm::sea_query::Expr::value(Utc::now().fixed_offset()),
                                    )
                                    .filter(
                                        trace_credential_binding::Column::Namespace.eq(namespace),
                                    )
                                    .filter(trace_credential_binding::Column::CredentialId.eq(id))
                                    .filter(trace_credential_binding::Column::RetiredAt.is_null())
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                            _ => {
                                ssh_keys::Entity::delete_by_id(key.id())
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                        }
                    },
                )
                .await;
                fetch_rejected(rejected, TracesError::UnknownScope);
            }
        }
    }

    #[tokio::test]
    async fn mono_ssh_key_fetch_snapshot_rechecks_source_replacement_and_ambiguity() {
        use crate::contract::policy::enforcement::Enforcement;

        for kind in [HashKind::Sha1, HashKind::Sha256] {
            for mutation in 0..6 {
                let f = DiscoveryFixture::new(kind, true).await;
                let key = mono_fetch_ssh_key(&f).await;
                let store = SharedEntityStore::new();
                store.swap(&mono_fetch_policy(Some("reader"))).unwrap();
                let caller = TracesCaller::MonoSshKey {
                    key: &key,
                    enforcement: Enforcement::Enforce,
                    snapshot: None,
                };
                let first_tip = "a".repeat(kind.hex_len());
                trace_stream::Entity::update_many()
                    .col_expr(
                        trace_stream::Column::TipOid,
                        sea_orm::sea_query::Expr::value(first_tip.clone()),
                    )
                    .filter(trace_stream::Column::Id.eq(&f.stream_id))
                    .exec(&f.db)
                    .await
                    .unwrap();
                let grant =
                    resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store))
                        .await
                        .unwrap();
                assert_eq!(grant.tip_oid(), Some(first_tip.as_str()));
                let rejected = resolve_trace_fetch_capture(
                    &f.db,
                    &f.config,
                    &f.by_scope(),
                    caller,
                    Some(&store),
                    async {
                        match mutation {
                            0 => {
                                ssh_keys::Entity::delete_by_id(key.id())
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                            1..=4 => {
                                let (column, value) = match mutation {
                                    1 => (
                                        ssh_keys::Column::SshKey,
                                        sea_orm::Value::from("synthetic replacement key"),
                                    ),
                                    2 => {
                                        (ssh_keys::Column::Username, sea_orm::Value::from("other"))
                                    }
                                    3 => (
                                        ssh_keys::Column::Finger,
                                        sea_orm::Value::from("synthetic replacement fingerprint"),
                                    ),
                                    _ => (
                                        ssh_keys::Column::CreatedAt,
                                        sea_orm::Value::from(
                                            Utc::now().naive_utc() + chrono::Duration::seconds(1),
                                        ),
                                    ),
                                };
                                ssh_keys::Entity::update_many()
                                    .col_expr(column, sea_orm::sea_query::Expr::value(value))
                                    .filter(ssh_keys::Column::Id.eq(key.id()))
                                    .exec(&f.db)
                                    .await
                                    .unwrap();
                            }
                            _ => {
                                let mut duplicate = ssh_keys::Entity::find_by_id(key.id())
                                    .one(&f.db)
                                    .await
                                    .unwrap()
                                    .unwrap()
                                    .into_active_model();
                                duplicate.id = Set(key.id() + 1);
                                duplicate.username = Set("other".into());
                                duplicate.insert(&f.db).await.unwrap();
                            }
                        }
                        trace_stream::Entity::update_many()
                            .col_expr(
                                trace_stream::Column::TipOid,
                                sea_orm::sea_query::Expr::value("b".repeat(kind.hex_len())),
                            )
                            .filter(trace_stream::Column::Id.eq(&f.stream_id))
                            .exec(&f.db)
                            .await
                            .unwrap();
                    },
                )
                .await;
                fetch_rejected(rejected, TracesError::UnknownScope);
                fetch_rejected(
                    resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store))
                        .await,
                    TracesError::UnknownScope,
                );
                assert_eq!(grant.tip_oid(), Some(first_tip.as_str()));
            }
        }
    }

    #[tokio::test]
    async fn mono_ssh_key_fetch_uses_current_policy_and_retirement() {
        use crate::contract::policy::enforcement::Enforcement;

        let f = DiscoveryFixture::new(HashKind::Sha256, true).await;
        let key = mono_fetch_ssh_key(&f).await;
        let store = SharedEntityStore::new();
        store.swap(&mono_fetch_policy(Some("admin"))).unwrap();
        let stale = store.snapshot().unwrap();
        let caller = TracesCaller::MonoSshKey {
            key: &key,
            enforcement: Enforcement::Enforce,
            snapshot: Some(&stale),
        };
        store.swap(&mono_fetch_policy(None)).unwrap();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
        let shadow = TracesCaller::MonoSshKey {
            key: &key,
            enforcement: Enforcement::Shadow,
            snapshot: Some(&stale),
        };
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), shadow, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.swap(&mono_fetch_policy(Some("reader"))).unwrap();
        assert!(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store))
                .await
                .is_ok()
        );
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, None).await,
            TracesError::UnknownScope,
        );
        let off = TracesCaller::MonoSshKey {
            key: &key,
            enforcement: Enforcement::Off,
            snapshot: Some(&stale),
        };
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), off, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.mark_dirty();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
        store.swap(&mono_fetch_policy(Some("reader"))).unwrap();
        trace_credential_binding::Entity::update_many()
            .col_expr(
                trace_credential_binding::Column::RetiredAt,
                sea_orm::sea_query::Expr::value(Utc::now().fixed_offset()),
            )
            .filter(trace_credential_binding::Column::Namespace.eq("mono_account"))
            .filter(trace_credential_binding::Column::CredentialId.eq(key.credential_id()))
            .exec(&f.db)
            .await
            .unwrap();
        fetch_rejected(
            resolve_trace_fetch(&f.db, &f.config, &f.by_scope(), caller, Some(&store)).await,
            TracesError::UnknownScope,
        );
    }
}
