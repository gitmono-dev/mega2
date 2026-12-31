//! Read pages of the projected transcript from verified, visible Git blobs.
//! Search fragments (which overlap) are never used for this path.
use std::{
    collections::VecDeque,
    sync::{Arc, LazyLock},
    time::{Duration, Instant},
};

use sea_orm::{
    ConnectionTrait, DatabaseBackend, DatabaseConnection, IsolationLevel, Statement,
    TransactionTrait,
};
use tokio::sync::{Mutex, Semaphore};

use super::{
    trace_object_service::{
        IdleControl, MissingObject, ObjectRead, RawObjectType, ReadAudience, raw_object_oid,
        read_objects,
    },
    trace_query_service::{
        SessionReadError,
        snapshot::{ready_head, resolve_session},
    },
};
use crate::{
    api_model::{
        traces::{
            STREAM_DIRECTORY_SCHEMA_VERSION, ThinkingBlock, ThinkingPage, ThinkingQuery,
            TranscriptPage, TranscriptQuery,
        },
        traces_budget::{ResponseBudget, fit_envelope},
    },
    ceres::traces::cursor::{QuerySnapshot, SnapshotBinding, decode_cursor, encode_cursor},
    common::errors::{MegaError, TracesError},
    config::TracesProtocolLimits,
    jupiter::storage::{
        object_storage::MegaObjectStorageWrapper, trace_typed_storage::instance_read_permits,
    },
};

const CAPACITY: usize = 128 * 1024 * 1024;
const DEADLINE: Duration = Duration::from_millis(TracesProtocolLimits::QUERY_TIMEOUT_MS);
const THINKING_PARTS_MAX: usize = 2048;
const THINKING_PAGE_OVERHEAD: usize = 16 * 1024;
static CACHE: LazyLock<BlobCache> = LazyLock::new(|| BlobCache::new(CAPACITY));

#[derive(PartialEq, Eq, Clone)]
struct Key {
    stream: String,
    generation: i64,
    state: String,
    hash: String,
    oid: String,
}

struct Entry {
    // Retain the instance so allocator address reuse cannot alias another backend.
    store: MegaObjectStorageWrapper,
    key: Key,
    bytes: Arc<Vec<u8>>,
}

impl Entry {
    fn matches(&self, store: &MegaObjectStorageWrapper, key: &Key) -> bool {
        Arc::ptr_eq(&self.store.inner, &store.inner) && self.key == *key
    }
}

struct BlobCache {
    capacity: usize,
    #[cfg(test)]
    loads: std::sync::atomic::AtomicUsize,
    entries: Mutex<VecDeque<Entry>>,
    // Fixed lock stripes coalesce concurrent misses without retaining waiter keys.
    stripes: [Mutex<()>; 64],
    permits: Semaphore,
}

impl BlobCache {
    fn new(capacity: usize) -> Self {
        Self {
            capacity,
            #[cfg(test)]
            loads: Default::default(),
            entries: Mutex::default(),
            stripes: std::array::from_fn(|_| Mutex::new(())),
            permits: Semaphore::new(2),
        }
    }

    async fn get(
        &self,
        store: &MegaObjectStorageWrapper,
        key: Key,
        remaining: &mut usize,
        load: impl Future<Output = Result<Vec<u8>, MegaError>>,
    ) -> Result<Option<Arc<Vec<u8>>>, MegaError> {
        let stripe = key
            .oid
            .bytes()
            .take(8)
            .fold(0usize, |a, b| (a * 31 + usize::from(b)) % 64);
        let _lock = self.stripes[stripe].lock().await;
        {
            let mut entries = self.entries.lock().await;
            if let Some(entry) = entries
                .iter()
                .position(|e| e.matches(store, &key))
                .and_then(|i| entries.remove(i))
            {
                let bytes = entry.bytes.clone();
                entries.push_back(entry);
                return Ok(Some(bytes));
            }
        }
        if *remaining == 0 {
            return Ok(None);
        }
        *remaining -= 1;
        let _permit = self
            .permits
            .acquire()
            .await
            .map_err(|_| TracesError::QueryTimeout)?;
        #[cfg(test)]
        self.loads
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let bytes = Arc::new(load.await?);
        if bytes.capacity() <= self.capacity {
            let mut entries = self.entries.lock().await;
            let mut used = entries.iter().map(|e| e.bytes.capacity()).sum::<usize>();
            while used + bytes.capacity() > self.capacity || entries.len() >= 2048 {
                let Some(old) = entries.pop_front() else {
                    break;
                };
                used -= old.bytes.capacity();
            }
            entries.push_back(Entry {
                store: store.clone(),
                key,
                bytes: bytes.clone(),
            });
        }
        Ok(Some(bytes))
    }
}

fn session_error(error: SessionReadError) -> MegaError {
    match error {
        SessionReadError::UnknownScope => TracesError::UnknownScope.into(),
        SessionReadError::InvalidParameter => TracesError::InvalidParameter.into(),
        SessionReadError::Database(error) => error,
    }
}

/// Caller supplies the freshly checked read decision for this stream on every page.
pub async fn read(
    db: &DatabaseConnection,
    store: &MegaObjectStorageWrapper,
    stream: &str,
    session: &str,
    checkpoint: &str,
    query: TranscriptQuery,
    may_read: bool,
) -> Result<TranscriptPage, MegaError> {
    if !may_read {
        return Err(TracesError::UnknownScope.into());
    }
    read_authorized(db, store, stream, session, checkpoint, query, &CACHE).await
}

async fn read_authorized(
    db: &DatabaseConnection,
    store: &MegaObjectStorageWrapper,
    stream: &str,
    session: &str,
    checkpoint: &str,
    query: TranscriptQuery,
    cache: &BlobCache,
) -> Result<TranscriptPage, MegaError> {
    tokio::time::timeout(DEADLINE, async {
        let tx = db
            .begin_with_config(Some(IsolationLevel::RepeatableRead), None)
            .await?;
        let (generation, watermark) = ready_head(&tx, stream).await.map_err(session_error)?;
        let session = resolve_session(&tx, stream, session)
            .await
            .map_err(session_error)?;
        let scope = Scope {
            stream,
            session: &session,
            checkpoint,
            generation,
            watermark,
        };
        let page = scope.page(&tx, store, query, cache).await?;
        fit_envelope(&page, &ResponseBudget::from_protocol_limits())?;
        tx.commit().await?;
        Ok(page)
    })
    .await
    .map_err(|_| TracesError::QueryTimeout)?
}

