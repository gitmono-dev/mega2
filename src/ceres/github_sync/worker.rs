//! Outbound GitHub sync worker transport/orchestration helpers
//! (`plan-20260920` `OX-72`, `OX-73`, `OX-74`, `OX-01`, `OX-235`, `OX-44`,
//! `OX-25`, `OX-47`, `OX-26`).

use crate::{
    callisto::github_sync_cursor,
    ceres::{
        github_sync::{
            pack_bridge::PackBridge,
            send_pack::{ReceivePack, ReceivePackBridgeError, WriteStats},
        },
        pack::ReportedPackStream,
    },
    common::errors::MegaError,
    jupiter::storage::mono_storage::MonoStorage,
};

/// Input to pure Q2 `have` base selection (`OX-73`).
/// Intentionally omits unnegotiated client `have`s and queue-wide landed IDs
/// so they can never be mistaken for a proven remote base (`OX-73` AC-6).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HaveSelectionInput<'a> {
    pub cursor: Option<&'a github_sync_cursor::Model>,
    pub current_remote: &'a str,
    pub advertised_main_tip: &'a str,
    pub local_commit_exists: bool,
}

/// Outcome of Q2 `have` base selection (`OX-73`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HaveSelection {
    /// Proven incremental base (`have=[C]`).
    Incremental(String),
    /// Full pack (`have=[]`) with reason tag.
    Full(&'static str),
}

impl HaveSelection {
    pub fn into_have_list(self) -> Vec<String> {
        match self {
            Self::Incremental(oid) => vec![oid],
            Self::Full(_) => Vec::new(),
        }
    }
}

/// Pure Q2 preflight `have` base selection (`OX-73`, `github-sync.md` Q2).
///
/// Selects `have=[C]` if and only if:
/// 1. `cursor` exists with non-empty, non-zero `last_pushed = Some(C)` (AC-1).
/// 2. `cursor.remote == current_remote` (AC-2).
/// 3. `advertised_main_tip == C` (AC-4).
/// 4. `C` exists in local object storage (AC-3).
pub fn select_proven_have_base(input: &HaveSelectionInput<'_>) -> HaveSelection {
    let Some(cursor) = input.cursor else {
        return HaveSelection::Full("no_cursor");
    };
    let Some(last_pushed) = cursor.last_pushed.as_deref() else {
        return HaveSelection::Full("no_last_pushed");
    };
    if last_pushed.is_empty() || last_pushed.bytes().all(|b| b == b'0') {
        return HaveSelection::Full("zero_last_pushed");
    }
    if cursor.remote != input.current_remote {
        return HaveSelection::Full("remote_changed");
    }
    if input.advertised_main_tip != last_pushed {
        return HaveSelection::Full("advertisement_mismatch");
    }
    if !input.local_commit_exists {
        return HaveSelection::Full("local_commit_missing");
    }
    HaveSelection::Incremental(last_pushed.to_owned())
}

/// Resolve Q2 `have` base against real `MonoStorage` commit existence (`OX-73`).
pub async fn resolve_proven_have_base(
    mono: &MonoStorage,
    cursor: Option<&github_sync_cursor::Model>,
    current_remote: &str,
    advertised_main_tip: &str,
) -> Result<HaveSelection, MegaError> {
    let local_commit_exists = match cursor.and_then(|c| c.last_pushed.as_deref()) {
        Some(oid)
            if !oid.is_empty()
                && !oid.bytes().all(|b| b == b'0')
                && cursor.is_some_and(|c| c.remote == current_remote)
                && advertised_main_tip == oid =>
        {
            mono.get_commit_by_hash(oid).await?.is_some()
        }
        _ => false,
    };
    Ok(select_proven_have_base(&HaveSelectionInput {
        cursor,
        current_remote,
        advertised_main_tip,
        local_commit_exists,
    }))
}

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

#[cfg(test)]
mod tests {
    use chrono::Utc;

    use super::*;

    fn cursor_model(remote: &str, last_pushed: Option<&str>) -> github_sync_cursor::Model {
        github_sync_cursor::Model {
            binding_id: "bind-q2".to_owned(),
            path: "/org/app".to_owned(),
            remote: remote.to_owned(),
            last_pushed: last_pushed.map(str::to_owned),
            generation: 1,
            state: "idle".to_owned(),
            park_reason: None,
            config_identity: Some("cfg-1".to_owned()),
            in_flight_new_oid: None,
            in_flight_remote_old: None,
            in_flight_outbox_row_id: None,
            updated_at: Utc::now().fixed_offset(),
        }
    }

    #[test]
    fn have_selection_requires_proven_remote_base() {
        let oid_c = "a".repeat(40);
        let oid_other = "b".repeat(40);
        let oid_zero = "0".repeat(40);
        let remote_a = "acme/app";
        let remote_b = "acme/other";

        // AC-1: No cursor or `last_pushed = None` or all-zero -> `have=[]`.
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: None,
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            })
            .into_have_list(),
            Vec::<String>::new()
        );
        let cur_none = cursor_model(remote_a, None);
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_none),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            })
            .into_have_list(),
            Vec::<String>::new()
        );
        let cur_zero = cursor_model(remote_a, Some(&oid_zero));
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_zero),
                current_remote: remote_a,
                advertised_main_tip: &oid_zero,
                local_commit_exists: true,
            })
            .into_have_list(),
            Vec::<String>::new()
        );

        // AC-2: Remote changed relative to cursor -> `have=[]`.
        let cur_c = cursor_model(remote_a, Some(&oid_c));
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_b,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            }),
            HaveSelection::Full("remote_changed")
        );

        // AC-3: `last_pushed` missing from local object store -> `have=[]`.
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: false,
            }),
            HaveSelection::Full("local_commit_missing")
        );

        // AC-4: SSH advertisement does not equal `last_pushed` -> `have=[]`.
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_other,
                local_commit_exists: true,
            }),
            HaveSelection::Full("advertisement_mismatch")
        );
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_zero,
                local_commit_exists: true,
            }),
            HaveSelection::Full("advertisement_mismatch")
        );

        // AC-5 & AC-6: Proven `last_pushed == C` on same remote, matching advertisement,
        // and present in local storage -> `have=[C]` (and never any unnegotiated/queue-wide OID).
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            }),
            HaveSelection::Incremental(oid_c.clone())
        );
        assert_eq!(
            select_proven_have_base(&HaveSelectionInput {
                cursor: Some(&cur_c),
                current_remote: remote_a,
                advertised_main_tip: &oid_c,
                local_commit_exists: true,
            })
            .into_have_list(),
            vec![oid_c]
        );
    }
}
