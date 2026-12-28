//! Fixed MST/2 admission policy. Each lane owns its queue, transport credit
//! and FIFO streams. Blocking on one lane cannot take another lane's reserve.

use std::{
    collections::HashMap,
    sync::{Arc, Mutex, Weak},
    time::Duration,
};

use tokio::sync::{OnceCell, OwnedSemaphorePermit, Semaphore};

use super::error::{SnapshotError, SnapshotErrorCode};
use crate::config::Mst2Config;

pub const MAX_ITEMS: usize = 128;
pub const MAX_BATCH_BYTES: usize = 8 * 1024 * 1024;
const PENDING_ITEMS: usize = MAX_ITEMS * 16;
const MIB: usize = 1024 * 1024;
const QUEUE_TIMEOUT: Duration = Duration::from_secs(10);

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum WorkClass {
    MetadataDemand,
    ContentDemand,
    FullHydrate,
    Prefetch,
}

struct Lane {
    streams: Arc<Semaphore>,
    pending: Arc<Semaphore>,
    transport: Arc<Semaphore>,
    capacity: usize,
}

impl Lane {
    fn new(streams: usize, capacity: usize) -> Self {
        Self {
            streams: Arc::new(Semaphore::new(streams)),
            pending: Arc::new(Semaphore::new(PENDING_ITEMS)),
            transport: Arc::new(Semaphore::new(capacity)),
            capacity,
        }
    }
}

/// Constructed only after validating the entire fixed-path request and its
/// current verified facts. A digest alone cannot identify a physical source.
#[derive(Hash, PartialEq, Eq)]
pub(crate) struct ObjectSource {
    pub(crate) fact_id: i64,
    pub(crate) oid: String,
    pub(crate) digest: [u8; 32],
    pub(crate) size: u64,
}

type ObjectFlight = OnceCell<Vec<u8>>;

pub struct Scheduler {
    objects: Mutex<HashMap<ObjectSource, Weak<ObjectFlight>>>,
    metadata: Lane,
    demand: Lane,
    hydrate: Lane,
    prefetch: Lane,
}

/// A streamed response owns the stream slot. Its last retained frame (which
/// may outlive the body) releases the transport reservation.
pub struct Admission {
    pub(crate) class: WorkClass,
    _stream: OwnedSemaphorePermit,
    pub(crate) transport: Arc<OwnedSemaphorePermit>,
}

impl Scheduler {
    pub fn new(config: &Mst2Config) -> Self {
        let reserved = config
            .hydrate_reserved_streams
            .clamp(1, Mst2Config::DATA_STREAMS - 1);
        let speculative = config
            .prefetch_streams
            .min(Mst2Config::MAX_PREFETCH_STREAMS);
        Self {
            objects: Mutex::default(),
            metadata: Lane::new(4, 64 * MIB),
            demand: Lane::new(Mst2Config::DATA_STREAMS - reserved, 192 * MIB),
            hydrate: Lane::new(reserved, 192 * MIB),
            prefetch: Lane::new(speculative, speculative.max(1) * MAX_BATCH_BYTES),
        }
    }

    /// Active readers alone own the verified result. Failures and cancelled
    /// leaders leave the cell uninitialized so a waiter can retry on its
    /// own authorized source. No handler or credentials enter the registry.
    pub(crate) async fn read_object<E>(
        &self,
        source: ObjectSource,
        read: impl Future<Output = Result<Vec<u8>, E>>,
    ) -> Result<Vec<u8>, E> {
        let flight = {
            let mut objects = self.objects.lock().unwrap_or_else(|e| e.into_inner());
            objects.retain(|_, weak| weak.strong_count() != 0);
            if let Some(active) = objects.get(&source).and_then(Weak::upgrade) {
                Some(active)
            } else if objects.len() < MAX_ITEMS {
                let active = Arc::new(OnceCell::new());
                objects.insert(source, Arc::downgrade(&active));
                Some(active)
            } else {
                None
            }
        };
        let Some(flight) = flight else {
            return read.await;
        };
        let verified = flight.get_or_try_init(|| read).await?;
        Ok(verified.clone())
    }

