//! Request-local admission, after path authorization and before storage I/O.
//! Lease control stays outside the read queues, even at saturation.

use std::{
    cell::RefCell,
    pin::Pin,
    sync::Arc,
    task::{Context, Poll},
    time::Instant,
};

use axum::{body::Body, extract::Request, middleware::Next};
use http_body::{Body as _, Frame, SizeHint};

use super::*;
use crate::{
    ceres::snapshot::{
        metrics::{self, RequestMetrics},
        scheduler::{Admission, MAX_BATCH_BYTES, Scheduler, WorkClass},
    },
    config::reload::ConfigHandle,
};

pub(super) const MIB: usize = 1024 * 1024;

struct Work {
    scheduler: Arc<Scheduler>,
    hydrate: bool,
    permit: RefCell<Option<Admission>>,
}

tokio::task_local! {
    static WORK: Work;
}

pub(super) async fn schedule(
    State((config, scheduler)): State<(ConfigHandle, Arc<Scheduler>)>,
    req: Request,
    next: Next,
) -> Response {
    if req.uri().path().ends_with("/capabilities") || req.uri().path().contains("/leases/") {
        return next.run(req).await;
    }
    let enabled = config.snapshot().is_ok_and(|c| c.mst2.scheduling_enabled);
    if !enabled && !tracing::enabled!(tracing::Level::DEBUG) {
        return next.run(req).await;
    }
    let started = Instant::now();
    let metrics = Arc::new(RequestMetrics::default());
    let route = req
        .extensions()
        .get::<axum::extract::MatchedPath>()
        .cloned();
    let hydrate = req
        .headers()
        .get("x-mega-work-class")
        .is_some_and(|v| v == "full-hydrate");
    let (response, permit) = metrics::CURRENT
        .scope(metrics.clone(), async {
            if !enabled {
                return (next.run(req).await, None);
            }
            WORK.scope(
                Work {
                    scheduler,
                    hydrate,
                    permit: RefCell::default(),
                },
                async {
                    let response = next.run(req).await;
                    (response, WORK.with(|w| w.permit.take()))
                },
            )
            .await
        })
        .await;
    let id = current_request_id();
    let status = response.status();
    response.map(|body| {
        Body::new(MeasuredBody {
            body,
            permit,
            started,
            metrics,
            id,
            status,
            bytes: 0,
            failed: false,
            finished: false,
            route,
        })
    })
}

pub(super) async fn metadata(items: usize) -> Result<(), SnapshotError> {
    admit(WorkClass::MetadataDemand, items, 16 * MIB).await
}

pub(super) async fn content(items: usize, bytes: usize) -> Result<(), SnapshotError> {
    admit(WorkClass::ContentDemand, items, bytes).await
}

async fn admit(default: WorkClass, items: usize, bytes: usize) -> Result<(), SnapshotError> {
    let Ok((scheduler, class)) = WORK.try_with(|w| {
        (
            w.scheduler.clone(),
            if w.hydrate {
                WorkClass::FullHydrate
            } else {
                default
            },
        )
    }) else {
        return Ok(());
    };
    let queued = Instant::now();
    let permit = scheduler.admit(class, items.max(1), bytes).await;
    metrics::record_queue(queued.elapsed());
    let permit = permit?;
    WORK.with(|w| w.permit.replace(Some(permit)));
    Ok(())
}

pub(super) fn current() -> Option<Arc<Scheduler>> {
    WORK.try_with(|w| w.scheduler.clone()).ok()
}

