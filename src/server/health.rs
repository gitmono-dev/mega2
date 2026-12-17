//! Anonymous probes at the HTTP root, outside the per-API authorization policy.

use std::time::Duration;

use axum::{Json, extract::State, http::StatusCode};
use serde::Serialize;
use tokio::time::timeout;

use crate::api::MonoApiServiceState;

#[derive(Serialize)]
pub(super) struct Probe {
    status: &'static str,
}

pub(super) async fn live() -> Json<Probe> {
    Json(Probe { status: "alive" })
}

pub(super) async fn ready(State(state): State<MonoApiServiceState>) -> (StatusCode, Json<Probe>) {
    let db = &state.storage.mono_storage().base.connection;
    match timeout(Duration::from_secs(2), db.ping()).await {
        Ok(Ok(())) => (StatusCode::OK, Json(Probe { status: "ready" })),
        _ => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(Probe {
                status: "unavailable",
            }),
        ),
    }
}

#[cfg(test)]
mod tests {
    use std::time::Instant;

    use axum::{
        Router,
        body::{Body, to_bytes},
        http::Request,
    };
    use tower::ServiceExt;

    use super::*;
    use crate::{config::PushPolicy, server::http_server::tests::probe_app};

    async fn probe(app: &Router, path: &str, code: StatusCode, status: &str) {
        let response = app
            .clone()
            .oneshot(Request::get(path).body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(response.status(), code);
        assert_eq!(response.headers()["content-type"], "application/json");
        let body = to_bytes(response.into_body(), 128).await.unwrap();
        assert_eq!(body, format!(r#"{{"status":"{status}"}}"#));
    }

    #[tokio::test]
    async fn k8s_readiness_health_probes_ok() {
        for policy in [PushPolicy::Trunk, PushPolicy::Review] {
            let (_dir, router, storage, redis) = probe_app(policy).await;
            probe(&router, "/healthz", StatusCode::OK, "alive").await;
            probe(&router, "/readyz", StatusCode::OK, "ready").await;

            let db = &storage.mono_storage().base.connection;
            let pool = db.get_postgres_connection_pool();
            let mut held = Vec::new();
            for _ in 0..pool.options().get_max_connections() {
                held.push(pool.acquire().await.unwrap());
            }
            timeout(
                Duration::from_secs(1),
                probe(&router, "/healthz", StatusCode::OK, "alive"),
            )
            .await
            .expect("liveness must not wait on the database");
            let started = Instant::now();
            timeout(
                Duration::from_secs(3),
                probe(
                    &router,
                    "/readyz",
                    StatusCode::SERVICE_UNAVAILABLE,
                    "unavailable",
                ),
            )
            .await
            .expect("readiness must bound pool acquisition");
            assert!(started.elapsed() >= Duration::from_secs(2));
            drop(held);
            probe(&router, "/readyz", StatusCode::OK, "ready").await;
            pool.close().await;
            probe(
                &router,
                "/readyz",
                StatusCode::SERVICE_UNAVAILABLE,
                "unavailable",
            )
            .await;
            probe(&router, "/healthz", StatusCode::OK, "alive").await;
            assert_eq!(
                redis.accept().unwrap_err().kind(),
                std::io::ErrorKind::WouldBlock
            );
        }
    }
}
