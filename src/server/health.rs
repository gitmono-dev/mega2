//! Anonymous probes at the HTTP root, outside the per-API authorization policy.

use std::time::Duration;

use axum::{Json, extract::State, http::StatusCode};
use serde::Serialize;
use tokio::time::timeout;
use tokio_util::sync::CancellationToken;

use crate::{api::MonoApiServiceState, jupiter::utils::id_generator};

#[derive(Serialize)]
pub(super) struct Probe {
    status: &'static str,
}

fn healthy() -> bool {
    id_generator::active().map_or(cfg!(test), |lease| lease.healthy())
}

fn unavailable() -> (StatusCode, Json<Probe>) {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        Json(Probe {
            status: "unavailable",
        }),
    )
}

pub(super) async fn live() -> (StatusCode, Json<Probe>) {
    if !healthy() {
        return unavailable();
    }
    (StatusCode::OK, Json(Probe { status: "alive" }))
}

pub(super) fn readiness(
    shutdown: CancellationToken,
) -> axum::routing::MethodRouter<MonoApiServiceState> {
    axum::routing::get(move |state| ready(state, shutdown))
}

async fn ready(
    State(state): State<MonoApiServiceState>,
    shutdown: CancellationToken,
) -> (StatusCode, Json<Probe>) {
    if !healthy() {
        return unavailable();
    }
    let db = &state.storage.mono_storage().base.connection;
    let result = tokio::select! {
        biased;
        _ = shutdown.cancelled() => return (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(Probe { status: "draining" }),
        ),
        result = timeout(Duration::from_secs(2), db.ping()) => result,
    };
    match result {
        Ok(Ok(())) if healthy() => (StatusCode::OK, Json(Probe { status: "ready" })),
        _ => unavailable(),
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

    async fn assert_lease_loss(path: &str) {
        const CHILD: &str = "MEGA2_TEST_PROBE_LEASE";
        if std::env::var(CHILD).as_deref() != Ok(path) {
            let output = tokio::process::Command::new(std::env::current_exe().unwrap())
                .args([std::thread::current().name().unwrap(), "--exact"])
                .env(CHILD, path)
                .output()
                .await
                .unwrap();
            let stdout = String::from_utf8_lossy(&output.stdout);
            assert!(
                output.status.success() && stdout.contains("1 passed;"),
                "{stdout}"
            );
            return;
        }
        let (_server, lease) = crate::jupiter::redis::snowflake_worker::tests::probe_worker().await;
        let (_dir, router, _storage, _redis) = probe_app(PushPolicy::Trunk).await;
        probe(
            &router,
            path,
            StatusCode::OK,
            if path == "/readyz" { "ready" } else { "alive" },
        )
        .await;
        lease.poison();
        probe(
            &router,
            path,
            StatusCode::SERVICE_UNAVAILABLE,
            "unavailable",
        )
        .await;
    }

    #[tokio::test]
    async fn k8s_readiness_lease_loss_readyz_503() {
        assert_lease_loss("/readyz").await;
    }

    #[tokio::test]
    async fn k8s_readiness_lease_loss_healthz_503() {
        assert_lease_loss("/healthz").await;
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

    #[tokio::test]
    async fn k8s_readiness_readyz_draining_503() {
        use crate::server::http_server::{begin_drain, tests::probe_app_with_shutdown};

        let token = CancellationToken::new();
        let (_dir, router, storage, _redis) =
            probe_app_with_shutdown(PushPolicy::Trunk, token.clone()).await;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let stop = CancellationToken::new();
        let start = stop.clone();
        let server = tokio::spawn(async move {
            let serve = axum::serve(listener, router).into_future();
            tokio::pin!(serve);
            tokio::select! {
                result = serve.as_mut() => panic!("server stopped early: {result:?}"),
                _ = start.cancelled() => {}
            }
            assert!(
                begin_drain(serve.as_mut(), &token, Duration::from_secs(2))
                    .await
                    .is_none()
            );
        });
        let client = reqwest::Client::builder()
            .no_proxy()
            .pool_max_idle_per_host(0)
            .timeout(Duration::from_secs(1))
            .build()
            .unwrap();
        let ready = format!("http://{addr}/readyz");
        assert_eq!(
            client.get(&ready).send().await.unwrap().status(),
            StatusCode::OK
        );

        let db = &storage.mono_storage().base.connection;
        let pool = db.get_postgres_connection_pool();
        let mut held = Vec::new();
        for _ in 0..pool.options().get_max_connections() {
            held.push(pool.acquire().await.unwrap());
        }
        let started = Instant::now();
        stop.cancel();
        for _ in 0..3 {
            let response = client.get(&ready).send().await.unwrap();
            assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
            assert_eq!(response.text().await.unwrap(), r#"{"status":"draining"}"#);
            tokio::time::sleep(Duration::from_millis(150)).await;
        }
        assert_eq!(
            client
                .get(format!("http://{addr}/healthz"))
                .send()
                .await
                .unwrap()
                .status(),
            StatusCode::OK
        );
        timeout(Duration::from_secs(3), server)
            .await
            .unwrap()
            .unwrap();
        assert!(started.elapsed() >= Duration::from_secs(2));
        assert!(tokio::net::TcpStream::connect(addr).await.is_err());
    }
}