/// Warm only the fixed ancestor metadata routes in the database page cache.
/// Never invoke the legacy recursive projector (it may read missing blobs).
/// Acquire before spawning and cap each speculative task to one route batch.
pub(super) async fn prefetch_ancestors(
    state: &MonoApiServiceState,
    ctx: &crate::ceres::snapshot::runtime::SnapshotContext,
    path: &str,
) {
    use crate::jupiter::storage::native_snapshot_session::MetadataRouteRequest;

    let Some(scheduler) = current() else {
        return;
    };
    if !state.storage.config().mst2.publication_enabled || path == "/" {
        return;
    }
    let Ok(permit) = scheduler
        .admit(WorkClass::Prefetch, 64, MAX_BATCH_BYTES)
        .await
    else {
        return;
    };
    let Ok(ancestors) = crate::ceres::snapshot::scheduler::ancestors(path) else {
        return;
    };
    let paths: Vec<String> = ancestors
        .into_iter()
        .rev()
        .take(64)
        .map(str::to_owned)
        .collect();
    let Ok(access) = request_access() else { return };
    let Ok(targets) = auth::checked_targets(&access, state, &ctx.built.descriptor.scope, &paths)
    else {
        return;
    };
    let state = state.clone();
    let ctx = ctx.clone();
    tokio::spawn(async move {
        let _permit = permit;
        let work = async {
            revalidate_access(&state, &ctx, &access).await?;
            access.authorize_snapshot_reader(&state, &targets)?;
            let config = state.storage.config();
            if config.mst2.scheduling_enabled && config.mst2.publication_enabled {
                let requests: Vec<_> = paths
                    .iter()
                    .map(|path| MetadataRouteRequest {
                        directory_path: path,
                        route: &[],
                        expected_digest: None,
                    })
                    .collect();
                state
                    .storage
                    .snapshot_metadata_routes(&ctx, &requests)
                    .await?;
            }
            Ok::<_, SnapshotError>(())
        };
        let _ = tokio::time::timeout(std::time::Duration::from_secs(2), work).await;
    });
}

struct MeasuredBody {
    body: Body,
    permit: Option<Admission>,
    started: Instant,
    metrics: Arc<RequestMetrics>,
    id: String,
    status: StatusCode,
    bytes: u64,
    failed: bool,
    finished: bool,
    route: Option<axum::extract::MatchedPath>,
}

struct TransportBytes {
    bytes: Bytes,
    _credit: Arc<tokio::sync::OwnedSemaphorePermit>,
}

impl AsRef<[u8]> for TransportBytes {
    fn as_ref(&self) -> &[u8] {
        &self.bytes
    }
}

impl http_body::Body for MeasuredBody {
    type Data = Bytes;
    type Error = axum::Error;

    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, Self::Error>>> {
        let metrics = self.metrics.clone();
        let poll = metrics::CURRENT.sync_scope(metrics, || Pin::new(&mut self.body).poll_frame(cx));
        match poll {
            Poll::Ready(Some(Ok(frame))) => Poll::Ready(Some(Ok(frame.map_data(|bytes| {
                self.bytes += bytes.len() as u64;
                if let Some(permit) = &self.permit {
                    Bytes::from_owner(TransportBytes {
                        bytes,
                        _credit: permit.transport.clone(),
                    })
                } else {
                    bytes
                }
            })))),
            Poll::Ready(Some(Err(error))) => {
                self.failed = true;
                Poll::Ready(Some(Err(error)))
            }
            Poll::Ready(None) => {
                self.finished = true;
                Poll::Ready(None)
            }
            Poll::Pending => Poll::Pending,
        }
    }

    fn is_end_stream(&self) -> bool {
        self.body.is_end_stream()
    }
    fn size_hint(&self) -> SizeHint {
        self.body.size_hint()
    }
}

impl Drop for MeasuredBody {
    fn drop(&mut self) {
        let times = self.metrics.timings(self.started.elapsed());
        tracing::debug!(
            request_id = %self.id,
            status = self.status.as_u16(),
            route = self.route.as_ref().map_or("unknown", |path| path.as_str()),
            class = ?self.permit.as_ref().map(|p| p.class),
            cancelled = !self.finished && !self.body.is_end_stream() && !self.failed,
            failed = self.failed || !self.status.is_success(),
            bytes_transferred = self.bytes,
            queue_ms = times.queue_ms, rpc_ms = times.rpc_ms,
            verify_ms = times.verify_ms, compress_ms = times.compress_ms,
            server_rebuild_bytes = times.server_rebuild_bytes,
            "MST/2 read"
        );
    }
}

#[cfg(test)]
mod tests {
    use axum::body::to_bytes;
    use tower::ServiceExt;