/// Read complete Pi thinking blocks from the same verified transcript blobs.
pub async fn read_thinking(
    db: &DatabaseConnection,
    store: &MegaObjectStorageWrapper,
    stream: &str,
    session: &str,
    checkpoint: &str,
    query: ThinkingQuery,
    may_read: bool,
) -> Result<ThinkingPage, MegaError> {
    if !may_read {
        return Err(TracesError::UnknownScope.into());
    }
    tokio::time::timeout(DEADLINE, async {
        let tx = db
            .begin_with_config(Some(IsolationLevel::RepeatableRead), None)
            .await?;
        let (generation, watermark) = ready_head(&tx, stream).await.map_err(session_error)?;
        let session = resolve_session(&tx, stream, session)
            .await
            .map_err(session_error)?;
        let scope = Scope {
            stream,
            session: &session,
            checkpoint,
            generation,
            watermark,
        };
        let page = scope.thinking(&tx, store, query, &CACHE).await?;
        fit_envelope(&page, &ResponseBudget::from_protocol_limits())?;
        tx.commit().await?;
        Ok(page)
    })
    .await
    .map_err(|_| TracesError::QueryTimeout)?
}

struct Scope<'a> {
    stream: &'a str,
    session: &'a str,
    checkpoint: &'a str,
    generation: i64,
    watermark: i64,
}

