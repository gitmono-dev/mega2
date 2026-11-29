//! Metadata-only committed-event projection and static target filters (WH-10).

use bytes::Bytes;
use serde::Serialize;
use uuid::Uuid;

use crate::{
    common::errors::MegaError,
    config::{StorageEventsTargetConfig, validate::validate_storage_events_canonical_path},
};

pub const MAX_ENVELOPE_BYTES: usize = 16 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventType {
    RepoPush,
    OciManifestPublished,
    LfsObjectUploaded,
    LfsMediaFinalized,
    /// Outbound GitHub sync committed state transition (`plan-20260920` `OX-51`).
    GithubSyncStateChanged,
}

impl EventType {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::RepoPush => "repo.push",
            Self::OciManifestPublished => "oci.manifest.published",
            Self::LfsObjectUploaded => "lfs.object.uploaded",
            Self::LfsMediaFinalized => "lfs.media.finalized",
            Self::GithubSyncStateChanged => "github_sync.state_changed",
        }
    }
}

/// Closed transition enum for `github_sync.state_changed` (`OX-51` AC-2, `ADR-OX-04`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GithubSyncStateTransition {
    Pushed,
    Parked,
    Aborted,
    SelfCompleted,
}

impl GithubSyncStateTransition {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Pushed => "pushed",
            Self::Parked => "parked",
            Self::Aborted => "aborted",
            Self::SelfCompleted => "self_completed",
        }
    }

    /// Strictly parse one of the four frozen transition literals; rejects unknown
    /// transitions (`OX-51` AC-2).
    pub fn parse(raw: &str) -> Result<Self, ProjectionDrop> {
        match raw {
            "pushed" => Ok(Self::Pushed),
            "parked" => Ok(Self::Parked),
            "aborted" => Ok(Self::Aborted),
            "self_completed" => Ok(Self::SelfCompleted),
            _ => Err(ProjectionDrop::InvalidEvent),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventSource {
    Git,
    Oci,
    Lfs,
}

impl EventSource {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Git => "git",
            Self::Oci => "oci",
            Self::Lfs => "lfs",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EventScope {
    Git { repo_path: String },
    Oci { oci_repository: String },
    LfsUnscoped,
    Media { repo_path: String },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum EventData {
    RepoPush {
        push_id: String,
        operation_id: String,
        ref_name: String,
        old_oid: String,
        requested_oid: String,
        landed_oid: String,
    },
    OciManifestPublished {
        digest: String,
        reference: String,
        media_type: String,
        size: u64,
    },
    LfsObjectUploaded {
        oid: String,
        size: u64,
    },
    LfsMediaFinalized {
        oid: String,
        size: u64,
        manifest_id: String,
    },
    /// Typed payload for `github_sync.state_changed` (`OX-51`, `ADR-OX-04`).
    GithubSyncStateChanged {
        binding_id: String,
        path: String,
        outbox_row_id: Option<i64>,
        transition: GithubSyncStateTransition,
        reason: Option<String>,
        old_oid: Option<String>,
        new_oid: Option<String>,
        observed_remote_oid: Option<String>,
        occurred_at: u64,
    },
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CommittedEvent {
    pub event_id: Uuid,
    pub event_type: EventType,
    pub occurred_at: u64,
    pub source: EventSource,
    pub scope: EventScope,
    pub data: EventData,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProjectionDrop {
    Size,
    InvalidEvent,
    InvalidScope,
}

pub fn validate_canonical_path(path: &str) -> Result<(), MegaError> {
    validate_storage_events_canonical_path(path)
}

pub fn path_filter_matches(filter: &str, path: &str) -> bool {
    if filter == "/" {
        return true;
    }
    path == filter || path.starts_with(&format!("{filter}/"))
}

pub fn project(event: &CommittedEvent) -> Result<Bytes, ProjectionDrop> {
    if !scope_matches_type(event) {
        return Err(ProjectionDrop::InvalidScope);
    }
    validate_scope_and_data(event)?;
    let envelope = Envelope::from_event(event)?;
    let body = serde_json::to_vec(&envelope).map_err(|_| ProjectionDrop::InvalidEvent)?;
    if body.len() > MAX_ENVELOPE_BYTES {
        return Err(ProjectionDrop::Size);
    }
    Ok(Bytes::from(body))
}

/// Defense-in-depth wire safety check for `github_sync.state_changed` (`OX-139`).
///
/// Rejects strings carrying private-key headers, bearer/GitHub tokens,
/// credentialed or raw remote URLs, git/SSH stderr markers, or raw pack markers.
pub(crate) fn contains_sync_event_sensitive_wire_marker(value: &str) -> bool {
    if value.bytes().any(|b| b.is_ascii_control()) {
        return true;
    }
    let lowered = value.to_ascii_lowercase();
    [
        "ghp_",
        "github_pat_",
        "gho_",
        "begin ",
        "private key",
        "openssh",
        "bearer ",
        "basic ",
        "vault://",
        "https://",
        "http://",
        "ssh://",
        "git@",
        "://",
        "stderr",
        "fatal:",
        "remote:",
        "pack\0",
        "packfile",
    ]
    .iter()
    .any(|needle| lowered.contains(needle))
}

/// Crate-internal JSON wire projection for `github_sync.state_changed`,
/// invoked exclusively through `OX-139`'s typed serializer accepting `OX-88`'s
/// `GithubSyncEventPayload`.
pub(crate) fn project_github_sync_wire_json(
    event: &CommittedEvent,
) -> Result<Bytes, ProjectionDrop> {
    if event.event_type != EventType::GithubSyncStateChanged {
        return Err(ProjectionDrop::InvalidEvent);
    }
    let bytes = project(event)?;
    let text = std::str::from_utf8(&bytes).map_err(|_| ProjectionDrop::InvalidEvent)?;
    if contains_sync_event_sensitive_wire_marker(text) {
        return Err(ProjectionDrop::InvalidEvent);
    }
    Ok(bytes)
}

pub fn select_targets<'a>(
    event: &CommittedEvent,
    targets: &'a [StorageEventsTargetConfig],
) -> Vec<&'a StorageEventsTargetConfig> {
    targets
        .iter()
        .filter(|target| target_matches(event, target))
        .collect()
}

fn target_matches(event: &CommittedEvent, target: &StorageEventsTargetConfig) -> bool {
    if !target
        .events
        .iter()
        .any(|item| item == event.event_type.as_str())
    {
        return false;
    }
    match &event.scope {
        EventScope::Git { repo_path } | EventScope::Media { repo_path } => {
            let filters = if matches!(event.scope, EventScope::Media { .. }) {
                &target.lfs_paths
            } else {
                &target.git_paths
            };
            !filters.is_empty()
                && validate_canonical_path(repo_path).is_ok()
                && filters
                    .iter()
                    .any(|filter| path_filter_matches(filter, repo_path))
        }
        EventScope::Oci { oci_repository } => {
            !target.oci_repositories.is_empty()
                && target
                    .oci_repositories
                    .iter()
                    .any(|name| name == oci_repository)
        }
        EventScope::LfsUnscoped => target.include_unscoped_lfs,
    }
}

fn scope_matches_type(event: &CommittedEvent) -> bool {
    matches!(
        (event.event_type, event.source, &event.scope, &event.data),
        (
            EventType::RepoPush,
            EventSource::Git,
            EventScope::Git { .. },
            EventData::RepoPush { .. }
        ) | (
            EventType::GithubSyncStateChanged,
            EventSource::Git,
            EventScope::Git { .. },
            EventData::GithubSyncStateChanged { .. }
        ) | (
            EventType::OciManifestPublished,
            EventSource::Oci,
            EventScope::Oci { .. },
            EventData::OciManifestPublished { .. }
        ) | (
            EventType::LfsObjectUploaded,
            EventSource::Lfs,
            EventScope::LfsUnscoped,
            EventData::LfsObjectUploaded { .. }
        ) | (
            EventType::LfsMediaFinalized,
            EventSource::Lfs,
            EventScope::Media { .. },
            EventData::LfsMediaFinalized { .. }
        )
    )
}

fn validate_scope_and_data(event: &CommittedEvent) -> Result<(), ProjectionDrop> {
    match &event.scope {
        EventScope::Git { repo_path } | EventScope::Media { repo_path } => {
            validate_canonical_path(repo_path).map_err(|_| ProjectionDrop::InvalidScope)?;
            require_nonempty(repo_path)?;
        }
        EventScope::Oci { oci_repository } => require_nonempty(oci_repository)?,
        EventScope::LfsUnscoped => {}
    }
    match &event.data {
        EventData::RepoPush {
            push_id,
            operation_id,
            ref_name,
            old_oid,
            requested_oid,
            landed_oid,
        } => {
            require_nonempty(push_id)?;
            require_nonempty(operation_id)?;
            require_nonempty(ref_name)?;
            require_oid(old_oid)?;
            require_oid(requested_oid)?;
            require_oid(landed_oid)?;
        }
        EventData::OciManifestPublished {
            digest,
            reference,
            media_type,
            size: _,
        } => {
            require_nonempty(digest)?;
            require_nonempty(reference)?;
            require_nonempty(media_type)?;
        }
        EventData::LfsObjectUploaded { oid, size: _ } => require_oid(oid)?,
        EventData::LfsMediaFinalized {
            oid,
            size: _,
            manifest_id,
        } => {
            require_oid(oid)?;
            require_nonempty(manifest_id)?;
        }
        EventData::GithubSyncStateChanged {
            binding_id,
            path,
            outbox_row_id: _,
            transition: _,
            reason,
            old_oid,
            new_oid,
            observed_remote_oid,
            occurred_at: _,
        } => {
            if event.event_type != EventType::GithubSyncStateChanged {
                return Err(ProjectionDrop::InvalidEvent);
            }
            require_nonempty(binding_id)?;
            if contains_sync_event_sensitive_wire_marker(binding_id) {
                return Err(ProjectionDrop::InvalidEvent);
            }
            validate_canonical_path(path).map_err(|_| ProjectionDrop::InvalidScope)?;
            require_nonempty(path)?;
            if let EventScope::Git { repo_path } = &event.scope
                && repo_path != path
            {
                return Err(ProjectionDrop::InvalidScope);
            }
            if let Some(reason) = reason {
                require_nonempty(reason)?;
                if contains_sync_event_sensitive_wire_marker(reason) {
                    return Err(ProjectionDrop::InvalidEvent);
                }
            }
            if let Some(oid) = old_oid {
                require_oid(oid)?;
            }
            if let Some(oid) = new_oid {
                require_oid(oid)?;
            }
            if let Some(oid) = observed_remote_oid {
                require_oid(oid)?;
            }
        }
    }
    Ok(())
}

fn require_nonempty(value: &str) -> Result<(), ProjectionDrop> {
    if value.is_empty() || value.len() > 4096 {
        Err(ProjectionDrop::InvalidEvent)
    } else {
        Ok(())
    }
}

fn require_oid(value: &str) -> Result<(), ProjectionDrop> {
    require_nonempty(value)?;
    if value.bytes().all(|b| b.is_ascii_hexdigit())
        && value.bytes().all(|b| !b.is_ascii_uppercase())
    {
        Ok(())
    } else {
        Err(ProjectionDrop::InvalidEvent)
    }
}

#[derive(Serialize)]
struct Envelope {
    schema_version: u8,
    event_id: String,
    event_type: &'static str,
    occurred_at: u64,
    source: &'static str,
    scope: EnvelopeScope,
    data: serde_json::Value,
}

#[derive(Serialize)]
struct EnvelopeScope {
    tenant_id: Option<String>,
    repo_path: Option<String>,
    oci_repository: Option<String>,
}

impl Envelope {
    fn from_event(event: &CommittedEvent) -> Result<Self, ProjectionDrop> {
        Ok(Self {
            schema_version: 1,
            event_id: event.event_id.to_string(),
            event_type: event.event_type.as_str(),
            occurred_at: event.occurred_at,
            source: event.source.as_str(),
            scope: match &event.scope {
                EventScope::Git { repo_path } | EventScope::Media { repo_path } => EnvelopeScope {
                    tenant_id: None,
                    repo_path: Some(repo_path.clone()),
                    oci_repository: None,
                },
                EventScope::Oci { oci_repository } => EnvelopeScope {
                    tenant_id: None,
                    repo_path: None,
                    oci_repository: Some(oci_repository.clone()),
                },
                EventScope::LfsUnscoped => EnvelopeScope {
                    tenant_id: None,
                    repo_path: None,
                    oci_repository: None,
                },
            },
            data: data_value(&event.data)?,
        })
    }
}

fn data_value(data: &EventData) -> Result<serde_json::Value, ProjectionDrop> {
    match data {
        EventData::RepoPush {
            push_id,
            operation_id,
            ref_name,
            old_oid,
            requested_oid,
            landed_oid,
        } => Ok(serde_json::json!({
            "push_id": push_id,
            "operation_id": operation_id,
            "ref_name": ref_name,
            "old_oid": old_oid,
            "requested_oid": requested_oid,
            "landed_oid": landed_oid,
        })),
        EventData::OciManifestPublished {
            digest,
            reference,
            media_type,
            size,
        } => Ok(serde_json::json!({
            "digest": digest,
            "reference": reference,
            "media_type": media_type,
            "size": size,
        })),
        EventData::LfsObjectUploaded { oid, size } => Ok(serde_json::json!({
            "oid": oid,
            "size": size,
            "transfer": "basic",
        })),
        EventData::LfsMediaFinalized {
            oid,
            size,
            manifest_id,
        } => Ok(serde_json::json!({
            "oid": oid,
            "size": size,
            "manifest_id": manifest_id,
            "transfer": "fastcdc",
        })),
        EventData::GithubSyncStateChanged {
            binding_id,
            path,
            outbox_row_id,
            transition,
            reason,
            old_oid,
            new_oid,
            observed_remote_oid,
            occurred_at,
        } => Ok(serde_json::json!({
            "binding_id": binding_id,
            "path": path,
            "outbox_row_id": outbox_row_id,
            "transition": transition.as_str(),
            "reason": reason,
            "old_oid": old_oid,
            "new_oid": new_oid,
            "observed_remote_oid": observed_remote_oid,
            "occurred_at": occurred_at,
        })),
    }
}

#[cfg(test)]
mod tests {
    use uuid::Uuid;

    use super::*;
    use crate::config::StorageEventsTargetConfig;

    fn uuid() -> Uuid {
        Uuid::parse_str("11111111-1111-4111-8111-111111111111").expect("uuid")
    }

    fn sample_target() -> StorageEventsTargetConfig {
        StorageEventsTargetConfig {
            id: "ops-main".to_string(),
            url: "https://events.example.invalid/ingest".to_string(),
            secret_ref: "vault://secret/config/example/storage_events/targets/ops-main/hmac#value"
                .to_string(),
            events: vec![
                "repo.push".to_string(),
                "oci.manifest.published".to_string(),
                "lfs.object.uploaded".to_string(),
                "lfs.media.finalized".to_string(),
            ],
            git_paths: vec!["/team/a".to_string()],
            oci_repositories: vec!["team/image".to_string()],
            lfs_paths: vec!["/team/a".to_string()],
            include_unscoped_lfs: true,
        }
    }

    fn assert_no_leak(body: &Bytes) {
        let value: serde_json::Value = serde_json::from_slice(body).expect("json");
        let text = std::str::from_utf8(body).expect("utf8");
        assert!(value.get("actor").is_none(), "{text}");
        assert!(value.get("object_key").is_none(), "{text}");
        assert!(value.get("prompt").is_none(), "{text}");
        assert!(value.pointer("/data/raw").is_none(), "{text}");
        assert!(!text.contains("https://"), "{text}");
        assert!(!text.contains("object_key"), "{text}");
    }

    #[test]
    fn metadata_projection_budget() {
        let events = [
            CommittedEvent {
                event_id: uuid(),
                event_type: EventType::RepoPush,
                occurred_at: 1_700_000_000,
                source: EventSource::Git,
                scope: EventScope::Git {
                    repo_path: "/team/a".to_string(),
                },
                data: EventData::RepoPush {
                    push_id: "p1".to_string(),
                    operation_id: "op1".to_string(),
                    ref_name: "refs/heads/main".to_string(),
                    old_oid: "aa".to_string(),
                    requested_oid: "bb".to_string(),
                    landed_oid: "cc".to_string(),
                },
            },
            CommittedEvent {
                event_id: uuid(),
                event_type: EventType::OciManifestPublished,
                occurred_at: 1_700_000_000,
                source: EventSource::Oci,
                scope: EventScope::Oci {
                    oci_repository: "team/image".to_string(),
                },
                data: EventData::OciManifestPublished {
                    digest: "sha256:abc".to_string(),
                    reference: "latest".to_string(),
                    media_type: "application/vnd.oci.image.manifest.v1+json".to_string(),
                    size: 12,
                },
            },
            CommittedEvent {
                event_id: uuid(),
                event_type: EventType::LfsObjectUploaded,
                occurred_at: 1_700_000_000,
                source: EventSource::Lfs,
                scope: EventScope::LfsUnscoped,
                data: EventData::LfsObjectUploaded {
                    oid: "ab".to_string(),
                    size: 4,
                },
            },
            CommittedEvent {
                event_id: uuid(),
                event_type: EventType::LfsMediaFinalized,
                occurred_at: 1_700_000_000,
                source: EventSource::Lfs,
                scope: EventScope::Media {
                    repo_path: "/team/a".to_string(),
                },
                data: EventData::LfsMediaFinalized {
                    oid: "cd".to_string(),
                    size: 8,
                    manifest_id: "m1".to_string(),
                },
            },
        ];
        for event in &events {
            let body = project(event).expect("project");
            assert!(body.len() <= MAX_ENVELOPE_BYTES);
            assert_no_leak(&body);
            let value: serde_json::Value = serde_json::from_slice(&body).expect("json");
            assert_eq!(value["schema_version"], 1);
            assert!(value["scope"].is_object());
            assert_eq!(
                value["scope"].get("tenant_id"),
                Some(&serde_json::Value::Null)
            );
            assert!(
                value["scope"].get("repo_path").is_some()
                    || value["scope"].get("repo_path") == Some(&serde_json::Value::Null)
            );
            assert!(value["scope"].get("oci_repository").is_some());
            assert!(value.get("actor").is_none());
        }

        let lfs_body = project(&events[2]).expect("lfs golden");
        assert_eq!(
            std::str::from_utf8(&lfs_body).expect("utf8"),
            r#"{"schema_version":1,"event_id":"11111111-1111-4111-8111-111111111111","event_type":"lfs.object.uploaded","occurred_at":1700000000,"source":"lfs","scope":{"tenant_id":null,"repo_path":null,"oci_repository":null},"data":{"oid":"ab","size":4,"transfer":"basic"}}"#
        );

        let mut oversized = events[0].clone();
        oversized.data = EventData::RepoPush {
            push_id: "aa".repeat(2000),
            operation_id: "bb".repeat(2000),
            ref_name: "cc".repeat(2000),
            old_oid: "dd".repeat(2000),
            requested_oid: "ee".repeat(2000),
            landed_oid: "ff".repeat(2000),
        };
        assert_eq!(project(&oversized), Err(ProjectionDrop::Size));
    }

    #[test]
    fn scope_isolation_matrix() {
        assert!(validate_canonical_path("/").is_ok());
        assert!(validate_canonical_path("/team/a").is_ok());
        assert!(validate_canonical_path("/team/a/b").is_ok());
        assert!(validate_canonical_path("/team/ab").is_ok());
        assert!(validate_canonical_path("team/a").is_err());
        assert!(validate_canonical_path("/team/a/").is_err());
        assert!(validate_canonical_path("/team//a").is_err());
        assert!(validate_canonical_path("/team/./a").is_err());
        assert!(validate_canonical_path("/team/../a").is_err());
        assert!(validate_canonical_path("/team/%61").is_err());
        assert!(validate_canonical_path(" /team/a").is_err());

        assert!(path_filter_matches("/team/a", "/team/a"));
        assert!(path_filter_matches("/team/a", "/team/a/b"));
        assert!(!path_filter_matches("/team/a", "/team/ab"));
        assert!(path_filter_matches("/", "/team/a"));

        let mut target = sample_target();
        let git = CommittedEvent {
            event_id: uuid(),
            event_type: EventType::RepoPush,
            occurred_at: 1,
            source: EventSource::Git,
            scope: EventScope::Git {
                repo_path: "/team/a/b".to_string(),
            },
            data: EventData::RepoPush {
                push_id: "p1".to_string(),
                operation_id: "op1".to_string(),
                ref_name: "refs/heads/main".to_string(),
                old_oid: "aa".to_string(),
                requested_oid: "bb".to_string(),
                landed_oid: "cc".to_string(),
            },
        };
        assert_eq!(select_targets(&git, std::slice::from_ref(&target)).len(), 1);
        let sibling = CommittedEvent {
            scope: EventScope::Git {
                repo_path: "/team/ab".to_string(),
            },
            ..git.clone()
        };
        assert!(select_targets(&sibling, std::slice::from_ref(&target)).is_empty());

        let oci = CommittedEvent {
            event_id: uuid(),
            event_type: EventType::OciManifestPublished,
            occurred_at: 1,
            source: EventSource::Oci,
            scope: EventScope::Oci {
                oci_repository: "team/image".to_string(),
            },
            data: EventData::OciManifestPublished {
                digest: "sha256:ab".to_string(),
                reference: "latest".to_string(),
                media_type: "application/vnd.oci.image.manifest.v1+json".to_string(),
                size: 1,
            },
        };
        assert_eq!(select_targets(&oci, std::slice::from_ref(&target)).len(), 1);
        let oci_prefix = CommittedEvent {
            scope: EventScope::Oci {
                oci_repository: "team/image/child".to_string(),
            },
            ..oci.clone()
        };
        assert!(select_targets(&oci_prefix, std::slice::from_ref(&target)).is_empty());

        let lfs = CommittedEvent {
            event_id: uuid(),
            event_type: EventType::LfsObjectUploaded,
            occurred_at: 1,
            source: EventSource::Lfs,
            scope: EventScope::LfsUnscoped,
            data: EventData::LfsObjectUploaded {
                oid: "ab".to_string(),
                size: 1,
            },
        };
        assert_eq!(select_targets(&lfs, std::slice::from_ref(&target)).len(), 1);
        target.include_unscoped_lfs = false;
        assert!(select_targets(&lfs, std::slice::from_ref(&target)).is_empty());
    }

    /// `OX-51` VER-1 (AC-1, AC-2):
    /// - `github_sync.state_changed` projects onto version-1 envelope matching
    ///   the frozen `ADR-OX-04` / `OX-50` golden JSON.
    /// - All four typed `GithubSyncStateTransition` variants (`pushed`, `parked`,
    ///   `aborted`, `self_completed`) project cleanly; unknown transition literals
    ///   are rejected with `ProjectionDrop::InvalidEvent`.
    #[test]
    fn github_sync_state_changed_golden() {
        let event_id = Uuid::parse_str("0195a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b").expect("uuid");
        let oid_old = "1".repeat(40);
        let oid_new = "2".repeat(40);

        let pushed = CommittedEvent {
            event_id,
            event_type: EventType::GithubSyncStateChanged,
            occurred_at: 1_764_400_000,
            source: EventSource::Git,
            scope: EventScope::Git {
                repo_path: "/project/core".to_owned(),
            },
            data: EventData::GithubSyncStateChanged {
                binding_id: "core".to_owned(),
                path: "/project/core".to_owned(),
                outbox_row_id: Some(42),
                transition: GithubSyncStateTransition::Pushed,
                reason: None,
                old_oid: Some(oid_old.clone()),
                new_oid: Some(oid_new.clone()),
                observed_remote_oid: Some(oid_new.clone()),
                occurred_at: 1_764_400_000,
            },
        };
        let bytes = project(&pushed).expect("project pushed golden");
        assert_no_leak(&bytes);
        let actual: serde_json::Value = serde_json::from_slice(&bytes).expect("json");
        let expected = serde_json::json!({
            "schema_version": 1,
            "event_id": "0195a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b",
            "event_type": "github_sync.state_changed",
            "occurred_at": 1_764_400_000_u64,
            "source": "git",
            "scope": {
                "tenant_id": null,
                "repo_path": "/project/core",
                "oci_repository": null
            },
            "data": {
                "binding_id": "core",
                "path": "/project/core",
                "outbox_row_id": 42,
                "transition": "pushed",
                "reason": null,
                "old_oid": oid_old,
                "new_oid": oid_new,
                "observed_remote_oid": oid_new,
                "occurred_at": 1_764_400_000_u64
            }
        });
        assert_eq!(actual, expected, "golden JSON mismatch");

        // AC-2: all four typed transitions round-trip through parse + projection.
        for (literal, variant) in [
            ("pushed", GithubSyncStateTransition::Pushed),
            ("parked", GithubSyncStateTransition::Parked),
            ("aborted", GithubSyncStateTransition::Aborted),
            ("self_completed", GithubSyncStateTransition::SelfCompleted),
        ] {
            assert_eq!(GithubSyncStateTransition::parse(literal), Ok(variant));
            assert_eq!(variant.as_str(), literal);
            let ev = CommittedEvent {
                data: EventData::GithubSyncStateChanged {
                    binding_id: "core".to_owned(),
                    path: "/project/core".to_owned(),
                    outbox_row_id: None,
                    transition: variant,
                    reason: (variant != GithubSyncStateTransition::Pushed)
                        .then(|| "remote_diverged".to_owned()),
                    old_oid: Some("a".repeat(40)),
                    new_oid: Some("b".repeat(40)),
                    observed_remote_oid: Some("c".repeat(40)),
                    occurred_at: 1_764_400_001,
                },
                ..pushed.clone()
            };
            let body = project(&ev).expect("project variant");
            let val: serde_json::Value = serde_json::from_slice(&body).expect("json");
            assert_eq!(val["event_type"], "github_sync.state_changed");
            assert_eq!(val["data"]["transition"], literal);
        }

        // AC-2: unknown transitions are rejected.
        for unknown in ["", "cursor_reset", "idle", "running", "PUSHED", "failed"] {
            assert_eq!(
                GithubSyncStateTransition::parse(unknown),
                Err(ProjectionDrop::InvalidEvent),
                "unknown transition '{unknown}' must be rejected"
            );
        }
    }

    /// `OX-87` VER-1 (AC-1..AC-3):
    /// - AC-1: Non-Git scope/source, missing path, non-canonical Git paths, and
    ///   mismatched `scope.repo_path != data.path` are rejected (`InvalidScope`).
    /// - AC-2: `github_sync.state_changed` envelopes exceeding `MAX_ENVELOPE_BYTES`
    ///   (16 KiB) are rejected with `ProjectionDrop::Size` without truncation.
    /// - AC-3: Existing event types (`repo.push`, `oci.manifest.published`,
    ///   `lfs.object.uploaded`, `lfs.media.finalized`) retain identical golden
    ///   envelopes and scope validation.
    #[test]
    fn github_sync_event_admission_and_legacy() {
        let valid_sync = CommittedEvent {
            event_id: uuid(),
            event_type: EventType::GithubSyncStateChanged,
            occurred_at: 1_764_400_000,
            source: EventSource::Git,
            scope: EventScope::Git {
                repo_path: "/project/core".to_owned(),
            },
            data: EventData::GithubSyncStateChanged {
                binding_id: "core".to_owned(),
                path: "/project/core".to_owned(),
                outbox_row_id: Some(7),
                transition: GithubSyncStateTransition::Parked,
                reason: Some("remote_diverged".to_owned()),
                old_oid: Some("1".repeat(40)),
                new_oid: Some("2".repeat(40)),
                observed_remote_oid: Some("3".repeat(40)),
                occurred_at: 1_764_400_000,
            },
        };
        assert!(project(&valid_sync).is_ok());

        // AC-1: Non-Git scopes rejected.
        for bad_scope in [
            EventScope::Oci {
                oci_repository: "acme/app".to_owned(),
            },
            EventScope::LfsUnscoped,
            EventScope::Media {
                repo_path: "/project/core".to_owned(),
            },
        ] {
            let mut ev = valid_sync.clone();
            ev.scope = bad_scope;
            assert_eq!(project(&ev), Err(ProjectionDrop::InvalidScope));
        }

        // AC-1: Non-Git sources rejected.
        for bad_source in [EventSource::Oci, EventSource::Lfs] {
            let mut ev = valid_sync.clone();
            ev.source = bad_source;
            assert_eq!(project(&ev), Err(ProjectionDrop::InvalidScope));
        }

        // AC-1: Missing or non-canonical Git paths rejected.
        for bad_path in [
            "",
            "project/core",
            "/project/core/",
            "/project//core",
            "/project/./core",
            "/project/../core",
            "/project/%61",
            " /project/core",
        ] {
            let mut ev = valid_sync.clone();
            ev.scope = EventScope::Git {
                repo_path: bad_path.to_owned(),
            };
            if let EventData::GithubSyncStateChanged { ref mut path, .. } = ev.data {
                *path = bad_path.to_owned();
            }
            assert_eq!(
                project(&ev),
                Err(ProjectionDrop::InvalidScope),
                "bad path {bad_path:?} must be rejected"
            );
        }

        // AC-1: Mismatched `scope.repo_path` vs `data.path` rejected.
        let mut mismatch_path = valid_sync.clone();
        mismatch_path.scope = EventScope::Git {
            repo_path: "/project/other".to_owned(),
        };
        assert_eq!(project(&mismatch_path), Err(ProjectionDrop::InvalidScope));

        // AC-1: Mismatched EventData variant for `GithubSyncStateChanged` rejected.
        let mismatched_data = CommittedEvent {
            event_id: uuid(),
            event_type: EventType::GithubSyncStateChanged,
            occurred_at: 1_764_400_000,
            source: EventSource::Git,
            scope: EventScope::Git {
                repo_path: "/project/core".to_owned(),
            },
            data: EventData::RepoPush {
                push_id: "p1".to_owned(),
                operation_id: "op1".to_owned(),
                ref_name: "refs/heads/main".to_owned(),
                old_oid: "aa".to_owned(),
                requested_oid: "bb".to_owned(),
                landed_oid: "cc".to_owned(),
            },
        };
        assert_eq!(project(&mismatched_data), Err(ProjectionDrop::InvalidScope));

        // AC-2: Envelope > 16 KiB rejected with `ProjectionDrop::Size` (never truncated).
        let mut oversized = valid_sync.clone();
        oversized.data = EventData::GithubSyncStateChanged {
            binding_id: "b".repeat(4000),
            path: "/project/core".to_owned(),
            outbox_row_id: Some(7),
            transition: GithubSyncStateTransition::Parked,
            reason: Some("r".repeat(4000)),
            old_oid: Some("aa".repeat(2000)),
            new_oid: Some("bb".repeat(2000)),
            observed_remote_oid: Some("cc".repeat(2000)),
            occurred_at: 1_764_400_000,
        };
        assert_eq!(project(&oversized), Err(ProjectionDrop::Size));

        // AC-3: Legacy event golden envelopes and scope enforcement remain intact.
        let legacy_repo = CommittedEvent {
            event_id: uuid(),
            event_type: EventType::RepoPush,
            occurred_at: 1_700_000_000,
            source: EventSource::Git,
            scope: EventScope::Git {
                repo_path: "/team/a".to_owned(),
            },
            data: EventData::RepoPush {
                push_id: "p1".to_owned(),
                operation_id: "op1".to_owned(),
                ref_name: "refs/heads/main".to_owned(),
                old_oid: "aa".to_owned(),
                requested_oid: "bb".to_owned(),
                landed_oid: "cc".to_owned(),
            },
        };
        let repo_bytes = project(&legacy_repo).expect("legacy repo.push golden");
        assert_eq!(
            std::str::from_utf8(&repo_bytes).expect("utf8"),
            r#"{"schema_version":1,"event_id":"11111111-1111-4111-8111-111111111111","event_type":"repo.push","occurred_at":1700000000,"source":"git","scope":{"tenant_id":null,"repo_path":"/team/a","oci_repository":null},"data":{"push_id":"p1","operation_id":"op1","ref_name":"refs/heads/main","old_oid":"aa","requested_oid":"bb","landed_oid":"cc"}}"#
        );

        let legacy_lfs = CommittedEvent {
            event_id: uuid(),
            event_type: EventType::LfsObjectUploaded,
            occurred_at: 1_700_000_000,
            source: EventSource::Lfs,
            scope: EventScope::LfsUnscoped,
            data: EventData::LfsObjectUploaded {
                oid: "ab".to_owned(),
                size: 4,
            },
        };
        let lfs_bytes = project(&legacy_lfs).expect("legacy lfs golden");
        assert_eq!(
            std::str::from_utf8(&lfs_bytes).expect("utf8"),
            r#"{"schema_version":1,"event_id":"11111111-1111-4111-8111-111111111111","event_type":"lfs.object.uploaded","occurred_at":1700000000,"source":"lfs","scope":{"tenant_id":null,"repo_path":null,"oci_repository":null},"data":{"oid":"ab","size":4,"transfer":"basic"}}"#
        );

        let mut bad_legacy_scope = legacy_repo.clone();
        bad_legacy_scope.scope = EventScope::LfsUnscoped;
        assert_eq!(
            project(&bad_legacy_scope),
            Err(ProjectionDrop::InvalidScope)
        );
    }
}

#[cfg(test)]
mod legacy_event_tests {
    use super::{EventData, EventScope, EventSource, EventType};

    /// MTR-57: only the four non-Capture event literals remain; the retired
    /// Capture events have no variant and no wire literal.
    #[test]
    fn legacy_event_filters_removed() {
        let literals: Vec<&str> = [
            EventType::RepoPush,
            EventType::OciManifestPublished,
            EventType::LfsObjectUploaded,
            EventType::LfsMediaFinalized,
        ]
        .iter()
        .map(|event| event.as_str())
        .collect();
        assert_eq!(
            literals,
            vec![
                "repo.push",
                "oci.manifest.published",
                "lfs.object.uploaded",
                "lfs.media.finalized",
            ]
        );
        let removed = [
            "agent_capture.events.committed",
            "agent_capture.checkpoint.committed",
        ];
        for literal in removed {
            assert!(
                literals.iter().all(|known| known != &literal),
                "{literal} must have no event type"
            );
        }
        // A config that still carries the removed target filters is rejected
        // by the strict unknown-field whitelist instead of being ignored.
        let sample = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("config/config.toml"),
        )
        .expect("sample config");
        let config = format!(
            "{sample}\n[[storage_events.targets]]\nid = \"ops\"\nurl = \"https://events.example.invalid/ingest\"\nsecret_ref = \"vault://secret/config/example/storage_events/targets/ops/hmac#value\"\nevents = [\"repo.push\"]\nagent_tenants = [\"acme\"]\nagent_repo_paths = [\"/team/a\"]\n"
        );
        let error = crate::config::Config::load_str(&config).expect_err("removed filters");
        assert!(
            error.to_string().contains("agent_tenants"),
            "unexpected error: {error}"
        );
        // The remaining shapes still exist so non-Capture projections compile.
        let _ = (
            EventSource::Git,
            EventScope::LfsUnscoped,
            EventData::LfsObjectUploaded {
                oid: "ab".to_owned(),
                size: 1,
            },
        );
    }
}
