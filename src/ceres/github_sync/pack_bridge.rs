//! Bounded async-to-sync bridge from Q6a [`ReportedPackStream`] (or any
//! `Stream<Item = Result<Bytes, PackStreamError>>`) to a synchronous iterator
//! for outbound `git-receive-pack` (`plan-20260920` `OX-49`, `OX-72`;
//! `docs/refactoring/github-sync.md` Q6a/Q6b).
//!
//! Guarantees:
//! - Bounded queue of at most [`PACK_BRIDGE_CAPACITY`] (64) chunks.
//! - Every enqueued chunk is at most [`PACK_BRIDGE_MAX_CHUNK_BYTES`] (16 KiB),
//!   capping buffered bridge payload at 1 MiB.
//! - Producer backpressure when the consumer stalls.
//! - Terminal `PackStreamError` is preserved explicitly via
//!   [`PackBridgeTerminal::StreamError`] and never disguised as clean EOF.
//! - Synchronous iteration runs strictly on a blocking executor
//!   (`tokio::task::spawn_blocking`), never blocking Tokio async workers.
//! - Early close/drop cancels the pump and drops the upstream stream,
//!   triggering `OX-33` producer/encoder cancellation ownership.

use std::{
    sync::{Arc, Mutex},
    time::Duration,
};

use bytes::Bytes;
use futures::{Stream, StreamExt};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use crate::ceres::pack::{PackStreamError, ReportedPackStream};

/// Maximum number of in-flight pack chunks resident in the bridge channel
/// (`OX-49` AC-2, Q6b output window cap).
pub const PACK_BRIDGE_CAPACITY: usize = 64;

/// Maximum byte length of any single enqueued chunk (`OX-49` AC-3, 16 KiB).
pub const PACK_BRIDGE_MAX_CHUNK_BYTES: usize = 16 * 1024;

/// Explicit terminal outcome of a bridged pack stream (`OX-49` AC-5, AC-6).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PackBridgeTerminal {
    /// Upstream stream yielded `None` cleanly after all chunks were delivered.
    CleanEof,
    /// Upstream stream yielded a terminal `PackStreamError`.
    StreamError(PackStreamError),
    /// Consumer dropped or closed the bridge prior to clean EOF.
    ClosedEarly,
}

#[derive(Default)]
struct TerminalSlot {
    outcome: Mutex<Option<PackBridgeTerminal>>,
}

impl TerminalSlot {
    fn set_if_empty(&self, outcome: PackBridgeTerminal) {
        if let Ok(mut guard) = self.outcome.lock()
            && guard.is_none()
        {
            *guard = Some(outcome);
        }
    }

    fn get(&self) -> Option<PackBridgeTerminal> {
        self.outcome.lock().ok().and_then(|g| g.clone())
    }
}

/// Synchronous chunk iterator backed by a bounded 64×16 KiB channel (`OX-49`).
///
/// **Must only be consumed inside `tokio::task::spawn_blocking` (or another
/// dedicated blocking thread), never directly on a Tokio async worker thread.**
pub struct BoundedPackIterator {
    rx: mpsc::Receiver<Bytes>,
    cancel: CancellationToken,
    terminal: Arc<TerminalSlot>,
    exhausted: bool,
}

impl BoundedPackIterator {
    /// Explicitly close the iterator early, signalling the upstream pump to
    /// drop the stream and trigger `OX-33` cancellation.
    pub fn close(&mut self) {
        if !self.exhausted {
            self.terminal.set_if_empty(PackBridgeTerminal::ClosedEarly);
        }
        self.cancel.cancel();
        self.rx.close();
    }

    /// Inspect the explicit terminal outcome once iteration ends (`OX-49` AC-5/6).
    /// Returns `None` if the stream has not yet reached a terminal state.
    pub fn terminal_result(&self) -> Option<PackBridgeTerminal> {
        self.terminal.get()
    }
}

impl Iterator for BoundedPackIterator {
    type Item = Bytes;

    fn next(&mut self) -> Option<Self::Item> {
        if self.exhausted {
            return None;
        }
        match self.rx.blocking_recv() {
            Some(chunk) => Some(chunk),
            None => {
                self.exhausted = true;
                None
            }
        }
    }
}