impl Scope<'_> {
    async fn thinking(
        &self,
        db: &impl ConnectionTrait,
        store: &MegaObjectStorageWrapper,
        query: ThinkingQuery,
        cache: &BlobCache,
    ) -> Result<ThinkingPage, MegaError> {
        let row = db.query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT s.resource_id,s.status,s.redacted,s.content_digest,s.byte_len,s.agent_kind,
             t.hash_kind,a.state,p.session_key
             FROM trace_snapshot s JOIN trace_stream t ON t.id=s.stream_id CROSS JOIN trace_storage_state a
             LEFT JOIN trace_snapshot_session p
             ON p.stream_id=s.stream_id AND p.session_id=s.session_id
             WHERE s.stream_id=$1 AND s.generation=$2 AND s.session_id=$3 AND s.checkpoint_id=$4 AND s.first_seq<=$5",
            [
                self.stream.into(),
                self.generation.into(),
                self.session.into(),
                self.checkpoint.into(),
                self.watermark.into(),
            ],
        )).await?.ok_or(TracesError::UnknownScope)?;
        match row.try_get::<String>("", "status")?.as_str() {
            "complete" if row.try_get::<bool>("", "redacted")? => {}
            "invalid" => return Err(TracesError::ObjectIntegrity.into()),
            "over_budget" => return Err(TracesError::ResponseBudget.into()),
            _ => return Err(TracesError::UnknownScope.into()),
        }
        let hash: String = row.try_get("", "hash_kind")?;
        let state: String = row.try_get("", "state")?;
        cache.entries.lock().await.retain(|entry| {
            !Arc::ptr_eq(&entry.store.inner, &store.inner)
                || entry.key.stream != self.stream
                || (entry.key.generation == self.generation && entry.key.state == state)
        });
        let resource_id: String = row.try_get("", "resource_id")?;
        let content_digest: String = row.try_get("", "content_digest")?;
        let total: i64 = row.try_get("", "byte_len")?;
        let agent_kind: String = row.try_get("", "agent_kind")?;
        let session_key: Option<String> = row.try_get("", "session_key")?;
        // The stored agent kind is authoritative: a pi__ session key alone
        // must not route other agents through the Pi parser.
        let is_pi = agent_kind == "pi";
        let _ = session_key;
        if !is_pi {
            return self.thinking_page(resource_id, content_digest, total, &[], query);
        }
        if total < 0 || total as u64 > TracesProtocolLimits::SCAN_BYTES_MAX {
            return Err(TracesError::ResponseBudget.into());
        }
        let parts = db
            .query_all_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT p.oid,p.ordinal,p.byte_start,p.byte_end,
                o.visible AND ($5 <> 'active' OR (g.object_type='blob'
                AND g.raw_bytes IS NULL AND g.size_bytes=p.byte_end-p.byte_start)) AS visible
             FROM trace_snapshot_part p LEFT JOIN trace_object o
             ON o.stream_id=p.stream_id AND o.hash_kind=$4 AND o.oid=p.oid
             LEFT JOIN trace_git_object g
             ON g.stream_id=p.stream_id AND g.hash_kind=$4 AND g.oid=p.oid
             WHERE p.stream_id=$1 AND p.generation=$2 AND p.checkpoint_id=$3 ORDER BY p.ordinal",
                [
                    self.stream.into(),
                    self.generation.into(),
                    self.checkpoint.into(),
                    hash.clone().into(),
                    state.clone().into(),
                ],
            ))
            .await?;
        if parts.is_empty() || parts.len() > THINKING_PARTS_MAX {
            return Err(if parts.is_empty() {
                TracesError::ObjectIntegrity.into()
            } else {
                TracesError::ResponseBudget.into()
            });
        }
        let mut expected = 0;
        let mut bytes = Vec::with_capacity(total as usize);
        let mut remaining = parts.len();
        for (index, part) in parts.iter().enumerate() {
            let from: i64 = part.try_get("", "byte_start")?;
            let to: i64 = part.try_get("", "byte_end")?;
            let oid: String = part.try_get("", "oid")?;
            let key = Key {
                stream: self.stream.to_owned(),
                generation: self.generation,
                state: state.clone(),
                hash: hash.clone(),
                oid: oid.clone(),
            };
            if part.try_get::<i32>("", "ordinal")? != index as i32
                || from != expected
                || to < from
                || to > total
                || part.try_get::<Option<bool>>("", "visible")? != Some(true)
            {
                cache
                    .entries
                    .lock()
                    .await
                    .retain(|entry| !entry.matches(store, &key));
                return Err(TracesError::ObjectIntegrity.into());
            }
            expected = to;
            let blob = cache
                .get(store, key, &mut remaining, async {
                    let raw = read_objects(
                        db,
                        store,
                        &[ObjectRead {
                            stream_id: self.stream,
                            hash_kind: &hash,
                            oid: &oid,
                        }],
                        ReadAudience::Public,
                        MissingObject::Reject,
                        Instant::now() + DEADLINE,
                        instance_read_permits(),
                        &IdleControl,
                    )
                    .await?
                    .pop()
                    .ok_or(TracesError::ObjectIntegrity)?;
                    if state != "active"
                        && raw_object_oid(&hash, RawObjectType::Blob, &raw, &IdleControl).await?
                            != oid
                    {
                        return Err(TracesError::ObjectIntegrity.into());
                    }
                    Ok(raw)
                })
                .await?
                .ok_or(TracesError::ObjectIntegrity)?;
            if blob.len() as i64 != to - from {
                return Err(TracesError::ObjectIntegrity.into());
            }
            bytes.extend_from_slice(&blob);
        }
        if expected != total || bytes.len() as i64 != total {
            return Err(TracesError::ObjectIntegrity.into());
        }
        self.thinking_page(resource_id, content_digest, total, &bytes, query)
    }

    fn thinking_page(
        &self,
        resource_id: String,
        content_digest: String,
        total: i64,
        bytes: &[u8],
        query: ThinkingQuery,
    ) -> Result<ThinkingPage, MegaError> {
        let binding = SnapshotBinding {
            scope: format!(
                "thinking-v1\0{}\0{}\0{}\0{}",
                self.stream, self.session, self.checkpoint, resource_id
            ),
            filters: format!("{content_digest}:{total}"),
            index_version: self.generation as u64,
        };
        let snapshot = QuerySnapshot::new(0, 0, self.generation as u64);
        let start = match query.cursor {
            None => 0,
            Some(ref cursor) => {
                let decoded = decode_cursor(cursor, &binding)?;
                let position = decoded
                    .after_key
                    .parse::<u64>()
                    .map_err(|_| TracesError::InvalidCursor)?;
                if position == 0 {
                    return Err(TracesError::InvalidCursor.into());
                }
                position
            }
        };
        let item_budget = ResponseBudget::from_protocol_limits().max_bytes as usize;
        let scan = scan_pi_thinking(
            bytes,
            start,
            TracesProtocolLimits::METADATA_LIMIT_MAX as usize,
            item_budget,
        )?;
        if query.cursor.is_some() && start >= scan.block_count {
            return Err(TracesError::InvalidCursor.into());
        }
        let budget = ResponseBudget::from_protocol_limits();
        let mut scan = scan;
        let mut end = scan.next;
        loop {
            let truncated = end < scan.block_count;
            let page = ThinkingPage {
                schema_version: STREAM_DIRECTORY_SCHEMA_VERSION,
                checkpoint_id: self.checkpoint.to_owned(),
                resource_id: resource_id.clone(),
                content_digest: content_digest.clone(),
                block_count: scan.block_count,
                items: scan.items.clone(),
                truncated,
                next_cursor: truncated
                    .then(|| encode_cursor(&binding, &snapshot, &end.to_string())),
            };
            // The scan budget ignores the response envelope, so drop tail blocks
            // until the real response fits. A single block that still exceeds the
            // protocol limit is a genuine 413.
            if fit_envelope(&page, &budget).is_ok() {
                return Ok(page);
            }
            if scan.items.len() <= 1 {
                return Err(TracesError::ResponseBudget.into());
            }
            scan.items.pop();
            end -= 1;
        }
    }

    async fn page(
        &self,
        db: &impl ConnectionTrait,
        store: &MegaObjectStorageWrapper,
        query: TranscriptQuery,
        cache: &BlobCache,
    ) -> Result<TranscriptPage, MegaError> {
        let budget = query
            .max_bytes
            .unwrap_or(TracesProtocolLimits::TEXT_BYTES_DEFAULT);
        if !(1..=TracesProtocolLimits::TEXT_BYTES_MAX).contains(&budget) {
            return Err(TracesError::InvalidParameter.into());
        }
        let row = db.query_one_raw(Statement::from_sql_and_values(
            DatabaseBackend::Postgres,
            "SELECT s.resource_id,s.status,s.redacted,s.content_digest,s.byte_len,t.hash_kind,a.state
             FROM trace_snapshot s JOIN trace_stream t ON t.id=s.stream_id CROSS JOIN trace_storage_state a
             WHERE s.stream_id=$1 AND s.generation=$2 AND s.session_id=$3 AND s.checkpoint_id=$4 AND s.first_seq<=$5",
            [
                self.stream.into(),
                self.generation.into(),
                self.session.into(),
                self.checkpoint.into(),
                self.watermark.into(),
            ],
        )).await?.ok_or(TracesError::UnknownScope)?;
        match row.try_get::<String>("", "status")?.as_str() {
            "complete" if row.try_get::<bool>("", "redacted")? => {}
            "invalid" => return Err(TracesError::ObjectIntegrity.into()),
            "over_budget" => return Err(TracesError::ResponseBudget.into()),
            _ => return Err(TracesError::UnknownScope.into()),
        }
        let hash: String = row.try_get("", "hash_kind")?;
        let state: String = row.try_get("", "state")?;
        cache.entries.lock().await.retain(|entry| {
            !Arc::ptr_eq(&entry.store.inner, &store.inner)
                || entry.key.stream != self.stream
                || (entry.key.generation == self.generation && entry.key.state == state)
        });
        let resource_id: String = row.try_get("", "resource_id")?;
        let content_digest: String = row.try_get("", "content_digest")?;
        let total: i64 = row.try_get("", "byte_len")?;
        let version = self.generation as u64;
        let binding = SnapshotBinding {
            scope: format!(
                "transcript-v2\0{}\0{}\0{}\0{}",
                self.stream, self.session, self.checkpoint, resource_id
            ),
            // The existing agent client increases max_bytes after its first page.
            filters: format!("{content_digest}:{total}"),
            index_version: version,
        };
        let snapshot = QuerySnapshot::new(0, 0, version);
        let start = match query.cursor {
            Some(cursor) => {
                let decoded = decode_cursor(&cursor, &binding)?;
                let pos = decoded
                    .after_key
                    .parse::<i64>()
                    .map_err(|_| TracesError::InvalidCursor)?;
                if pos <= 0
                    || pos >= total
                    || encode_cursor(&binding, &snapshot, &pos.to_string()) != cursor
                {
                    return Err(TracesError::InvalidCursor.into());
                }
                pos
            }
            None => 0,
        };
        let parts = db
            .query_all_raw(Statement::from_sql_and_values(
                DatabaseBackend::Postgres,
                "SELECT p.oid,p.ordinal,p.byte_start,p.byte_end,
                o.visible AND ($5 <> 'active' OR (g.object_type='blob'
                AND g.raw_bytes IS NULL AND g.size_bytes=p.byte_end-p.byte_start)) AS visible
             FROM trace_snapshot_part p LEFT JOIN trace_object o
             ON o.stream_id=p.stream_id AND o.hash_kind=$4 AND o.oid=p.oid
             LEFT JOIN trace_git_object g
             ON g.stream_id=p.stream_id AND g.hash_kind=$4 AND g.oid=p.oid
             WHERE p.stream_id=$1 AND p.generation=$2 AND p.checkpoint_id=$3 ORDER BY p.ordinal",
                [
                    self.stream.into(),
                    self.generation.into(),
                    self.checkpoint.into(),
                    hash.clone().into(),
                    state.clone().into(),
                ],
            ))
            .await?;
        // A complete zero-byte transcript still has an empty Git blob.
        if parts.is_empty() {
            return Err(TracesError::ObjectIntegrity.into());
        }
        let mut expected = 0;
        let mut bytes = Vec::with_capacity(budget as usize);
        let mut remaining = 2;
        let mut stopped = false;
        for (index, part) in parts.iter().enumerate() {
            let from: i64 = part.try_get("", "byte_start")?;
            let to: i64 = part.try_get("", "byte_end")?;
            let oid: String = part.try_get("", "oid")?;
            let key = Key {
                stream: self.stream.to_owned(),
                generation: self.generation,
                state: state.clone(),
                hash: hash.clone(),
                oid: oid.clone(),
            };
            if part.try_get::<i32>("", "ordinal")? != index as i32
                || from != expected
                || to < from
                || to > total
                || part.try_get::<Option<bool>>("", "visible")? != Some(true)
            {
                cache
                    .entries
                    .lock()
                    .await
                    .retain(|e| !e.matches(store, &key));
                return Err(TracesError::ObjectIntegrity.into());
            }
            expected = to;
            if stopped
                || (total != 0 && (to <= start || from == to))
                || bytes.len() >= budget as usize
            {
                continue;
            }
            let blob = cache
                .get(store, key, &mut remaining, async {
                    let raw = read_objects(
                        db,
                        store,
                        &[ObjectRead {
                            stream_id: self.stream,
                            hash_kind: &hash,
                            oid: &oid,
                        }],
                        ReadAudience::Public,
                        MissingObject::Reject,
                        Instant::now() + DEADLINE,
                        instance_read_permits(),
                        &IdleControl,
                    )
                    .await?
                    .pop()
                    .ok_or(TracesError::ObjectIntegrity)?;
                    // Active typed reads already validate identity and type.
                    if state != "active"
                        && raw_object_oid(&hash, RawObjectType::Blob, &raw, &IdleControl).await?
                            != oid
                    {
                        return Err(TracesError::ObjectIntegrity.into());
                    }
                    Ok(raw)
                })
                .await?;
            let Some(blob) = blob else {
                stopped = true;
                continue;
            };
            if blob.len() as i64 != to - from {
                return Err(TracesError::ObjectIntegrity.into());
            }
            let offset = (start - from).max(0) as usize;
            let end = blob.len().min(offset + budget as usize - bytes.len());
            bytes.extend_from_slice(&blob[offset..end]);
        }
        if expected != total {
            return Err(TracesError::ObjectIntegrity.into());
        }
        // A foreign writer can spread a single scalar over three or four
        // distinct objects. Keep the same cursor and retry with the two
        // verified objects warm rather than exceeding the cold-read bound.
        if stopped
            && bytes.len() < budget as usize
            && std::str::from_utf8(&bytes)
                .is_err_and(|e| e.valid_up_to() == 0 && e.error_len().is_none())
        {
            return Err(TracesError::QueryTimeout.into());
        }
        let text = prefix(&bytes, total - start, start)?;
        let end = start + text.len() as i64;
        let truncated = end < total;
        Ok(TranscriptPage {
            schema_version: STREAM_DIRECTORY_SCHEMA_VERSION,
            checkpoint_id: self.checkpoint.to_owned(),
            resource_id,
            content_digest,
            byte_start: start,
            byte_end: end,
            text: text.to_owned(),
            truncated,
            next_cursor: truncated.then(|| encode_cursor(&binding, &snapshot, &end.to_string())),
        })
    }
}