    /// Never spawn a waiting task. Bound queued items *before* enqueuing
    /// semaphore waiters. Saturation and stalls are visible to the caller.
    pub async fn admit(
        &self,
        class: WorkClass,
        items: usize,
        bytes: usize,
    ) -> Result<Admission, SnapshotError> {
        let lane = match class {
            WorkClass::MetadataDemand => &self.metadata,
            WorkClass::ContentDemand => &self.demand,
            WorkClass::FullHydrate => &self.hydrate,
            WorkClass::Prefetch => &self.prefetch,
        };
        if items == 0 || items > PENDING_ITEMS || bytes > lane.capacity {
            return Err(SnapshotError::new(
                SnapshotErrorCode::LimitExceeded,
                "snapshot work exceeds lane capacity",
            ));
        }
        let paused = || {
            if class != WorkClass::Prefetch {
                tracing::warn!(
                    ?class,
                    items,
                    bytes,
                    paused = true,
                    "MST/2 admission paused"
                );
            }
            SnapshotError::new(
                SnapshotErrorCode::TemporaryUnavailable,
                "snapshot work paused by back-pressure",
            )
        };
        let _pending = lane
            .pending
            .try_acquire_many(items as u32)
            .map_err(|_| paused())?;
        let acquire = async {
            let stream = lane.streams.clone().acquire_owned().await.ok()?;
            let transport = lane
                .transport
                .clone()
                .acquire_many_owned(bytes as u32)
                .await
                .ok()?;
            Some(Admission {
                class,
                _stream: stream,
                transport: Arc::new(transport),
            })
        };
        if class == WorkClass::Prefetch {
            // Speculation is disposable and never waits behind a busy peer.
            use futures::FutureExt;
            return acquire.now_or_never().flatten().ok_or_else(paused);
        }
        tokio::time::timeout(QUEUE_TIMEOUT, acquire)
            .await
            .ok()
            .flatten()
            .ok_or_else(paused)
    }
}

/// Consecutive ranges only. Preserve request order and never read a gap, a
/// different source, or more than one batch worth of verified misses.
pub(crate) fn batch_len<K: Eq>(units: impl IntoIterator<Item = (K, u64, usize)>) -> usize {
    let mut last = None;
    let mut total = 0;
    let mut count = 0;
    for (source, index, bytes) in units.into_iter().take(MAX_ITEMS) {
        if bytes > MAX_BATCH_BYTES - total
            || last
                .as_ref()
                .is_some_and(|(key, next)| key != &source || *next != Some(index))
        {
            break;
        }
        total += bytes;
        count += 1;
        last = Some((source, index.checked_add(1)));
    }
    count
}

/// Scope-relative metadata only, from root through the immediate parent.
pub fn ancestors(directory: &str) -> Result<Vec<&str>, SnapshotError> {
    super::view::validate_scope_relative_path(directory)?;
    if directory == "/" {
        return Ok(Vec::new());
    }
    Ok(directory
        .match_indices('/')
        .map(|(end, _)| &directory[..end.max(1)])
        .collect())
}

#[cfg(test)]
mod tests {
    use WorkClass::*;
    use futures::{FutureExt, poll};

    use super::*;

    #[tokio::test]
    async fn verified_objects_join_only_matching_live_sources() {
        let scheduler = Scheduler::new(&Mst2Config::default());
        let key = |fact_id| ObjectSource {
            fact_id,
            oid: "a".repeat(40),
            digest: [2; 32],
            size: 1,
        };
        let (release, ready) = tokio::sync::oneshot::channel();
        let mut owner = Box::pin(scheduler.read_object(key(1), async {
            ready.await.unwrap();
            Ok::<_, ()>(vec![1])
        }));
        assert!(poll!(&mut owner).is_pending());
        let mut waiter = Box::pin(scheduler.read_object(key(1), async { Err(()) }));
        assert!(poll!(&mut waiter).is_pending());
        assert!(
            scheduler
                .read_object(key(2), async { Err(()) })
                .await
                .is_err()
        );
        release.send(()).unwrap();
        assert_eq!(owner.await.unwrap(), [1]);
        assert_eq!(waiter.await.unwrap(), [1]);
        assert!(
            scheduler
                .read_object(key(1), async { Err(()) })
                .await
                .is_err()
        );
        assert_eq!(
            scheduler
                .read_object(key(1), async { Ok::<_, ()>(vec![2]) })
                .await
                .unwrap(),
            [2]
        );
    }