impl Drop for BoundedPackIterator {
    fn drop(&mut self) {
        self.close();
    }
}

/// Async control handle paired with [`BoundedPackIterator`]. Owns the
/// background pump task and provides bounded cancellation + join (`OX-49` AC-8).
pub struct PackBridgeControl {
    cancel: CancellationToken,
    terminal: Arc<TerminalSlot>,
    pump_handle: Option<tokio::task::JoinHandle<()>>,
}

/// Timeout error returned by [`PackBridgeControl::cancel_and_join`] (`OX-49`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, thiserror::Error)]
#[error("timed out waiting for pack bridge pump task to join")]
pub struct PackBridgeJoinTimeout;

impl PackBridgeControl {
    /// Signal cancellation to the pump (which drops the upstream stream).
    pub fn cancel(&self) {
        self.terminal.set_if_empty(PackBridgeTerminal::ClosedEarly);
        self.cancel.cancel();
    }

    /// Read the recorded terminal state without consuming the handle.
    pub fn terminal_result(&self) -> Option<PackBridgeTerminal> {
        self.terminal.get()
    }

    /// Wait for the pump task to finish cleanly and return the explicit
    /// terminal outcome.
    pub async fn finish(mut self) -> PackBridgeTerminal {
        if let Some(handle) = self.pump_handle.take() {
            let _ = handle.await;
        }
        self.terminal
            .get()
            .unwrap_or(PackBridgeTerminal::ClosedEarly)
    }

    /// Cancel the pump (dropping the upstream stream) and await bounded
    /// completion of the pump and any owned `ReportedPackStream` coordinator.
    pub async fn cancel_and_join(
        mut self,
        timeout: Duration,
    ) -> Result<PackBridgeTerminal, PackBridgeJoinTimeout> {
        self.cancel();
        if let Some(handle) = self.pump_handle.take()
            && tokio::time::timeout(timeout, handle).await.is_err()
        {
            return Err(PackBridgeJoinTimeout);
        }
        Ok(self
            .terminal
            .get()
            .unwrap_or(PackBridgeTerminal::ClosedEarly))
    }
}

impl Drop for PackBridgeControl {
    fn drop(&mut self) {
        self.cancel.cancel();
    }
}

/// Pair of synchronous [`BoundedPackIterator`] and async [`PackBridgeControl`].
pub struct PackBridge {
    pub iter: BoundedPackIterator,
    pub control: PackBridgeControl,
}

async fn pump_generic_stream<S>(
    mut stream: S,
    tx: mpsc::Sender<Bytes>,
    cancel: CancellationToken,
    terminal: Arc<TerminalSlot>,
) where
    S: Stream<Item = Result<Bytes, PackStreamError>> + Send + Unpin + 'static,
{
    loop {
        let next_item = tokio::select! {
            biased;
            _ = cancel.cancelled() => {
                terminal.set_if_empty(PackBridgeTerminal::ClosedEarly);
                drop(stream);
                return;
            }
            item = stream.next() => item,
        };

        match next_item {
            Some(Ok(chunk)) => {
                if chunk.is_empty() {
                    continue;
                }
                let mut offset = 0usize;
                while offset < chunk.len() {
                    let end = (offset + PACK_BRIDGE_MAX_CHUNK_BYTES).min(chunk.len());
                    let slice = chunk.slice(offset..end);
                    offset = end;

                    let sent = tokio::select! {
                        biased;
                        _ = cancel.cancelled() => false,
                        res = tx.send(slice) => res.is_ok(),
                    };
                    if !sent {
                        terminal.set_if_empty(PackBridgeTerminal::ClosedEarly);
                        drop(stream);
                        return;
                    }
                }
            }
            Some(Err(err)) => {
                // AC-5: preserve explicit PackStreamError before closing tx.
                terminal.set_if_empty(PackBridgeTerminal::StreamError(err));
                drop(stream);
                return;
            }
            None => {
                // AC-6: clean EOF only when upstream stream returns None.
                terminal.set_if_empty(PackBridgeTerminal::CleanEof);
                drop(stream);
                return;
            }
        }
    }
}