struct PiThinkingScan {
    block_count: u64,
    items: Vec<ThinkingBlock>,
    next: u64,
}

/// Stream the session and materialize only the requested page. Blocks before
/// `start` and beyond the page budgets are counted but never built, and the
/// current `turn_key` is shared through an `Arc` instead of being cloned into
/// every block (the previous implementation cloned it for the whole session).
fn scan_pi_thinking(
    bytes: &[u8],
    start: u64,
    max_items: usize,
    item_budget: usize,
) -> Result<PiThinkingScan, MegaError> {
    let text = std::str::from_utf8(bytes).map_err(|_| TracesError::ObjectIntegrity)?;
    let mut turn_key: Option<Arc<str>> = None;
    let mut block_count = 0u64;
    let mut items = Vec::new();
    let mut item_bytes = 0usize;
    let mut next = start;
    let mut page_full = false;
    for line in text.lines().filter(|line| !line.trim().is_empty()) {
        let entry: serde_json::Value =
            serde_json::from_str(line).map_err(|_| TracesError::ObjectIntegrity)?;
        if entry.get("type").and_then(|value| value.as_str()) != Some("message") {
            continue;
        }
        let Some(message) = entry.get("message") else {
            continue;
        };
        match message.get("role").and_then(|value| value.as_str()) {
            Some("user") => {
                // Reassign on every user entry: a missing or mistyped id must
                // not keep the previous turn's key.
                turn_key = entry
                    .get("id")
                    .and_then(|value| value.as_str())
                    .map(Arc::from);
            }
            Some("assistant") => {
                let Some(content) = message.get("content").and_then(|value| value.as_array())
                else {
                    continue;
                };
                for part in content {
                    if part.get("type").and_then(|value| value.as_str()) != Some("thinking") {
                        continue;
                    }
                    let Some(thinking) = part.get("thinking").and_then(|value| value.as_str())
                    else {
                        continue;
                    };
                    let index = block_count;
                    block_count += 1;
                    if page_full || index < start || items.len() >= max_items {
                        continue;
                    }
                    let block = ThinkingBlock {
                        turn_key: turn_key.as_ref().map(|key| key.to_string()),
                        thinking: thinking.to_owned(),
                        thinking_signature: part
                            .get("thinkingSignature")
                            .and_then(|value| value.as_str())
                            .map(str::to_owned),
                        redacted: part.get("redacted").and_then(|value| value.as_bool()),
                    };
                    let encoded =
                        serde_json::to_vec(&block).map_err(|_| TracesError::ResponseBudget)?;
                    if item_bytes + encoded.len() + 1 > item_budget {
                        // Keep the first block so the final envelope check can
                        // decide between paging it and a real 413; further blocks
                        // are only counted.
                        if items.is_empty() {
                            items.push(block);
                            next = index + 1;
                        }
                        page_full = true;
                        continue;
                    }
                    item_bytes += encoded.len() + 1;
                    items.push(block);
                    next = index + 1;
                }
            }
            _ => {}
        }
    }
    Ok(PiThinkingScan {
        block_count,
        items,
        next,
    })
}