    #[tokio::test]
    async fn anti_starvation_full_hydrate_progresses_under_continuous_demand() {
        let scheduler = Scheduler::new(&Mst2Config::default());
        let mut held = Vec::new();
        for (class, count) in [(MetadataDemand, 4), (ContentDemand, 7)] {
            for _ in 0..count {
                held.push(scheduler.admit(class, 1, MIB).await.unwrap());
            }
        }
        let mut metadata = Box::pin(scheduler.admit(MetadataDemand, 1, MIB));
        let mut content = Box::pin(scheduler.admit(ContentDemand, 1, MIB));
        assert!(poll!(&mut metadata).is_pending());
        assert!(poll!(&mut content).is_pending());
        let mut completed = 0;
        for _ in 0..64 {
            // Each tick gets a fresh Tokio cooperative poll budget.
            tokio::task::yield_now().await;
            for class in [ContentDemand, MetadataDemand] {
                assert!(scheduler.admit(class, 1, 1).now_or_never().is_none());
            }
            let permit = scheduler
                .admit(FullHydrate, 128, 129 * MIB)
                .now_or_never()
                .expect("hydration must advance within one poll")
                .unwrap();
            completed += 1;
            drop(permit);
        }
        assert_eq!(completed, 64);
        drop(held);
        assert!(metadata.await.is_ok());
        assert!(content.await.is_ok());
    }

    #[tokio::test]
    async fn bounded_queue_pauses_and_cancellation_returns_credit() {
        let scheduler = Scheduler::new(&Mst2Config::default());
        let active = scheduler.admit(FullHydrate, 1, MIB).await.unwrap();
        let mut waiting = Box::pin(scheduler.admit(FullHydrate, PENDING_ITEMS, MIB));
        assert!(poll!(&mut waiting).is_pending());
        let err = scheduler.admit(FullHydrate, 1, 1).await.err().unwrap();
        assert_eq!(err.code, SnapshotErrorCode::TemporaryUnavailable);
        assert!(err.message.contains("paused"));
        drop(waiting);
        drop(active);
        let held = scheduler.admit(ContentDemand, 1, 192 * MIB).await.unwrap();
        let clone = held.transport.clone();
        drop(held);
        assert!(
            scheduler
                .admit(ContentDemand, 1, 1)
                .now_or_never()
                .is_none()
        );
        assert!(scheduler.admit(FullHydrate, 1, 192 * MIB).await.is_ok());
        drop(clone);
        assert!(scheduler.admit(ContentDemand, 1, 1).await.is_ok());
    }

    #[tokio::test]
    async fn prefetch_disabled_preserves_all_required_classes() {
        let config = Mst2Config {
            scheduling_enabled: true,
            ..Default::default()
        };
        let scheduler = Scheduler::new(&config);
        assert!(scheduler.admit(Prefetch, 1, 1).await.is_err());
        for class in [MetadataDemand, ContentDemand, FullHydrate] {
            assert!(scheduler.admit(class, 1, 1).await.is_ok());
        }
        let scheduler = Scheduler::new(&Mst2Config {
            prefetch_streams: 1,
            ..config
        });
        let speculative = scheduler.admit(Prefetch, 1, 1).await.unwrap();
        assert!(scheduler.admit(Prefetch, 1, 1).await.is_err());
        let promised = scheduler.admit(FullHydrate, 1, 1).await.unwrap();
        drop(speculative);
        assert!(scheduler.admit(Prefetch, 1, 1).await.is_ok());
        assert!(scheduler.admit(FullHydrate, 1, 1).now_or_never().is_none());
        drop(promised);
    }

    #[test]
    fn directory_prefetch_has_only_strict_ancestors() {
        assert!(ancestors("/").unwrap().is_empty());
        assert_eq!(ancestors("/a/b/c").unwrap(), ["/", "/a", "/a/b"]);
        assert!(ancestors("/a/../c").is_err());
    }

    #[test]
    fn same_source_batches_preserve_gaps_caps_and_order() {
        assert_eq!(batch_len([(1, 0, MIB)]), 1);
        assert_eq!(batch_len((0..200).map(|i| (1, i, MIB))), 8);
        assert_eq!(batch_len((0..200).map(|i| (1, i, 1))), 128);
        assert_eq!(batch_len([(1, 0, 2), (1, 1, 1), (2, 2, 2)]), 2);
        assert_eq!(batch_len([(1, 1, 2), (1, 3, 2)]), 1);
        assert_eq!(batch_len([(1, 1, 2), (1, 0, 2)]), 1);
    }
}
