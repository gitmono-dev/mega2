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
    jupiter::storage::{
        github_sync_cursor::{
            CompletedCursorCas, CursorCasPrecondition, CursorStorageError, GithubSyncCursorStorage,
            is_all_zero_oid,
        },
        mono_storage::MonoStorage,
    },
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

/// Input to the pre-send binding & remote-tip fence (`OX-74`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PreSendFenceInput {
    pub binding_id: String,
    pub expected_path: String,
    pub expected_remote: String,
    pub expected_config_identity: String,
    /// Generation observed at preflight; if the cursor's persisted generation
    /// changed before `write_pack`, the stale preflight authorization is
    /// refused (`OX-74` AC-6).
    pub preflight_generation: i64,
    /// Advertised `refs/heads/main` tip read from SSH receive-pack immediately
    /// prior to `write_pack`.
    pub advertised_main_tip: String,
    /// Optional CAS precondition for Q4 self-completion when GitHub already
    /// advertises `in_flight.new_oid`.
    pub cas_precondition: Option<CursorCasPrecondition>,
}

/// Decision returned by [`evaluate_pre_send_fence`] (`OX-74`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PreSendDecision {
    /// All binding identities (`path`, `remote`, `config_identity`),
    /// `generation`, and `advertised_main_tip == in_flight.remote_old` matched.
    AllowSend {
        cursor: github_sync_cursor::Model,
        remote_old: String,
        new_oid: String,
    },
    /// GitHub already advertises `in_flight.new_oid`; self-completed via
    /// `OX-36`/`OX-14` without sending receive-pack.
    SelfCompleted(CompletedCursorCas),
    /// Denied due to identity/config mismatch or remote divergence/third OID;
    /// binding was parked via `OX-36` `park_binding` and no command may be sent.
    Parked {
        cursor: github_sync_cursor::Model,
        reason: String,
    },
    /// Denied because preflight `generation` went stale before send (`OX-74` AC-6).
    StaleGeneration {
        expected_generation: i64,
        actual_generation: i64,
    },
}

