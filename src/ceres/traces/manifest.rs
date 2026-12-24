//! Manifest resource integrity for one published checkpoint (MTR-51).
//!
//! MTR-14 has already accepted the checkpoint layout and the role blobs.
//! This module checks the resources that `manifest.json` declares: part
//! order, path, Git type, OID, `byte_len`, the logical total, and the
//! content hash. A failure marks that checkpoint invalid. The archived
//! objects are not removed. Schema support is MTR-52; a manifest with no
//! `entries` object stays a layout-only checkpoint.

use sha2::{Digest, Sha256};

use crate::{
    ceres::traces::{
        ingest::{RawTreeMode, verified_tree_entries},
        parser::InvalidCheckpoint,
    },
    common::errors::MegaError,
    jupiter::service::trace_object_service::{RawObjectType, RawReadControl},
};

/// Roles covered by `content_hash.txt`, in hash order. The transcript role
/// contributes the logical byte stream, not a particular chunking.
const CONTENT_HASH_COVERAGE: [&str; 4] = [
    "metadata",
    "lifecycle_events",
    "transcript",
    "redaction_report",
];

/// Read one verified object. A missing or wrong-typed object is an archive
/// integrity error, not a manifest mismatch: the caller already published it.
pub(crate) trait ManifestStore {
    fn load<'a>(
        &'a self,
        oid: &'a str,
        kind: RawObjectType,
    ) -> impl Future<Output = Result<Vec<u8>, MegaError>> + Send;
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub(crate) struct TranscriptPart {
    pub oid: String,
    pub start: i64,
    pub end: i64,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub(crate) struct VerifiedTranscript {
    pub digest: String,
    pub parts: Vec<TranscriptPart>,
}

#[cfg(test)]
async fn verify_declared_resources(
    manifest: &[u8],
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<(), InvalidCheckpoint>, MegaError> {
    Ok(
        verify_snapshot(manifest, checkpoint_tree, hash_bytes, control, store)
            .await?
            .map(|_| ()),
    )
}

/// Check declared resources in `manifest`.
///
/// `Ok(Ok(_))` means the declaration holds, or the manifest does not declare
/// `entries`. `Ok(Err(_))` is a resource mismatch and the caller marks the
/// checkpoint invalid. `Err` is an unreadable archive or a deadline.
pub(crate) async fn verify_snapshot(
    manifest: &[u8],
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<Option<VerifiedTranscript>, InvalidCheckpoint>, MegaError> {
    control.check()?;
    let value: serde_json::Value = match serde_json::from_slice::<serde_json::Value>(manifest) {
        Ok(value) if value.is_object() => value,
        _ => return Ok(Err(InvalidCheckpoint::ContentHash)),
    };
    let Some(entries) = value.get("entries") else {
        return Ok(Ok(None));
    };
    let Some(entries) = entries.as_object() else {
        return Ok(Err(InvalidCheckpoint::PartPath));
    };
    if entries.is_empty() {
        return Ok(Err(InvalidCheckpoint::PartPath));
    }

    // The metadata we classify must be the metadata covered by the digest.
    if entries
        .get("metadata")
        .and_then(|v| v.get("path"))
        .and_then(serde_json::Value::as_str)
        != Some("metadata.json")
    {
        return Ok(Err(InvalidCheckpoint::PartPath));
    }
    let mut covered = Sha256::new();
    let mut transcript = None;
    for role in CONTENT_HASH_COVERAGE {
        let Some(entry) = entries.get(role) else {
            return Ok(Err(InvalidCheckpoint::ContentHash));
        };
        if role == "transcript" {
            let Some(entry) = entry.as_object() else {
                return Ok(Err(InvalidCheckpoint::PartPath));
            };
            match transcript_descriptor(
                entry,
                checkpoint_tree,
                hash_bytes,
                control,
                store,
                &mut covered,
            )
            .await?
            {
                Ok(value) => transcript = Some(value),
                Err(reason) => return Ok(Err(reason)),
            }
            continue;
        }
        let bytes = match role_bytes(entry, checkpoint_tree, hash_bytes, control, store).await? {
            Ok(bytes) => bytes,
            Err(reason) => return Ok(Err(reason)),
        };
        covered.update(bytes);
    }
    for (role, entry) in entries {
        if CONTENT_HASH_COVERAGE.contains(&role.as_str()) {
            continue;
        }
        if let Err(reason) = role_bytes(entry, checkpoint_tree, hash_bytes, control, store).await? {
            return Ok(Err(reason));
        }
    }
    match content_hash(
        &value,
        hex::encode(covered.finalize()),
        checkpoint_tree,
        hash_bytes,
        control,
        store,
    )
    .await?
    {
        Ok(()) => {}
        Err(reason) => return Ok(Err(reason)),
    }
    reasoning_artifacts(&value, checkpoint_tree, hash_bytes, control, store)
        .await
        .map(|result| result.map(|_| transcript))
}

fn covered_digest(sections: &[&[u8]]) -> String {
    let mut hasher = Sha256::new();
    for section in sections {
        hasher.update(section);
    }
    hex::encode(hasher.finalize())
}

async fn role_bytes(
    entry: &serde_json::Value,
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<Vec<u8>, InvalidCheckpoint>, MegaError> {
    let Some(entry) = entry.as_object() else {
        return Ok(Err(InvalidCheckpoint::PartPath));
    };
    if entry.contains_key("parts")
        || entry.get("chunked").and_then(serde_json::Value::as_bool) == Some(true)
    {
        return Ok(Err(InvalidCheckpoint::PartOrder));
    }
    one_blob(entry, checkpoint_tree, hash_bytes, control, store).await
}

async fn transcript_descriptor(
    entry: &serde_json::Map<String, serde_json::Value>,
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
    covered: &mut Sha256,
) -> Result<Result<VerifiedTranscript, InvalidCheckpoint>, MegaError> {
    let Some(path) = entry.get("path").and_then(serde_json::Value::as_str) else {
        return Ok(Err(InvalidCheckpoint::PartPath));
    };
    if path_components(path).is_none_or(|parts| parts.len() != 2 || parts[0] != "transcript") {
        return Ok(Err(InvalidCheckpoint::PartPath));
    }
    let declarations = match (
        entry.get("chunked"),
        entry.get("parts"),
        entry.contains_key("oid"),
    ) {
        (None | Some(serde_json::Value::Bool(false)), None, true) => vec![entry],
        (Some(serde_json::Value::Bool(true)), Some(serde_json::Value::Array(parts)), false)
            if (2..=999).contains(&parts.len()) =>
        {
            let mut list = Vec::with_capacity(parts.len());
            for (index, part) in parts.iter().enumerate() {
                let Some(part) = part.as_object() else {
                    return Ok(Err(InvalidCheckpoint::PartPath));
                };
                let Some(name) = part.get("path").and_then(serde_json::Value::as_str) else {
                    return Ok(Err(InvalidCheckpoint::PartPath));
                };
                let Some((base, suffix)) = name.rsplit_once('.') else {
                    return Ok(Err(InvalidCheckpoint::PartOrder));
                };
                if suffix != format!("{:03}", index + 1) {
                    return Ok(Err(InvalidCheckpoint::PartOrder));
                }
                if base != path {
                    return Ok(Err(InvalidCheckpoint::PartPath));
                }
                list.push(part);
            }
            list
        }
        _ => return Ok(Err(InvalidCheckpoint::PartOrder)),
    };
    // Charge repeated OIDs by occurrence before resolving any transcript blob.
    let total = declarations.iter().try_fold(0u64, |n, part| {
        n.checked_add(json_u64(part.get("byte_len"))?)
    });
    if total.is_none_or(|n| n > 256 * 1024 * 1024) {
        return Ok(Err(InvalidCheckpoint::OverBudget));
    }
    if total != json_u64(entry.get("byte_len")) {
        return Ok(Err(InvalidCheckpoint::TotalLength));
    }
    let mut digest = Sha256::new();
    let mut parts = Vec::with_capacity(declarations.len());
    let mut start = 0;
    let mut utf8 = Vec::with_capacity(65540);
    for declaration in declarations {
        control.checkpoint().await?;
        let Some(oid) = json_oid(declaration.get("oid"), hash_bytes) else {
            return Ok(Err(InvalidCheckpoint::PartOid));
        };
        let blob = match one_blob(declaration, checkpoint_tree, hash_bytes, control, store).await? {
            Ok(blob) => blob,
            Err(reason) => return Ok(Err(reason)),
        };
        let end = start + blob.len() as i64;
        for chunk in blob.chunks(64 * 1024) {
            control.checkpoint().await?;
            utf8.extend_from_slice(chunk);
            if utf8.contains(&0) {
                return Ok(Err(InvalidCheckpoint::InvalidText));
            }
            match std::str::from_utf8(&utf8) {
                Ok(_) => utf8.clear(),
                Err(e) if e.error_len().is_none() => {
                    utf8.drain(..e.valid_up_to());
                }
                Err(_) => return Ok(Err(InvalidCheckpoint::InvalidText)),
            }
            digest.update(chunk);
            covered.update(chunk);
        }
        parts.push(TranscriptPart { oid, start, end });
        start = end;
    }
    if !utf8.is_empty() {
        return Ok(Err(InvalidCheckpoint::InvalidText));
    }
    Ok(Ok(VerifiedTranscript {
        digest: hex::encode(digest.finalize()),
        parts,
    }))
}

async fn one_blob(
    entry: &serde_json::Map<String, serde_json::Value>,
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<Vec<u8>, InvalidCheckpoint>, MegaError> {
    let Some(path) = entry.get("path").and_then(serde_json::Value::as_str) else {
        return Ok(Err(InvalidCheckpoint::PartPath));
    };
    let Some(declared_oid) = json_oid(entry.get("oid"), hash_bytes) else {
        return Ok(Err(InvalidCheckpoint::PartOid));
    };
    let Some(declared_len) = json_u64(entry.get("byte_len")) else {
        return Ok(Err(InvalidCheckpoint::PartLength));
    };
    let resolved = match resolve_blob(checkpoint_tree, path, hash_bytes, control, store).await? {
        Ok(resolved) => resolved,
        Err(reason) => return Ok(Err(reason)),
    };
    if resolved.oid != declared_oid {
        return Ok(Err(InvalidCheckpoint::PartOid));
    }
    if resolved.bytes.len() as u64 != declared_len {
        return Ok(Err(InvalidCheckpoint::PartLength));
    }
    Ok(Ok(resolved.bytes))
}

struct ResolvedBlob {
    oid: String,
    bytes: Vec<u8>,
}

async fn resolve_blob(
    root: &str,
    path: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<ResolvedBlob, InvalidCheckpoint>, MegaError> {
    let components = match path_components(path) {
        Some(components) => components,
        None => return Ok(Err(InvalidCheckpoint::PartPath)),
    };
    let mut oid = root.to_owned();
    for (index, component) in components.iter().enumerate() {
        control.checkpoint().await?;
        let tree = store.load(&oid, RawObjectType::Tree).await?;
        let entries = verified_tree_entries(&tree, hash_bytes, control)?;
        let Some(entry) = entries
            .iter()
            .find(|entry| entry.name == component.as_bytes())
        else {
            return Ok(Err(InvalidCheckpoint::PartPath));
        };
        let last = index + 1 == components.len();
        if last {
            if entry.mode != RawTreeMode::Blob {
                return Ok(Err(InvalidCheckpoint::PartType));
            }
            let oid = entry.oid.clone();
            let bytes = store.load(&oid, RawObjectType::Blob).await?;
            return Ok(Ok(ResolvedBlob { oid, bytes }));
        }
        if entry.mode != RawTreeMode::Tree {
            return Ok(Err(InvalidCheckpoint::PartType));
        }
        oid = entry.oid.clone();
    }
    Ok(Err(InvalidCheckpoint::PartPath))
}

fn path_components(path: &str) -> Option<Vec<&str>> {
    if path.is_empty() || path.starts_with('/') || path.contains('\\') {
        return None;
    }
    let mut components = Vec::new();
    for component in path.split('/') {
        if component.is_empty() || component == "." || component == ".." {
            return None;
        }
        components.push(component);
    }
    (!components.is_empty()).then_some(components)
}

async fn content_hash(
    manifest: &serde_json::Value,
    expected: String,
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<(), InvalidCheckpoint>, MegaError> {
    let Some(descriptor) = manifest
        .get("content_hash")
        .and_then(serde_json::Value::as_object)
    else {
        return Ok(Err(InvalidCheckpoint::ContentHash));
    };
    if descriptor
        .get("algorithm")
        .and_then(serde_json::Value::as_str)
        != Some("sha256")
    {
        return Ok(Err(InvalidCheckpoint::ContentHash));
    }
    if descriptor.get("path").and_then(serde_json::Value::as_str) != Some("content_hash.txt") {
        return Ok(Err(InvalidCheckpoint::PartPath));
    }
    let Some(coverage) = descriptor
        .get("coverage")
        .and_then(serde_json::Value::as_array)
    else {
        return Ok(Err(InvalidCheckpoint::ContentHash));
    };
    let coverage_ok = coverage.len() == CONTENT_HASH_COVERAGE.len()
        && coverage
            .iter()
            .zip(CONTENT_HASH_COVERAGE)
            .all(|(value, role)| value.as_str() == Some(role));
    if !coverage_ok {
        return Ok(Err(InvalidCheckpoint::ContentHash));
    }
    let file = match covered_file(manifest, checkpoint_tree, hash_bytes, control, store).await? {
        Ok(file) => file,
        Err(reason) => return Ok(Err(reason)),
    };
    let actual = match std::str::from_utf8(&file) {
        Ok(text) => parse_content_hash(text),
        Err(_) => None,
    };
    if actual.as_deref() != Some(expected.as_str()) {
        return Ok(Err(InvalidCheckpoint::ContentHash));
    }
    Ok(Ok(()))
}

async fn covered_file(
    manifest: &serde_json::Value,
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<Vec<u8>, InvalidCheckpoint>, MegaError> {
    let Some(entry) = manifest
        .pointer("/entries/content_hash")
        .and_then(serde_json::Value::as_object)
    else {
        return Ok(Err(InvalidCheckpoint::ContentHash));
    };
    if entry.get("path").and_then(serde_json::Value::as_str) != Some("content_hash.txt") {
        return Ok(Err(InvalidCheckpoint::PartPath));
    }
    one_blob(entry, checkpoint_tree, hash_bytes, control, store).await
}

fn parse_content_hash(text: &str) -> Option<String> {
    let hex = text.trim().strip_prefix("sha256:").unwrap_or(text.trim());
    let normalized = hex.to_ascii_lowercase();
    (normalized.len() == 64 && normalized.bytes().all(|byte| byte.is_ascii_hexdigit()))
        .then_some(normalized)
}

async fn reasoning_artifacts(
    manifest: &serde_json::Value,
    checkpoint_tree: &str,
    hash_bytes: usize,
    control: &impl RawReadControl,
    store: &impl ManifestStore,
) -> Result<Result<(), InvalidCheckpoint>, MegaError> {
    let Some(artifacts) = manifest.get("reasoning_artifacts") else {
        return Ok(Ok(()));
    };
    let Some(artifacts) = artifacts.as_array() else {
        return Ok(Err(InvalidCheckpoint::PartPath));
    };
    for artifact in artifacts {
        let Some(artifact) = artifact.as_object() else {
            return Ok(Err(InvalidCheckpoint::PartPath));
        };
        let Some(expected) = artifact.get("sha256").and_then(serde_json::Value::as_str) else {
            return Ok(Err(InvalidCheckpoint::ContentHash));
        };
        let expected = expected.to_ascii_lowercase();
        if expected.len() != 64 || !expected.bytes().all(|byte| byte.is_ascii_hexdigit()) {
            return Ok(Err(InvalidCheckpoint::ContentHash));
        }
        let bytes = match one_blob(artifact, checkpoint_tree, hash_bytes, control, store).await? {
            Ok(bytes) => bytes,
            Err(reason) => return Ok(Err(reason)),
        };
        if covered_digest(&[&bytes]) != expected {
            return Ok(Err(InvalidCheckpoint::ContentHash));
        }
    }
    Ok(Ok(()))
}

fn json_u64(value: Option<&serde_json::Value>) -> Option<u64> {
    value.and_then(serde_json::Value::as_u64)
}

fn json_oid(value: Option<&serde_json::Value>, hash_bytes: usize) -> Option<String> {
    let text = value.and_then(serde_json::Value::as_str)?;
    if text.len() != hash_bytes * 2 || !text.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return None;
    }
    Some(text.to_ascii_lowercase())
}

#[cfg(test)]
mod tests {
    use std::{collections::HashMap, future::Future};

    use super::*;

    struct Store {
        objects: HashMap<String, (RawObjectType, Vec<u8>)>,
    }

    impl ManifestStore for Store {
        async fn load(&self, oid: &str, kind: RawObjectType) -> Result<Vec<u8>, MegaError> {
            match self.objects.get(oid) {
                Some((got, bytes))
                    if std::mem::discriminant(got) == std::mem::discriminant(&kind) =>
                {
                    Ok(bytes.clone())
                }
                _ => Err(crate::common::errors::TracesError::ObjectIntegrity.into()),
            }
        }
    }

    struct Unbounded;

    impl RawReadControl for Unbounded {
        fn check(&self) -> Result<(), MegaError> {
            Ok(())
        }

        async fn checkpoint(&self) -> Result<(), MegaError> {
            Ok(())
        }

        async fn run<T: Send>(
            &self,
            future: impl Future<Output = Result<T, MegaError>> + Send,
        ) -> Result<T, MegaError> {
            future.await
        }
    }

    fn oid(byte: u8) -> String {
        hex::encode([byte; 20])
    }

    fn tree(entries: &[(&str, &str, &str)]) -> Vec<u8> {
        let mut entries = entries.to_vec();
        entries.sort_by(|left, right| {
            let key = |entry: &(&str, &str, &str)| {
                let mut name = entry.1.as_bytes().to_vec();
                name.push(if entry.0 == "40000" { b'/' } else { 0 });
                name
            };
            key(left).cmp(&key(right))
        });
        let mut bytes = Vec::new();
        for (mode, name, entry_oid) in entries {
            bytes.extend_from_slice(mode.as_bytes());
            bytes.push(b' ');
            bytes.extend_from_slice(name.as_bytes());
            bytes.push(0);
            bytes.extend_from_slice(&hex::decode(entry_oid).unwrap());
        }
        bytes
    }

    struct Sample {
        store: Store,
        root: String,
        manifest: serde_json::Value,
    }

    fn sample() -> Sample {
        let metadata = b"{\"agent_kind\":\"claude_code\"}";
        let events = b"{}\n";
        let part_a = b"alpha\n";
        let part_b = b"beta\n";
        let report = b"{}";
        let mut logical = part_a.to_vec();
        logical.extend_from_slice(part_b);
        let digest = covered_digest(&[metadata, events, &logical, report]);
        let hash_file = format!("sha256:{digest}");
        let ids = [
            oid(1),
            oid(2),
            oid(3),
            oid(4),
            oid(5),
            oid(6),
            oid(7),
            oid(8),
        ];
        let events_tree = tree(&[("100644", "lifecycle.jsonl", &ids[1])]);
        let transcript_tree = tree(&[
            ("100644", "claude_code.jsonl.001", &ids[2]),
            ("100644", "claude_code.jsonl.002", &ids[3]),
        ]);
        let root_id = oid(9);
        let root = tree(&[
            ("100644", "content_hash.txt", &ids[5]),
            ("40000", "events", &ids[6]),
            ("100644", "metadata.json", &ids[0]),
            ("100644", "redaction_report.json", &ids[4]),
            ("40000", "transcript", &ids[7]),
        ]);
        let mut objects = HashMap::new();
        for (id, bytes) in [
            (&ids[0], metadata.as_slice()),
            (&ids[1], events.as_slice()),
            (&ids[2], part_a.as_slice()),
            (&ids[3], part_b.as_slice()),
            (&ids[4], report.as_slice()),
            (&ids[5], hash_file.as_bytes()),
        ] {
            objects.insert(id.clone(), (RawObjectType::Blob, bytes.to_vec()));
        }
        objects.insert(ids[6].clone(), (RawObjectType::Tree, events_tree));
        objects.insert(ids[7].clone(), (RawObjectType::Tree, transcript_tree));
        objects.insert(root_id.clone(), (RawObjectType::Tree, root));
        let manifest = serde_json::json!({
            "schema_version": 1,
            "content_hash": {
                "algorithm": "sha256",
                "coverage": ["metadata", "lifecycle_events", "transcript", "redaction_report"],
                "path": "content_hash.txt"
            },
            "entries": {
                "metadata": blob_entry("metadata.json", &ids[0], metadata.len()),
                "lifecycle_events": blob_entry("events/lifecycle.jsonl", &ids[1], events.len()),
                "transcript": {
                    "path": "transcript/claude_code.jsonl",
                    "byte_len": part_a.len() + part_b.len(),
                    "chunked": true,
                    "parts": [
                        part_entry("transcript/claude_code.jsonl.001", &ids[2], part_a.len()),
                        part_entry("transcript/claude_code.jsonl.002", &ids[3], part_b.len())
                    ]
                },
                "redaction_report": blob_entry("redaction_report.json", &ids[4], report.len()),
                "content_hash": blob_entry("content_hash.txt", &ids[5], hash_file.len())
            }
        });
        Sample {
            store: Store { objects },
            root: root_id,
            manifest,
        }
    }

    fn blob_entry(path: &str, oid: &str, len: usize) -> serde_json::Value {
        serde_json::json!({"path": path, "oid": oid, "byte_len": len})
    }

    fn part_entry(path: &str, oid: &str, len: usize) -> serde_json::Value {
        blob_entry(path, oid, len)
    }

    async fn check(sample: &Sample) -> Result<(), InvalidCheckpoint> {
        verify_declared_resources(
            &serde_json::to_vec(&sample.manifest).unwrap(),
            &sample.root,
            20,
            &Unbounded,
            &sample.store,
        )
        .await
        .unwrap()
    }

    #[tokio::test]
    async fn resource_integrity_accepts_ordered_parts_and_hash() {
        let sample = sample();
        assert_eq!(check(&sample).await, Ok(()));
        let undeclared = serde_json::json!({"checkpoint_id": "abcd"});
        assert_eq!(
            verify_declared_resources(
                &serde_json::to_vec(&undeclared).unwrap(),
                &sample.root,
                20,
                &Unbounded,
                &sample.store,
            )
            .await
            .unwrap(),
            Ok(())
        );
    }

    #[tokio::test]
    async fn resource_integrity_part_order() {
        let mut sample = sample();
        let parts = sample.manifest["entries"]["transcript"]["parts"]
            .as_array_mut()
            .unwrap();
        parts.swap(0, 1);
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::PartOrder));
    }

    #[tokio::test]
    async fn resource_integrity_part_path() {
        let mut sample = sample();
        sample.manifest["entries"]["transcript"]["parts"][0]["path"] =
            serde_json::json!("transcript/missing.jsonl.001");
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::PartPath));
    }

    #[tokio::test]
    async fn resource_integrity_part_oid() {
        let mut sample = sample();
        sample.manifest["entries"]["metadata"]["oid"] = serde_json::json!(oid(0x11));
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::PartOid));
    }

    #[tokio::test]
    async fn resource_integrity_part_type() {
        let mut sample = sample();
        let transcript = tree(&[
            ("40000", "claude_code.jsonl.001", &oid(7)),
            ("100644", "claude_code.jsonl.002", &oid(4)),
        ]);
        sample
            .store
            .objects
            .insert(oid(8), (RawObjectType::Tree, transcript));
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::PartType));
    }

    #[tokio::test]
    async fn resource_integrity_part_length() {
        let mut sample = sample();
        sample.manifest["entries"]["metadata"]["byte_len"] = serde_json::json!(1);
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::PartLength));
    }

    #[tokio::test]
    async fn resource_integrity_total_length() {
        let mut sample = sample();
        let total = sample.manifest["entries"]["transcript"]["byte_len"]
            .as_u64()
            .unwrap();
        sample.manifest["entries"]["transcript"]["byte_len"] = serde_json::json!(total + 1);
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::TotalLength));
    }

    #[tokio::test]
    async fn resource_integrity_content_hash() {
        let mut sample = sample();
        let file_oid = sample.manifest["entries"]["content_hash"]["oid"]
            .as_str()
            .unwrap()
            .to_owned();
        sample.store.objects.get_mut(&file_oid).unwrap().1 =
            b"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".to_vec();
        sample.manifest["entries"]["content_hash"]["byte_len"] = serde_json::json!(71);
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::ContentHash));
    }

    #[tokio::test]
    async fn resource_integrity_failure_marks_invalid_without_a_schema_gate() {
        let mut sample = sample();
        sample.manifest["schema_version"] = serde_json::json!(99);
        assert_eq!(
            check(&sample).await,
            Ok(()),
            "an unknown schema stays verifiable; MTR-52 owns unsupported"
        );
        sample.manifest["entries"]["redaction_report"]["path"] = serde_json::json!("no/such.json");
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::PartPath));
        assert_eq!(InvalidCheckpoint::ContentHash.as_str(), "content_hash");
    }
    #[tokio::test]
    async fn snapshot_descriptor_preflight_and_ranges() {
        let mut sample = sample();
        let actual = verify_snapshot(
            &serde_json::to_vec(&sample.manifest).unwrap(),
            &sample.root,
            20,
            &Unbounded,
            &sample.store,
        )
        .await
        .unwrap()
        .unwrap()
        .unwrap();
        assert_eq!(actual.parts.len(), 2);
        assert_eq!(actual.parts[0].end, actual.parts[1].start);
        let first = &sample.store.objects[&actual.parts[0].oid].1;
        let second = &sample.store.objects[&actual.parts[1].oid].1;
        assert_eq!(actual.digest, covered_digest(&[first, second]));
        let entry = &mut sample.manifest["entries"]["transcript"];
        let part = entry["parts"][0].clone();
        let parts: Vec<_> = (1..=999)
            .map(|n| {
                let mut p = part.clone();
                p["path"] = format!("transcript/claude_code.jsonl.{n:03}").into();
                p["byte_len"] = (64 * 1024 * 1024).into();
                p
            })
            .collect();
        entry["parts"] = parts.into();
        entry["byte_len"] = (999u64 * 64 * 1024 * 1024).into();
        sample.store.objects.remove(&actual.parts[0].oid);
        assert_eq!(check(&sample).await, Err(InvalidCheckpoint::OverBudget));
    }
    #[tokio::test]
    async fn snapshot_descriptor_shared_oid_matches_single_blob() {
        let mut sample = sample();
        let objects = &mut sample.store.objects;
        let raw = objects[&oid(3)].1.repeat(2);
        let digest = covered_digest(&[
            &objects[&oid(1)].1,
            &objects[&oid(2)].1,
            &raw,
            &objects[&oid(5)].1,
        ]);
        objects.get_mut(&oid(6)).unwrap().1 = format!("sha256:{digest}").into_bytes();
        objects.get_mut(&oid(8)).unwrap().1 = tree(&[
            ("100644", "claude_code.jsonl.001", &oid(3)),
            ("100644", "claude_code.jsonl.002", &oid(3)),
        ]);
        let entry = &mut sample.manifest["entries"]["transcript"];
        entry["parts"][1] = part_entry("transcript/claude_code.jsonl.002", &oid(3), raw.len() / 2);
        entry["byte_len"] = raw.len().into();
        async fn describe(sample: &Sample) -> VerifiedTranscript {
            verify_snapshot(
                &serde_json::to_vec(&sample.manifest).unwrap(),
                &sample.root,
                20,
                &Unbounded,
                &sample.store,
            )
            .await
            .unwrap()
            .unwrap()
            .unwrap()
        }
        let chunks = describe(&sample).await;
        assert_eq!(chunks.parts.len(), 2);
        assert_eq!(chunks.parts[0].oid, chunks.parts[1].oid);
        assert_eq!(chunks.parts[1].start, chunks.parts[0].end);
        sample.store.objects.get_mut(&oid(8)).unwrap().1 =
            tree(&[("100644", "claude_code.jsonl", &oid(4))]);
        sample.manifest["entries"]["transcript"] =
            blob_entry("transcript/claude_code.jsonl", &oid(4), raw.len());
        sample.store.objects.get_mut(&oid(4)).unwrap().1 = raw;
        let single = describe(&sample).await;
        assert_eq!(chunks.digest, single.digest);
        assert_eq!(chunks.parts[1].end, single.parts[0].end);
    }
}
