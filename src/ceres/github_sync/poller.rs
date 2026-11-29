//! Q4 periodic poller pure classification interface and orchestration
//! (`plan-20260920` Track 7: `OX-126` .. `OX-59`).

/// Read-only projection of an active persisted `in_flight` intent carried by
/// [`PollSnapshot`] (`OX-126` AC-1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PollInFlightSnapshot {
    pub new_oid: String,
    pub remote_old: String,
    pub outbox_row_id: Option<i64>,
}

/// Immutable, I/O-free snapshot of a binding's persisted cursor state for Q4
/// poll classification (`OX-126` AC-1).
///
/// Intentionally holds zero SSH, DB, or Git write handles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PollSnapshot {
    pub binding_id: String,
    pub path: String,
    pub remote: String,
    pub generation: i64,
    pub is_parked: bool,
    pub last_pushed: Option<String>,
    pub in_flight: Option<PollInFlightSnapshot>,
}

/// Immutable value representing the remote `refs/heads/main` tip advertised by
/// SSH `git-receive-pack` (`OX-126` AC-1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AdvertisedOid {
    /// Remote `refs/heads/main` is absent or all-zero OID.
    AbsentOrZero,
    /// Non-zero lowercase hex OID advertised for `refs/heads/main`.
    Present(String),
}

/// Closed four-variant Q4 poll classification enum (`OX-126` AC-2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PollClassification {
    /// Remote tip matches expected baseline; preserves `has_in_flight` so an
    /// active intent is never conflated with `idle`.
    RemoteUnchanged { has_in_flight: bool },
    /// Remote already advertises `in_flight.new_oid` (Q4 crash-after-accept).
    SelfComplete { matched_new_oid: String },
    /// Remote advertises an unexpected third OID (never infers GitHub-side merge).
    RemoteDiverged {
        observed_remote_oid: String,
        has_in_flight: bool,
    },
    /// Empty binding (`last_pushed == None`, no `in_flight`) with absent/zero
    /// remote `refs/heads/main`.
    FirstCreate,
}

/// Pure, I/O-free Q4 poll classification interface (`OX-126` AC-1..AC-2).
///
/// Implementations take ONLY immutable [`PollSnapshot`] and [`AdvertisedOid`]
/// values and return a closed [`PollClassification`], holding zero SSH, DB, or
/// Git write handles. Tip-classification logic lands in `OX-54`, `OX-91`, and
/// `OX-122`.
pub trait PollClassifier {
    fn classify(snapshot: &PollSnapshot, advertised: &AdvertisedOid) -> PollClassification;
}

#[cfg(test)]
mod tests {
    use super::{
        AdvertisedOid, PollClassification, PollClassifier, PollInFlightSnapshot, PollSnapshot,
    };

    /// `OX-126` VER-1 (AC-1..AC-2):
    /// - Constructs an immutable `PollSnapshot` and `AdvertisedOid` with zero
    ///   SSH/DB/write handles.
    /// - Verifies the pure `fn(&PollSnapshot, &AdvertisedOid) -> PollClassification`
    ///   signature via `PollClassifier` and exhaustively matches all four closed
    ///   `PollClassification` variants.
    #[test]
    fn classifier_type_is_pure() {
        struct StubClassifier;
        impl PollClassifier for StubClassifier {
            fn classify(snapshot: &PollSnapshot, advertised: &AdvertisedOid) -> PollClassification {
                match (&snapshot.last_pushed, &snapshot.in_flight, advertised) {
                    (None, None, AdvertisedOid::AbsentOrZero) => PollClassification::FirstCreate,
                    (_, Some(intent), AdvertisedOid::Present(tip)) if tip == &intent.new_oid => {
                        PollClassification::SelfComplete {
                            matched_new_oid: tip.clone(),
                        }
                    }
                    (_, intent, AdvertisedOid::Present(tip)) => {
                        PollClassification::RemoteDiverged {
                            observed_remote_oid: tip.clone(),
                            has_in_flight: intent.is_some(),
                        }
                    }
                    (_, intent, AdvertisedOid::AbsentOrZero) => {
                        PollClassification::RemoteUnchanged {
                            has_in_flight: intent.is_some(),
                        }
                    }
                }
            }
        }

        // AC-1: Compile-time proof that `classify` takes ONLY immutable values.
        let classify_fn: fn(&PollSnapshot, &AdvertisedOid) -> PollClassification =
            StubClassifier::classify;

        let empty_snapshot = PollSnapshot {
            binding_id: "core".to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            generation: 0,
            is_parked: false,
            last_pushed: None,
            in_flight: None,
        };
        let in_flight_snapshot = PollSnapshot {
            binding_id: "core".to_owned(),
            path: "/project/core".to_owned(),
            remote: "acme/core".to_owned(),
            generation: 3,
            is_parked: false,
            last_pushed: Some("1".repeat(40)),
            in_flight: Some(PollInFlightSnapshot {
                new_oid: "2".repeat(40),
                remote_old: "1".repeat(40),
                outbox_row_id: Some(7),
            }),
        };

        let samples = [
            classify_fn(&empty_snapshot, &AdvertisedOid::AbsentOrZero),
            classify_fn(&in_flight_snapshot, &AdvertisedOid::AbsentOrZero),
            classify_fn(&in_flight_snapshot, &AdvertisedOid::Present("2".repeat(40))),
            classify_fn(&in_flight_snapshot, &AdvertisedOid::Present("3".repeat(40))),
        ];

        // AC-2: Exhaustive match across all four closed enum variants.
        let labels: Vec<&'static str> = samples
            .iter()
            .map(|c| match c {
                PollClassification::FirstCreate => "first_create",
                PollClassification::RemoteUnchanged { .. } => "remote_unchanged",
                PollClassification::SelfComplete { .. } => "self_complete",
                PollClassification::RemoteDiverged { .. } => "remote_diverged",
            })
            .collect();
        assert_eq!(
            labels,
            vec![
                "first_create",
                "remote_unchanged",
                "self_complete",
                "remote_diverged",
            ]
        );
    }
}