fn prefix(bytes: &[u8], remaining: i64, start: i64) -> Result<&str, MegaError> {
    match std::str::from_utf8(bytes) {
        Ok("") if remaining != 0 => Err(TracesError::ObjectIntegrity.into()),
        Ok(text) => Ok(text),
        Err(e) if e.error_len().is_none() && (bytes.len() as i64) < remaining => {
            if e.valid_up_to() == 0 {
                return Err(TracesError::InvalidParameter.into());
            }
            Ok(std::str::from_utf8(&bytes[..e.valid_up_to()])
                .map_err(|_| TracesError::ObjectIntegrity)?)
        }
        Err(e) if start > 0 && e.valid_up_to() == 0 => Err(TracesError::InvalidCursor.into()),
        Err(_) => Err(TracesError::ObjectIntegrity.into()),
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};

    use sha2::{Digest, Sha256};

    use super::*;
    use crate::jupiter::{
        storage::{object_storage::mock_object_storage, trace_object_storage::put_raw},
        tests::migrated_trace_test_db,
    };

    const STREAM: &str = "c50c1430-ef3f-4dfe-a2dd-f52dff954221";
    const CP: &str = "3bd39dbe-cc54-4bac-8f13-144b61003c9c";

    async fn fixture(parts: &[&[u8]]) -> (DatabaseConnection, MegaObjectStorageWrapper) {
        let dir = tempfile::tempdir().unwrap();
        let db = migrated_trace_test_db(dir.path()).await;
        let store = mock_object_storage();
        let mut digest = Sha256::new();
        for part in parts {
            digest.update(part);
        }
        let sha = hex::encode(digest.finalize());
        let size = parts.iter().map(|p| p.len()).sum::<usize>();
        db.execute_unprepared(&format!("
            INSERT INTO trace_principal(id) VALUES ('{STREAM}');
            INSERT INTO trace_target(id,target_kind,project_path,active) VALUES ('{STREAM}','native','/project',true);
            INSERT INTO trace_stream(id,principal_id,target_id,source_repo_id,epoch_id,hash_kind,tip_oid)
                VALUES ('{STREAM}','{STREAM}','{STREAM}','source','{STREAM}','sha1','tip');
            INSERT INTO trace_ref_update(id,stream_id,ref_sequence,idempotency_key,new_tip,state)
                VALUES ('{STREAM}','{STREAM}',1,'key','tip','indexed');
            INSERT INTO trace_checkpoint(id,stream_id,checkpoint_key,original_tree) VALUES ('{CP}','{STREAM}','key','tree');
            INSERT INTO trace_resource(id,stream_id,checkpoint_id,ordinal,byte_start,byte_end)
                VALUES ('{CP}','{STREAM}','{CP}',0,0,{size});
            INSERT INTO trace_snapshot_head(stream_id,generation,indexed_seq) VALUES ('{STREAM}',1,1);
            INSERT INTO trace_snapshot_session VALUES ('{STREAM}','libra:one','session');
            INSERT INTO trace_snapshot(stream_id,generation,checkpoint_id,first_seq,session_id,agent_kind,
                redacted,resource_id,content_digest,byte_len,status)
                VALUES ('{STREAM}',1,'{CP}',1,'session','agent',true,'{CP}','{sha}',{size},'complete');
        ")).await.unwrap();
        let mut from = 0;
        for (i, part) in parts.iter().enumerate() {
            let oid = raw_object_oid("sha1", RawObjectType::Blob, part, &IdleControl)
                .await
                .unwrap();
            put_raw(&store, STREAM, "sha1", &oid, part).await.unwrap();
            let to = from + part.len();
            db.execute_unprepared(&format!("
                INSERT INTO trace_object(id,stream_id,hash_kind,oid,visible)
                    VALUES ('{}','{STREAM}','sha1','{oid}',true) ON CONFLICT DO NOTHING;
                INSERT INTO trace_snapshot_part VALUES ('{STREAM}',1,'{CP}',{i},'{oid}',{from},{to});
            ",uuid::Uuid::new_v4())).await.unwrap();
            from = to;
        }
        (db, store)
    }

    fn query(cursor: Option<String>, max_bytes: Option<u64>) -> TranscriptQuery {
        TranscriptQuery { cursor, max_bytes }
    }

    #[tokio::test]
    async fn traces_snapshot_transcript_from_git_without_search() {
        let (db, store) = fixture(&[b"abc", &[0xe4], &[0xb8, 0xad], b"abc"]).await;
        let request = |cursor| {
            read(
                &db,
                &store,
                STREAM,
                "session",
                CP,
                query(cursor, Some(5)),
                true,
            )
        };
        let first = request(None).await.unwrap();
        assert_eq!(first.text, "abc");
        let rest = read(
            &db,
            &store,
            STREAM,
            "session",
            CP,
            query(first.next_cursor.clone(), Some(131072)),
            true,
        )
        .await
        .unwrap();
        assert_eq!(rest.text, "中abc");
        let second = request(first.next_cursor.clone()).await.unwrap();
        assert_eq!(
            (second.byte_start, second.byte_end, second.text.as_str()),
            (3, 8, "中ab")
        );
        let last = request(second.next_cursor).await.unwrap();
        assert_eq!(last.text, "c");
        assert!(!last.truncated);
        assert_eq!(last.content_digest, hex::encode(Sha256::digest("abc中abc")));
        for (session, allowed) in [("other", true), ("session", false)] {
            assert!(matches!(
                read(&db, &store, STREAM, session, CP, query(None, None), allowed).await,
                Err(MegaError::Traces(TracesError::UnknownScope))
            ));
        }
        db.execute_unprepared("UPDATE trace_object SET visible=false")
            .await
            .unwrap();
        assert!(matches!(
            request(None).await,
            Err(MegaError::Traces(TracesError::ObjectIntegrity))
        ));
        db.execute_unprepared("UPDATE trace_snapshot SET status='unredacted',redacted=false")
            .await
            .unwrap();
        assert!(matches!(
            request(None).await,
            Err(MegaError::Traces(TracesError::UnknownScope))
        ));
        db.execute_unprepared("UPDATE trace_snapshot SET status='complete',redacted=true,content_digest=repeat('a',64)").await.unwrap();
        assert!(matches!(
            request(first.next_cursor).await,
            Err(MegaError::Traces(TracesError::InvalidCursor))
        ));
        assert!(prefix(&[0xe4], 3, 0).is_err());
        assert_eq!(prefix(&[], 0, 0).unwrap(), "");
    }

    #[test]
    fn pi_thinking_parser_groups_turns_and_ignores_tool_results() {
        let transcript = concat!(
            r#"{"type":"session","id":"session"}"#,
            "\n",
            r#"{"type":"message","id":"a0","message":{"role":"assistant","content":[{"type":"thinking","thinking":"before","thinkingSignature":"reasoning_content"}]}}"#,
            "\n",
            r#"{"type":"message","id":"u1","message":{"role":"user","content":[{"type":"text","text":"go"}]}}"#,
            "\n",
            r#"{"type":"message","id":"t1","message":{"role":"toolResult","content":[{"type":"thinking","thinking":"not reasoning"}]}}"#,
            "\n",
            r#"{"type":"message","id":"a1","message":{"role":"assistant","content":[{"type":"thinking","thinking":"inside","thinkingSignature":"reasoning_content","redacted":false},{"type":"text","text":"answer"}]}}"#,
            "\n"
        );
        let scan = scan_pi_thinking(transcript.as_bytes(), 0, 200, 1_000_000).unwrap();
        assert_eq!(scan.block_count, 2);
        assert_eq!(scan.items.len(), 2);
        assert_eq!(scan.items[0].turn_key, None);
        assert_eq!(scan.items[0].thinking, "before");
        assert_eq!(scan.items[0].redacted, None);
        assert_eq!(scan.items[1].turn_key.as_deref(), Some("u1"));
        assert_eq!(scan.items[1].thinking, "inside");
        assert_eq!(scan.items[1].redacted, Some(false));
        let encoded = serde_json::to_value(&scan.items[0]).unwrap();
        assert_eq!(encoded["thinkingSignature"], "reasoning_content");
        assert!(encoded.get("redacted").is_none());
        assert!(scan_pi_thinking(b"{not json}\n", 0, 200, 1_000_000).is_err());
        assert!(scan_pi_thinking(&[0xff], 0, 200, 1_000_000).is_err());
    }

    #[test]
    fn scan_pi_thinking_clears_turn_key_on_idless_user() {
        let transcript = concat!(
            r#"{"type":"message","id":"u1","message":{"role":"user","content":[]}}"#,
            "\n",
            r#"{"type":"message","id":"a1","message":{"role":"assistant","content":[{"type":"thinking","thinking":"first"}]}}"#,
            "\n",
            r#"{"type":"message","message":{"role":"user","content":[]}}"#,
            "\n",
            r#"{"type":"message","id":"a2","message":{"role":"assistant","content":[{"type":"thinking","thinking":"second"}]}}"#,
            "\n"
        );
        let scan = scan_pi_thinking(transcript.as_bytes(), 0, 200, 1_000_000).unwrap();
        assert_eq!(scan.items[0].turn_key.as_deref(), Some("u1"));
        assert_eq!(scan.items[1].turn_key, None);
    }

    #[test]
    fn scan_pi_thinking_bounds_materialization_to_the_page() {
        let user = "u".repeat(64 * 1024);
        let mut transcript = format!(
            "{{\"type\":\"message\",\"id\":\"{user}\",\"message\":{{\"role\":\"user\",\"content\":[]}}}}\n"
        );
        for index in 0..1000 {
            transcript.push_str(&format!(
                "{{\"type\":\"message\",\"id\":\"a{index}\",\"message\":{{\"role\":\"assistant\",\"content\":[{{\"type\":\"thinking\",\"thinking\":\"reasoning {index}\"}}]}}}}\n"
            ));
        }
        let scan = scan_pi_thinking(transcript.as_bytes(), 0, 200, 20_000_000).unwrap();
        assert_eq!(scan.block_count, 1000);
        assert_eq!(scan.items.len(), 200);
        assert_eq!(scan.next, 200);
        assert!(scan.next < scan.block_count);
        assert_eq!(
            scan.items[0].turn_key.as_deref().map(str::len),
            Some(user.len())
        );
        assert!(
            scan.items
                .iter()
                .all(|block| block.turn_key.as_deref() == Some(user.as_str()))
        );
        let second = scan_pi_thinking(transcript.as_bytes(), 200, 200, 20_000_000).unwrap();
        assert_eq!(second.block_count, 1000);
        assert_eq!(second.items.len(), 200);
        assert_eq!(second.items[0].thinking, "reasoning 200");
        assert_eq!(second.next, 400);
    }

    #[tokio::test]
    async fn traces_snapshot_thinking_ignores_pi_prefix_for_other_agents() {
        let entries = concat!(
            r#"{"type":"message","id":"u1","message":{"role":"user","content":[]}}"#,
            "\n",
            r#"{"type":"message","id":"a1","message":{"role":"assistant","content":[{"type":"thinking","thinking":"secret reasoning"}]}}"#,
            "\n"
        );
        let (db, store) = fixture(&[entries.as_bytes()]).await;
        // agent_kind 是 codex 时，即使 session_key 带 pi__ 前缀也不能走 Pi 解析。
        db.execute_unprepared(
            "UPDATE trace_snapshot SET agent_kind='codex';
             UPDATE trace_snapshot_session SET session_key='pi__example'",
        )
        .await
        .unwrap();
        let page = read_thinking(
            &db,
            &store,
            STREAM,
            "session",
            CP,
            ThinkingQuery { cursor: None },
            true,
        )
        .await
        .unwrap();
        assert_eq!(page.block_count, 0);
        assert!(page.items.is_empty());
    }

    #[tokio::test]
    async fn traces_snapshot_thinking_pages_blocks_near_the_response_limit() {
        // Two blocks whose raw encodings fill the response budget exactly, so the
        // response envelope pushes the combined page over the protocol limit. They
        // must be split across pages, not rejected as a single 413.
        let thinking = "t".repeat(524_231);
        let entries = format!(
            "{{\"type\":\"message\",\"id\":\"u1\",\"message\":{{\"role\":\"user\",\"content\":[]}}}}\n{{\"type\":\"message\",\"id\":\"a1\",\"message\":{{\"role\":\"assistant\",\"content\":[{{\"type\":\"thinking\",\"thinking\":\"{thinking}\"}}]}}}}\n{{\"type\":\"message\",\"id\":\"a2\",\"message\":{{\"role\":\"assistant\",\"content\":[{{\"type\":\"thinking\",\"thinking\":\"{thinking}\"}}]}}}}\n"
        );
        let (db, store) = fixture(&[entries.as_bytes()]).await;
        db.execute_unprepared("UPDATE trace_snapshot SET agent_kind='pi'")
            .await
            .unwrap();
        let query = |cursor| ThinkingQuery { cursor };
        let first = read_thinking(&db, &store, STREAM, "session", CP, query(None), true)
            .await
            .unwrap();
        assert_eq!(first.block_count, 2);
        assert_eq!(first.items.len(), 1);
        assert!(first.truncated);
        assert!(first.next_cursor.is_some());
        let second = read_thinking(
            &db,
            &store,
            STREAM,
            "session",
            CP,
            query(first.next_cursor.clone()),
            true,
        )
        .await
        .unwrap();
        assert_eq!(second.items.len(), 1);
        assert!(!second.truncated);
        assert!(second.next_cursor.is_none());
    }

    #[tokio::test]
    async fn traces_snapshot_thinking_accepts_transcripts_above_former_8_mib_cap() {
        // Above the old 8 MiB scan limit but below Libra's 16 MiB capture bound:
        // many small blocks must project thinking instead of returning 413.
        let thinking = "t".repeat(160 * 1024);
        let mut transcript = String::new();
        transcript.push_str(
            "{\"type\":\"message\",\"id\":\"u1\",\"message\":{\"role\":\"user\",\"content\":[]}}\n",
        );
        for index in 0..64 {
            transcript.push_str(&format!(
                "{{\"type\":\"message\",\"id\":\"a{index}\",\"message\":{{\"role\":\"assistant\",\"content\":[{{\"type\":\"thinking\",\"thinking\":\"{thinking}\"}}]}}}}\n"
            ));
        }
        assert!(transcript.len() > 8 * 1024 * 1024);
        let (db, store) = fixture(&[transcript.as_bytes()]).await;
        db.execute_unprepared("UPDATE trace_snapshot SET agent_kind='pi'")
            .await
            .unwrap();
        let page = read_thinking(
            &db,
            &store,
            STREAM,
            "session",
            CP,
            ThinkingQuery { cursor: None },
            true,
        )
        .await
        .unwrap();
        assert_eq!(page.block_count, 64);
        assert!(!page.items.is_empty());
    }

    #[tokio::test]
    async fn traces_snapshot_thinking_pi_only_and_paginates_complete_blocks() {
        let entries = (0..202)
            .map(|index| {
                if index == 0 {
                    serde_json::json!({"type":"message","id":"u1","message":{"role":"user","content":[]}})
                } else {
                    serde_json::json!({"type":"message","id":format!("a{index}"),"message":{"role":"assistant","content":[{"type":"thinking","thinking":format!("reasoning {index}"),"thinkingSignature":"reasoning_content"}]}})
                }
            })
            .map(|entry| entry.to_string())
            .collect::<Vec<_>>()
            .join("\n");
        let (db, store) = fixture(&[entries.as_bytes()]).await;
        let query = |cursor| ThinkingQuery { cursor };
        let unsupported = read_thinking(&db, &store, STREAM, "session", CP, query(None), true)
            .await
            .unwrap();
        assert_eq!(unsupported.block_count, 0);
        assert!(unsupported.items.is_empty());
        assert!(!unsupported.truncated);

        db.execute_unprepared("UPDATE trace_snapshot SET agent_kind='pi'")
            .await
            .unwrap();
        let first = read_thinking(&db, &store, STREAM, "session", CP, query(None), true)
            .await
            .unwrap();
        assert_eq!(first.block_count, 201);
        assert_eq!(first.items.len(), 200);
        assert_eq!(first.items[0].turn_key.as_deref(), Some("u1"));
        assert_eq!(first.items[0].thinking, "reasoning 1");
        assert!(first.truncated);
        assert!(first.next_cursor.is_some());
        let second = read_thinking(
            &db,
            &store,
            STREAM,
            "session",
            CP,
            query(first.next_cursor.clone()),
            true,
        )
        .await
        .unwrap();
        assert_eq!(second.block_count, 201);
        assert_eq!(second.items.len(), 1);
        assert_eq!(second.items[0].thinking, "reasoning 201");
        assert!(!second.truncated);
        assert!(second.next_cursor.is_none());
        assert!(matches!(
            read_thinking(
                &db,
                &store,
                STREAM,
                "session",
                CP,
                query(Some("invalid".to_owned())),
                true,
            )
            .await,
            Err(MegaError::Traces(TracesError::InvalidCursor))
        ));
    }

    #[tokio::test]
    async fn traces_snapshot_transcript_cold_character_split() {
        let (db, store) = fixture(&[&[0xf0], &[0x9f], &[0xa6], &[0x80]]).await;
        let request = || read(&db, &store, STREAM, "session", CP, query(None, None), true);
        assert!(matches!(
            request().await,
            Err(MegaError::Traces(TracesError::QueryTimeout))
        ));
        assert_eq!(request().await.unwrap().text, "🦀");
    }

    #[tokio::test]
    async fn traces_snapshot_transcript_integrity_and_empty() {
        let (db, store) = fixture(&[b""]).await;
        let page = read(&db, &store, STREAM, "session", CP, query(None, None), true)
            .await
            .unwrap();
        assert_eq!(
            (page.byte_start, page.byte_end, page.text, page.next_cursor),
            (0, 0, String::new(), None)
        );
        let other = mock_object_storage();
        let oid = raw_object_oid("sha1", RawObjectType::Blob, b"", &IdleControl)
            .await
            .unwrap();
        put_raw(&other, STREAM, "sha1", &oid, b"wrong")
            .await
            .unwrap();
        assert!(matches!(
            read(&db, &other, STREAM, "session", CP, query(None, None), true).await,
            Err(MegaError::Traces(TracesError::ObjectIntegrity))
        ));
        db.execute_unprepared("DELETE FROM trace_snapshot_part")
            .await
            .unwrap();
        assert!(matches!(
            read(&db, &store, STREAM, "session", CP, query(None, None), true).await,
            Err(MegaError::Traces(TracesError::ObjectIntegrity))
        ));
    }

    #[tokio::test]
    async fn traces_snapshot_transcript_large_blob() {
        let data = vec![b'A'; 50 * 1024 * 1024];
        let (db, store) = fixture(&[&data]).await;
        let cache = BlobCache::new(CAPACITY);
        let request = |cursor| {
            read_authorized(
                &db,
                &store,
                STREAM,
                "session",
                CP,
                query(cursor, None),
                &cache,
            )
        };
        let mut elapsed = Vec::new();
        let mut cursor = None;
        let mut start = 0;
        loop {
            let now = Instant::now();
            let page = request(cursor).await.unwrap();
            elapsed.push(now.elapsed());
            assert_eq!(page.byte_start, start);
            assert_eq!(
                page.text.as_bytes(),
                &data[start as usize..page.byte_end as usize]
            );
            start = page.byte_end;
            cursor = page.next_cursor;
            if cursor.is_none() {
                break;
            }
        }
        assert_eq!(start as usize, data.len());
        assert_eq!(elapsed.len(), 3200);
        assert_eq!(cache.loads.load(Ordering::Relaxed), 1);
        elapsed.sort();
        eprintln!(
            "50 MiB / 3200 pages, 1 load, excess bytes 0, P95 {:?}, slowest {:?}",
            elapsed[3039],
            elapsed.last()
        );
        cache.entries.lock().await.clear();
        request(None).await.unwrap();
        assert_eq!(cache.loads.load(Ordering::Relaxed), 2);
    }

    #[tokio::test]
    async fn traces_snapshot_transcript_concurrency() {
        let cache = BlobCache::new(4);
        let store = mock_object_storage();
        let key = |i: usize| Key {
            stream: STREAM.into(),
            generation: 1,
            state: "legacy".into(),
            hash: "sha1".into(),
            oid: i.to_string(),
        };
        let live = AtomicUsize::new(0);
        let peak = AtomicUsize::new(0);
        let run = |i: usize| {
            let key = key(i);
            async {
                cache
                    .get(&store, key, &mut 2, async {
                        let n = live.fetch_add(1, Ordering::SeqCst) + 1;
                        peak.fetch_max(n, Ordering::SeqCst);
                        tokio::time::sleep(Duration::from_millis(5)).await;
                        live.fetch_sub(1, Ordering::SeqCst);
                        Ok(vec![0; 4])
                    })
                    .await
                    .unwrap()
                    .unwrap()
            }
        };
        futures::future::join_all((0..8).map(|_| run(0))).await;
        assert_eq!(cache.loads.load(Ordering::Relaxed), 1);
        futures::future::join_all((1..9).map(run)).await;
        assert_eq!(peak.load(Ordering::SeqCst), 2);
        assert_eq!(cache.entries.lock().await.len(), 1);
        let mut left = 2;
        let pending = cache.get(&store, key(10), &mut left, std::future::pending());
        assert!(
            tokio::time::timeout(Duration::from_millis(5), pending)
                .await
                .is_err()
        );
        assert_eq!(cache.permits.available_permits(), 2);
        run(10).await;
    }
}
