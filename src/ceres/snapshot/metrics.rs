//! Spec 13 measurements are local diagnostics. A server finishing an HTTP
//! response cannot attest to a client's traversal, verification or fsync.

use std::{
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};

use serde::Serialize;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize)]
pub struct IncrementalMeters {
    pub server_rebuild_bytes: u64,
    pub network_retransmit_bytes: u64,
    pub client_traversal_nodes: u64,
}

impl IncrementalMeters {
    pub fn rebuild(&mut self, bytes: u64) {
        self.server_rebuild_bytes = self.server_rebuild_bytes.saturating_add(bytes);
    }

    /// Count a transfer only when that exact verified unit was already local.
    pub fn receive(&mut self, bytes: u64, already_verified: bool) {
        if already_verified {
            self.network_retransmit_bytes = self.network_retransmit_bytes.saturating_add(bytes);
        }
    }

    pub fn visit(&mut self) {
        self.client_traversal_nodes = self.client_traversal_nodes.saturating_add(1);
    }
}

/// Elapsed milestones from the same origin. Missing milestones are unknown.
/// Only the consumer can confirm durability after verification.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct PhaseTimings {
    #[serde(rename = "T_mount", skip_serializing_if = "Option::is_none")]
    mount: Option<u64>,
    #[serde(rename = "T_first_useful", skip_serializing_if = "Option::is_none")]
    first_useful: Option<u64>,
    #[serde(
        rename = "T_metadata_complete",
        skip_serializing_if = "Option::is_none"
    )]
    metadata_complete: Option<u64>,
    #[serde(rename = "T_content_complete", skip_serializing_if = "Option::is_none")]
    content_complete: Option<u64>,
    #[serde(rename = "T_durable_complete", skip_serializing_if = "Option::is_none")]
    durable_complete: Option<u64>,
    failed: bool,
}

impl PhaseTimings {
    pub fn mounted(&mut self, ms: u64) {
        self.mount.get_or_insert(ms);
    }

    pub fn first_useful(&mut self, ms: u64) {
        self.first_useful.get_or_insert(ms);
    }

    pub fn metadata_complete(&mut self, ms: u64) {
        self.metadata_complete.get_or_insert(ms);
    }

    pub fn content_complete(&mut self, ms: u64) {
        self.content_complete.get_or_insert(ms);
    }

    pub fn finish(&mut self, ms: u64, verified_and_synced: bool) {
        self.failed |= !verified_and_synced;
        if self.failed {
            self.durable_complete = None;
        } else if self.metadata_complete.is_some_and(|t| t <= ms)
            && self.content_complete.is_some_and(|t| t <= ms)
        {
            self.durable_complete.get_or_insert(ms);
        }
    }
}

#[derive(Debug, Default, Serialize)]
pub struct ServerTimings {
    pub queue_ms: u64,
    pub rpc_ms: u64,
    pub verify_ms: u64,
    pub compress_ms: u64,
    pub server_rebuild_bytes: u64,
}

/// Accumulate short verification and compression spans before rounding.
#[derive(Default)]
pub(crate) struct RequestMetrics {
    queue_us: AtomicU64,
    verify_us: AtomicU64,
    compress_us: AtomicU64,
    rebuild: AtomicU64,
}

tokio::task_local! {
    pub(crate) static CURRENT: Arc<RequestMetrics>;
}

fn micros(elapsed: Duration) -> u64 {
    u64::try_from(elapsed.as_micros()).unwrap_or(u64::MAX)
}

impl RequestMetrics {
    pub(crate) fn timings(&self, elapsed: Duration) -> ServerTimings {
        let queue = self.queue_us.load(Ordering::Relaxed);
        ServerTimings {
            queue_ms: queue / 1000,
            rpc_ms: micros(elapsed).saturating_sub(queue) / 1000,
            verify_ms: self.verify_us.load(Ordering::Relaxed) / 1000,
            compress_ms: self.compress_us.load(Ordering::Relaxed) / 1000,
            server_rebuild_bytes: self.rebuild.load(Ordering::Relaxed),
        }
    }
}

pub(crate) fn record_queue(elapsed: Duration) {
    let _ = CURRENT.try_with(|m| m.queue_us.fetch_add(micros(elapsed), Ordering::Relaxed));
}

pub(crate) fn record_rebuild(bytes: u64) {
    let _ = CURRENT.try_with(|m| m.rebuild.fetch_add(bytes, Ordering::Relaxed));
}

pub(crate) fn verify<T>(op: impl FnOnce() -> T) -> T {
    let start = Instant::now();
    let result = op();
    let _ = CURRENT.try_with(|m| {
        m.verify_us
            .fetch_add(micros(start.elapsed()), Ordering::Relaxed)
    });
    result
}

pub(crate) fn compress<T>(op: impl FnOnce() -> T) -> T {
    let start = Instant::now();
    let result = op();
    let _ = CURRENT.try_with(|m| {
        m.compress_us
            .fetch_add(micros(start.elapsed()), Ordering::Relaxed)
    });
    result
}

#[cfg(test)]
#[path = "evaluation_tests.rs"]
mod evaluation;