/// Evaluate the pre-send binding identity, `generation`, and SSH advertisement
/// tip fence immediately before `write_pack` (`OX-74`).
///
/// - Refuses stale `preflight_generation` without reusing old permission (AC-6).
/// - Compares `path`, `remote`, and `config_identity` against persisted cursor
///   (AC-1, AC-2, AC-3).
/// - Requires `advertised_main_tip == in_flight.remote_old` immediately before
///   sending (AC-4).
/// - Treats any third remote OID (including GitHub-side merges) as divergence:
///   calls `OX-36` `park_binding` and forbids sending (AC-5, AC-7).
pub async fn evaluate_pre_send_fence(
    cursor_storage: &GithubSyncCursorStorage,
    input: &PreSendFenceInput,
) -> Result<PreSendDecision, CursorStorageError> {
    let cursor = cursor_storage
        .get_cursor(&input.binding_id)
        .await?
        .ok_or_else(|| CursorStorageError::PreconditionMismatch {
            binding_id: input.binding_id.clone(),
            reason: "cursor row not found for pre-send fence".to_owned(),
        })?;

    // AC-6: refuse if preflight generation changed before send.
    if cursor.generation != input.preflight_generation {
        return Ok(PreSendDecision::StaleGeneration {
            expected_generation: input.preflight_generation,
            actual_generation: cursor.generation,
        });
    }

    // AC-1, AC-2, AC-3: compare binding path, remote, and config identity.
    if cursor.path != input.expected_path
        || cursor.remote != input.expected_remote
        || cursor.config_identity.as_deref() != Some(input.expected_config_identity.as_str())
    {
        let reason = format!(
            "pre-send binding identity mismatch: cursor (path='{}', remote='{}', cfg={:?}) != \
             expected (path='{}', remote='{}', cfg='{}')",
            cursor.path,
            cursor.remote,
            cursor.config_identity,
            input.expected_path,
            input.expected_remote,
            input.expected_config_identity,
        );
        let parked = cursor_storage
            .park_binding(&input.binding_id, cursor.generation, &reason)
            .await?;
        return Ok(PreSendDecision::Parked {
            cursor: parked,
            reason,
        });
    }

    // AC-4: require active durable `in_flight` intent.
    let (Some(in_flight_new), Some(in_flight_old)) = (
        cursor.in_flight_new_oid.clone(),
        cursor.in_flight_remote_old.clone(),
    ) else {
        let reason = "pre-send fence missing durable in_flight intent".to_owned();
        let parked = cursor_storage
            .park_binding(&input.binding_id, cursor.generation, &reason)
            .await?;
        return Ok(PreSendDecision::Parked {
            cursor: parked,
            reason,
        });
    };

    let adv_is_zero =
        input.advertised_main_tip.is_empty() || is_all_zero_oid(&input.advertised_main_tip);
    let old_is_zero = is_all_zero_oid(&in_flight_old);

    if (adv_is_zero && old_is_zero) || input.advertised_main_tip == in_flight_old {
        return Ok(PreSendDecision::AllowSend {
            cursor,
            remote_old: in_flight_old,
            new_oid: in_flight_new,
        });
    }

    // Q4 crash-after-accept: advertised tip already matches `in_flight.new_oid`.
    if !is_all_zero_oid(&in_flight_new) && input.advertised_main_tip == in_flight_new {
        if let Some(pre) = input.cas_precondition.as_ref() {
            let done = cursor_storage
                .self_complete_in_flight(pre, &in_flight_new)
                .await?;
            return Ok(PreSendDecision::SelfCompleted(done));
        }
    }

    // AC-5 & AC-7: third remote OID (including GitHub-side merges) or tip mismatch
    // parks via OX-36 and forbids sending any receive-pack command.
    let reason = format!(
        "pre-send remote tip divergence: advertised '{}' != in_flight.remote_old '{}'",
        input.advertised_main_tip, in_flight_old
    );
    let parked = cursor_storage
        .park_binding(&input.binding_id, cursor.generation, &reason)
        .await?;
    Ok(PreSendDecision::Parked {
        cursor: parked,
        reason,
    })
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

    #[tokio::test]
    async fn pre_send_fence_parks_without_command() {
        use crate::jupiter::{
            storage::github_sync_cursor::{PrepareIntentRequest, SyncIntentKey},
            tests::test_storage,
        };

        let temp = tempfile::TempDir::new().expect("temp dir");
        let storage = test_storage(temp.path()).await;
        let cursor_storage = GithubSyncCursorStorage::new(storage.mono_storage().base.clone());

        let old_oid = "1".repeat(40);
        let new_oid = "2".repeat(40);
        let third_oid = "9".repeat(40);

        let prepare_case = |binding_id: &str| {
            let cs = cursor_storage.clone();
            let old_oid = old_oid.clone();
            let new_oid = new_oid.clone();
            let binding_id = binding_id.to_owned();
            async move {
                cs.prepare_in_flight_intent(&PrepareIntentRequest {
                    key: SyncIntentKey {
                        binding_id: binding_id.clone(),
                        remote: format!("acme/{binding_id}"),
                        local_oid: new_oid,
                        remote_old: old_oid,
                    },
                    path: format!("/org/{binding_id}"),
                    config_identity: Some("cfg-digest-ok".to_owned()),
                    outbox_row_id: Some(1),
                })
                .await
                .expect("prepare intent")
            }
        };

        // Happy path: all identities + generation + advertised == in_flight.remote_old -> AllowSend.
        let prep_ok = prepare_case("ok").await;
        let allowed = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "ok".into(),
                expected_path: "/org/ok".into(),
                expected_remote: "acme/ok".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_ok.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .expect("allow send");
        assert!(matches!(allowed, PreSendDecision::AllowSend { .. }));

        // AC-1: Path identity mismatch -> park via OX-36 and forbid send.
        let prep_path = prepare_case("bad-path").await;
        let res_path = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-path".into(),
                expected_path: "/org/changed-path".into(),
                expected_remote: "acme/bad-path".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_path.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_path, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-path")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-2: Remote identity mismatch -> park via OX-36 and forbid send.
        let prep_rem = prepare_case("bad-remote").await;
        let res_rem = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-remote".into(),
                expected_path: "/org/bad-remote".into(),
                expected_remote: "acme/other-remote".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_rem.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_rem, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-remote")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-3: Config identity mismatch -> park via OX-36 and forbid send.
        let prep_cfg = prepare_case("bad-cfg").await;
        let res_cfg = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-cfg".into(),
                expected_path: "/org/bad-cfg".into(),
                expected_remote: "acme/bad-cfg".into(),
                expected_config_identity: "cfg-digest-changed".into(),
                preflight_generation: prep_cfg.cursor.generation,
                advertised_main_tip: old_oid.clone(),
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_cfg, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-cfg")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-4 & AC-7: Third remote OID (e.g. GitHub-side merge) != in_flight.remote_old ->
        // park via OX-36 and forbid send (never treated as auto-resume!).
        let prep_div = prepare_case("bad-tip").await;
        let res_div = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "bad-tip".into(),
                expected_path: "/org/bad-tip".into(),
                expected_remote: "acme/bad-tip".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_div.cursor.generation,
                advertised_main_tip: third_oid,
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert!(matches!(res_div, PreSendDecision::Parked { .. }));
        assert_eq!(
            cursor_storage
                .get_cursor("bad-tip")
                .await
                .unwrap()
                .unwrap()
                .state,
            "parked"
        );

        // AC-6: Preflight generation mutated before send -> StaleGeneration refuses reuse.
        let prep_gen = prepare_case("stale-gen").await;
        let _parked_by_concurrent = cursor_storage
            .park_binding("stale-gen", prep_gen.cursor.generation, "concurrent abort")
            .await
            .unwrap();
        let res_gen = evaluate_pre_send_fence(
            &cursor_storage,
            &PreSendFenceInput {
                binding_id: "stale-gen".into(),
                expected_path: "/org/stale-gen".into(),
                expected_remote: "acme/stale-gen".into(),
                expected_config_identity: "cfg-digest-ok".into(),
                preflight_generation: prep_gen.cursor.generation, // stale!
                advertised_main_tip: old_oid,
                cas_precondition: None,
            },
        )
        .await
        .unwrap();
        assert_eq!(
            res_gen,
            PreSendDecision::StaleGeneration {
                expected_generation: prep_gen.cursor.generation,
                actual_generation: prep_gen.cursor.generation + 1,
            }
        );
    }
}
