//! Outbound GitHub sync worker transport/orchestration helpers
//! (`plan-20260920` `OX-72`, `OX-73`, `OX-74`, `OX-01`, `OX-235`, `OX-44`,
//! `OX-25`, `OX-47`, `OX-26`).

use crate::ceres::{
    github_sync::{
        pack_bridge::PackBridge,
        send_pack::{ReceivePack, ReceivePackBridgeError, WriteStats},
    },
    pack::ReportedPackStream,
};

/// Send a bridged reported pack over `receive` and read the remote
/// `report-status` ONLY if pack streaming completed with clean EOF (`OX-72`).
///
/// Any `PackStreamError` or transport failure aborts `receive` before
/// `read_report`, never commits a GitHub success result, and returns the exact
/// `PackStreamError` without generalization.
pub async fn send_reported_pack(
    receive: &mut ReceivePack,
    new_oid: &str,
    bridge: PackBridge,
) -> Result<WriteStats, ReceivePackBridgeError> {
    let stats = receive.write_bridged_pack(new_oid, bridge).await?;
    receive.read_report(!stats.missing_sideband).await?;
    Ok(stats)
}

/// Convenience wrapper bridging a Q6a [`ReportedPackStream`] via `OX-49`
/// [`PackBridge::from_reported_stream`] and executing [`send_reported_pack`]
/// (`OX-72`).
pub async fn send_reported_stream(
    receive: &mut ReceivePack,
    new_oid: &str,
    stream: ReportedPackStream,
) -> Result<WriteStats, ReceivePackBridgeError> {
    let bridge = PackBridge::from_reported_stream(stream);
    send_reported_pack(receive, new_oid, bridge).await
}