    use super::*;
    use crate::ceres::snapshot::frame_stream::{Encoding, FrameStream};

    async fn wire(body: Bytes) -> Result<Response, SnapshotError> {
        content(1, MIB).await?;
        let encoding = Encoding::parse(std::str::from_utf8(&body).unwrap())?;
        let mut stream = FrameStream::new(1, encoding);
        let data = vec![42; 8192];
        let mut frames = stream.object(vec![(Sha256::digest(&data).into(), data)])?;
        frames.extend(stream.end(1, 1, 8192, Sha256::digest(&body).into()));
        treeframe_response("fixed", &body, frames)
    }

    #[tokio::test]
    async fn hydration_transport_holds_credit_after_body_completion() {
        use futures::FutureExt;
        let mut config =
            crate::config::testing::isolated_config(std::env::temp_dir().join("mst2-transport"));
        config.mst2.scheduling_enabled = true;
        let scheduler = Arc::new(Scheduler::new(&config.mst2));
        let router = Router::new().route("/objects", post(wire)).layer(
            axum::middleware::from_fn_with_state(
                (ConfigHandle::new(config), scheduler.clone()),
                schedule,
            ),
        );
        let response = router
            .oneshot(
                axum::http::Request::post("/objects")
                    .header("x-mega-work-class", "full-hydrate")
                    .body(Body::from("identity"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert!(
            scheduler
                .admit(WorkClass::FullHydrate, 1, 1)
                .now_or_never()
                .is_none()
        );
        assert!(
            scheduler
                .admit(WorkClass::ContentDemand, 1, 1)
                .now_or_never()
                .unwrap()
                .is_ok()
        );
        let bytes = to_bytes(response.into_body(), MIB).await.unwrap();
        assert!(
            scheduler
                .admit(WorkClass::FullHydrate, 1, 1)
                .now_or_never()
                .unwrap()
                .is_ok()
        );
        assert!(
            scheduler
                .admit(WorkClass::FullHydrate, 1, 192 * MIB)
                .now_or_never()
                .is_none()
        );
        drop(bytes);
        assert!(
            scheduler
                .admit(WorkClass::FullHydrate, 1, 192 * MIB)
                .now_or_never()
                .unwrap()
                .is_ok()
        );
    }

    #[tokio::test]
    async fn scheduling_off_preserves_protocol_output() {
        let mut config =
            crate::config::testing::isolated_config(std::env::temp_dir().join("mst2-wire"));
        let handle = ConfigHandle::new(config.clone());
        let scheduler = Arc::new(Scheduler::new(&config.mst2));
        let router = Router::new().route("/objects", post(wire)).layer(
            axum::middleware::from_fn_with_state((handle.clone(), scheduler), schedule),
        );
        for encoding in ["identity", "zstd", "invalid"] {
            let mut baseline = None;
            for (enabled, hydrate) in [(false, false), (true, false), (true, true), (false, true)] {
                config.mst2.scheduling_enabled = enabled;
                handle.reload(config.clone()).unwrap();
                let mut request = axum::http::Request::post("/objects");
                if hydrate {
                    request = request.header("x-mega-work-class", "full-hydrate");
                }
                let response = REQUEST_ID
                    .scope(
                        "fixed-id".into(),
                        router
                            .clone()
                            .oneshot(request.body(Body::from(encoding)).unwrap()),
                    )
                    .await
                    .unwrap();
                let (parts, body) = response.into_parts();
                let bytes = to_bytes(body, MIB).await.unwrap();
                if encoding == "invalid" {
                    assert_eq!(parts.status, StatusCode::BAD_REQUEST);
                    let error: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
                    assert_eq!(error["error"]["code"], "SCOPE_INVALID");
                    assert_eq!(error["error"]["request_id"], "fixed-id");
                } else {
                    assert_eq!(parts.status, StatusCode::OK);
                    assert_eq!(
                        mst2_codec::treeframe::parse_stream(&bytes).unwrap().len(),
                        2
                    );
                }
                let actual = (parts.status, parts.headers, bytes);
                assert_eq!(baseline.get_or_insert_with(|| actual.clone()), &actual);
            }
        }
    }
}