async fn pump_reported_stream(
    mut stream: ReportedPackStream,
    tx: mpsc::Sender<Bytes>,
    cancel: CancellationToken,
    terminal: Arc<TerminalSlot>,
) {
    loop {
        let next_item = tokio::select! {
            biased;
            _ = cancel.cancelled() => {
                terminal.set_if_empty(PackBridgeTerminal::ClosedEarly);
                stream.cancel_and_join().await;
                return;
            }
            item = stream.next() => item,
        };

        match next_item {
            Some(Ok(chunk)) => {
                if chunk.is_empty() {
                    continue;
                }
                let mut offset = 0usize;
                while offset < chunk.len() {
                    let end = (offset + PACK_BRIDGE_MAX_CHUNK_BYTES).min(chunk.len());
                    let slice = chunk.slice(offset..end);
                    offset = end;

                    let sent = tokio::select! {
                        biased;
                        _ = cancel.cancelled() => false,
                        res = tx.send(slice) => res.is_ok(),
                    };
                    if !sent {
                        terminal.set_if_empty(PackBridgeTerminal::ClosedEarly);
                        stream.cancel_and_join().await;
                        return;
                    }
                }
            }
            Some(Err(err)) => {
                terminal.set_if_empty(PackBridgeTerminal::StreamError(err));
                stream.cancel_and_join().await;
                return;
            }
            None => {
                terminal.set_if_empty(PackBridgeTerminal::CleanEof);
                stream.cancel_and_join().await;
                return;
            }
        }
    }
}

impl PackBridge {
    /// Spawn a bounded 64×16 KiB bridge over any async reported byte stream
    /// (`OX-49`).
    pub fn spawn<S>(stream: S) -> Self
    where
        S: Stream<Item = Result<Bytes, PackStreamError>> + Send + Unpin + 'static,
    {
        let (tx, rx) = mpsc::channel(PACK_BRIDGE_CAPACITY);
        let cancel = CancellationToken::new();
        let terminal = Arc::new(TerminalSlot::default());

        let pump_handle = tokio::spawn(pump_generic_stream(
            stream,
            tx,
            cancel.clone(),
            Arc::clone(&terminal),
        ));

        Self {
            iter: BoundedPackIterator {
                rx,
                cancel: cancel.clone(),
                terminal: Arc::clone(&terminal),
                exhausted: false,
            },
            control: PackBridgeControl {
                cancel,
                terminal,
                pump_handle: Some(pump_handle),
            },
        }
    }

    /// Spawn a bounded 64×16 KiB bridge specifically over a Q6a
    /// [`ReportedPackStream`], ensuring early close/error cancels and joins
    /// the underlying `OX-33` producer/encoder coordinator task cleanly.
    pub fn from_reported_stream(stream: ReportedPackStream) -> Self {
        let (tx, rx) = mpsc::channel(PACK_BRIDGE_CAPACITY);
        let cancel = CancellationToken::new();
        let terminal = Arc::new(TerminalSlot::default());

        let pump_handle = tokio::spawn(pump_reported_stream(
            stream,
            tx,
            cancel.clone(),
            Arc::clone(&terminal),
        ));

        Self {
            iter: BoundedPackIterator {
                rx,
                cancel: cancel.clone(),
                terminal: Arc::clone(&terminal),
                exhausted: false,
            },
            control: PackBridgeControl {
                cancel,
                terminal,
                pump_handle: Some(pump_handle),
            },
        }
    }

    /// Consume the synchronous [`BoundedPackIterator`] strictly inside
    /// `tokio::task::spawn_blocking` so Tokio async workers are never blocked
    /// (`OX-49` AC-7), then join the pump task and return both the consumer's
    /// return value and the explicit [`PackBridgeTerminal`] status.
    pub async fn consume_in_blocking<F, R>(
        self,
        consumer: F,
    ) -> Result<(R, PackBridgeTerminal), tokio::task::JoinError>
    where
        F: FnOnce(BoundedPackIterator) -> R + Send + 'static,
        R: Send + 'static,
    {
        let Self { iter, control } = self;
        let blocking_res = tokio::task::spawn_blocking(move || consumer(iter)).await;
        let terminal = control.finish().await;
        blocking_res.map(|value| (value, terminal))
    }
}

#[cfg(test)]
mod tests {
    use std::{
        pin::Pin,
        sync::{
            Arc,
            atomic::{AtomicBool, AtomicUsize, Ordering},
        },
        task::{Context, Poll},
        time::Duration,
    };

    use bytes::Bytes;
    use futures::Stream;
    use tokio::sync::mpsc;
    use tokio_util::sync::CancellationToken;

    use super::*;

    struct CountingStream {
        total_chunks: usize,
        chunk_size: usize,
        emitted: usize,
        produced_counter: Arc<AtomicUsize>,
        dropped_flag: Arc<AtomicBool>,
        inject_error_at: Option<usize>,
    }

    impl Stream for CountingStream {
        type Item = Result<Bytes, PackStreamError>;

        fn poll_next(mut self: Pin<&mut Self>, _cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
            if let Some(err_at) = self.inject_error_at
                && self.emitted == err_at
            {
                self.emitted += 1;
                return Poll::Ready(Some(Err(PackStreamError::Storage(
                    "injected mid-stream storage fault".to_owned(),
                ))));
            }
            if self.emitted >= self.total_chunks {
                return Poll::Ready(None);
            }
            let idx = self.emitted;
            self.emitted += 1;
            self.produced_counter.fetch_add(1, Ordering::SeqCst);
            let byte = (idx % 251) as u8;
            Poll::Ready(Some(Ok(Bytes::from(vec![byte; self.chunk_size]))))
        }
    }

    impl Drop for CountingStream {
        fn drop(&mut self) {
            self.dropped_flag.store(true, Ordering::SeqCst);
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn bounded_iterator_backpressures_and_marks_terminal_error() {
        // Part 1 (AC-1..AC-4, AC-6, AC-7):
        // Upstream yields 200 chunks of 48 KiB each (600×16 KiB bridged slices).
        // While consumer is stalled inside `spawn_blocking`, producer is backpressured
        // by the 64-chunk bounded channel and Tokio async workers stay responsive.
        let produced = Arc::new(AtomicUsize::new(0));
        let dropped = Arc::new(AtomicBool::new(false));
        let stream = CountingStream {
            total_chunks: 200,
            chunk_size: 48 * 1024,
            emitted: 0,
            produced_counter: Arc::clone(&produced),
            dropped_flag: Arc::clone(&dropped),
            inject_error_at: None,
        };
        let bridge = PackBridge::spawn(stream);

        let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
        let consumer_handle = tokio::spawn(async move {
            bridge
                .consume_in_blocking(move |iter| {
                    // Stall before reading any chunk to prove channel backpressure.
                    let _ = release_rx.recv();
                    let mut count = 0usize;
                    let mut total_bytes = 0usize;
                    let mut max_chunk = 0usize;
                    for chunk in iter {
                        count += 1;
                        total_bytes += chunk.len();
                        max_chunk = max_chunk.max(chunk.len());
                    }
                    (count, total_bytes, max_chunk)
                })
                .await
                .expect("spawn_blocking consumer join")
        });

        // Allow pump to fill the 64-slot channel and block on backpressure.
        tokio::time::sleep(Duration::from_millis(80)).await;
        let produced_while_stalled = produced.load(Ordering::SeqCst);
        // Each 48 KiB upstream chunk produces 3×16 KiB slices; 64 slots hold at most
        // ceil(64/3) = 22 upstream chunks (+1 currently awaiting send).
        assert!(
            produced_while_stalled <= (PACK_BRIDGE_CAPACITY / 3) + 3,
            "producer must be backpressured when consumer stalls; produced={produced_while_stalled}"
        );
        assert!(
            produced_while_stalled < 200,
            "bridge must never accumulate the full 200-chunk pack while stalled"
        );

        // AC-7: Async runtime stays responsive while blocking consumer is stalled.
        let async_ticks = tokio::spawn(async {
            let mut ticks = 0usize;
            for _ in 0..5 {
                tokio::task::yield_now().await;
                ticks += 1;
            }
            ticks
        })
        .await
        .expect("async worker responsive");
        assert_eq!(async_ticks, 5);

        // Release consumer and verify clean EOF, exact byte total, and <=16 KiB slices.
        release_tx.send(()).unwrap();
        let ((chunk_count, total_bytes, max_chunk), terminal) =
            consumer_handle.await.expect("consumer task");
        assert_eq!(terminal, PackBridgeTerminal::CleanEof);
        assert_eq!(chunk_count, 600);
        assert_eq!(total_bytes, 200 * 48 * 1024);
        assert!(
            max_chunk <= PACK_BRIDGE_MAX_CHUNK_BYTES,
            "every enqueued chunk must be <= 16 KiB, saw {max_chunk}"
        );
        assert!(dropped.load(Ordering::SeqCst));

        // Part 2 (AC-5): Reported Err is preserved as explicit StreamError, NEVER CleanEof.
        let err_produced = Arc::new(AtomicUsize::new(0));
        let err_dropped = Arc::new(AtomicBool::new(false));
        let err_stream = CountingStream {
            total_chunks: 10,
            chunk_size: 4096,
            emitted: 0,
            produced_counter: Arc::clone(&err_produced),
            dropped_flag: Arc::clone(&err_dropped),
            inject_error_at: Some(3),
        };
        let err_bridge = PackBridge::spawn(err_stream);
        let ((received_before_err, iter_terminal), bridge_terminal) = err_bridge
            .consume_in_blocking(|mut iter| {
                let mut seen = 0usize;
                for chunk in &mut iter {
                    assert_eq!(chunk.len(), 4096);
                    seen += 1;
                }
                (seen, iter.terminal_result())
            })
            .await
            .expect("error consumer join");
        assert_eq!(received_before_err, 3);
        let expected_err = PackBridgeTerminal::StreamError(PackStreamError::Storage(
            "injected mid-stream storage fault".to_owned(),
        ));
        assert_eq!(bridge_terminal, expected_err);
        assert_eq!(iter_terminal, Some(expected_err));
        assert!(err_dropped.load(Ordering::SeqCst));

        // Part 3 (AC-8): Closing/dropping bridge drops upstream ReportedPackStream and triggers
        // OX-33 cancellation + bounded coordinator join.
        let (tx, rx) = mpsc::channel::<Result<Bytes, PackStreamError>>(4);
        let ox33_cancel = CancellationToken::new();
        let child_cancelled = Arc::new(AtomicBool::new(false));
        let child_flag = Arc::clone(&child_cancelled);
        let child_token = ox33_cancel.clone();
        let coordinator = tokio::spawn(async move {
            let mut n = 0usize;
            loop {
                tokio::select! {
                    biased;
                    _ = child_token.cancelled() => {
                        child_flag.store(true, Ordering::SeqCst);
                        return;
                    }
                    res = tx.send(Ok(Bytes::from(vec![0x5a; 1024]))) => {
                        if res.is_err() {
                            child_flag.store(true, Ordering::SeqCst);
                            return;
                        }
                        n += 1;
                        if n > 10_000 {
                            return;
                        }
                    }
                }
            }
        });
        let reported = ReportedPackStream::new(rx, ox33_cancel, Some(coordinator));
        let cancel_bridge = PackBridge::from_reported_stream(reported);
        let PackBridge { mut iter, control } = cancel_bridge;

        let got_one = tokio::task::spawn_blocking(move || {
            let first = iter.next();
            iter.close();
            drop(iter);
            first.is_some()
        })
        .await
        .unwrap();
        assert!(got_one);

        let closed_terminal = control
            .cancel_and_join(Duration::from_secs(2))
            .await
            .expect("pump and OX-33 coordinator must join within bound");
        assert_eq!(closed_terminal, PackBridgeTerminal::ClosedEarly);
        assert!(
            child_cancelled.load(Ordering::SeqCst),
            "closing bridge must drop upstream ReportedPackStream and cancel OX-33 child task"
        );
    }
}
