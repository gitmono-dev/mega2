use std::sync::OnceLock;

use cedar_policy::{
    Authorizer, Context, Decision, PolicySet, Request, Schema, ValidationMode, Validator,
};
use itertools::Itertools;

use crate::{
    common::errors::{ContextError, SaturnContextError},
    contract::policy::{
        builder::EntitySnapshot,
        entitystore::EntityStore,
        resource::{AncestorResolution, resolve_ancestor_resources},
        util::SaturnEUid,
    },
};

struct StaticCedarEngine {
    schema: Schema,
    policies: PolicySet,
    authorizer: Authorizer,
}

static STATIC_CEDAR_ENGINE: OnceLock<Result<StaticCedarEngine, String>> = OnceLock::new();

fn static_cedar_engine() -> Result<&'static StaticCedarEngine, SaturnContextError> {
    let init = STATIC_CEDAR_ENGINE.get_or_init(|| {
        let (schema, _) = Schema::from_cedarschema_str(include_str!("mega.cedarschema"))
            .map_err(|e| format!("failed to parse mega.cedarschema: {e}"))?;
        let policies: PolicySet = include_str!("mega_policies.cedar")
            .parse()
            .map_err(|e| format!("failed to parse mega_policies.cedar: {e}"))?;
        let validator = Validator::new(schema.clone());
        let output = validator.validate(&policies, ValidationMode::default());
        if !output.validation_passed() {
            let error_string = output
                .validation_errors()
                .map(|err| format!("{err}"))
                .join("\n");
            return Err(format!("policy validation failed: {error_string}"));
        }
        Ok(StaticCedarEngine {
            schema,
            policies,
            authorizer: Authorizer::new(),
        })
    });
    init.as_ref()
        .map_err(|msg| SaturnContextError::Request(msg.clone()))
}

/// Evaluate an action on `path` using additive ancestor-chain union semantics
/// (ADR-CPS-01, ADR-CPS-02).
///
/// Reuses the process-wide `OnceLock` `(Schema, PolicySet, Authorizer)` engine
/// and borrows `snapshot.entities()` directly without rebuilding Cedar entities.
/// Returns `Ok(true)` if any canonical repository in the ancestor chain allows
/// `action`, `Ok(false)` if denied or if the path/root cannot be resolved
/// (fail-closed).
pub fn evaluate_additive_path_action(
    snapshot: &EntitySnapshot,
    principal: &SaturnEUid,
    action: &SaturnEUid,
    path: &str,
) -> Result<bool, SaturnContextError> {
    let AncestorResolution::Resolved(chain) = resolve_ancestor_resources(path, snapshot.store())
    else {
        return Ok(false);
    };
    evaluate_resources(snapshot, principal, action, &chain)
}

/// MST/2 serves a fixed subtree. A nested repository's own read ACL must
/// still apply when the caller can see the parent snapshot.
pub(crate) fn evaluate_nearest_path_action(
    snapshot: &EntitySnapshot,
    principal: &SaturnEUid,
    action: &SaturnEUid,
    path: &str,
) -> Result<bool, SaturnContextError> {
    let resolution = resolve_ancestor_resources(path, snapshot.store());
    let Some(resource) = resolution.resources().and_then(|chain| chain.first()) else {
        return Ok(false);
    };
    evaluate_resources(snapshot, principal, action, std::slice::from_ref(resource))
}

fn evaluate_resources(
    snapshot: &EntitySnapshot,
    principal: &SaturnEUid,
    action: &SaturnEUid,
    resources: &[SaturnEUid],
) -> Result<bool, SaturnContextError> {
    let engine = static_cedar_engine()?;
    let entities = snapshot.entities();

    for resource in resources {
        let request = Request::new(
            principal.clone().into(),
            action.clone().into(),
            resource.clone().into(),
            Context::empty(),
            Some(&engine.schema),
        )
        .map_err(|e| SaturnContextError::Request(e.to_string()))?;
        let response = engine
            .authorizer
            .is_authorized(&request, &engine.policies, entities);
        if response.decision() == Decision::Allow {
            return Ok(true);
        }
    }
    Ok(false)
}

pub struct CedarContext {
    pub entities: EntityStore,
    authorizer: Authorizer,
    policies: PolicySet,
    schema: Schema,
}

#[allow(clippy::result_large_err)]
impl CedarContext {
    pub fn from(entities: EntityStore, policy_content: &str) -> Result<Self, ContextError> {
        let (schema, _) = Schema::from_cedarschema_str(include_str!("mega.cedarschema"))?;
        let policies = policy_content.parse()?;
        let validator = Validator::new(schema.clone());
        let output = validator.validate(&policies, ValidationMode::default());

        if output.validation_passed() {
            tracing::debug!("All policy validation passed!");
            let authorizer = Authorizer::new();
            let c = Self {
                entities,
                authorizer,
                policies,
                schema,
            };

            Ok(c)
        } else {
            let error_string = output
                .validation_errors()
                .map(|err| format!("{err}"))
                .join("\n");
            Err(ContextError::Validation(error_string))
        }
    }

    pub fn new(entities: EntityStore) -> Result<Self, ContextError> {
        let schema_content = include_str!("mega.cedarschema");
        let policy_content = include_str!("mega_policies.cedar");
        let (schema, _) = Schema::from_cedarschema_str(schema_content)?;
        let policies = policy_content.parse()?;
        let validator = Validator::new(schema.clone());
        let output = validator.validate(&policies, ValidationMode::default());

        if output.validation_passed() {
            tracing::debug!("All policy validation passed!");
            let authorizer = Authorizer::new();
            let c = Self {
                entities,
                authorizer,
                policies,
                schema,
            };

            Ok(c)
        } else {
            let error_string = output
                .validation_errors()
                .map(|err| format!("{err}"))
                .join("\n");
            Err(ContextError::Validation(error_string))
        }
    }

    pub fn is_authorized(
        &self,
        principal: impl AsRef<SaturnEUid>,
        action: impl AsRef<SaturnEUid>,
        resource: impl AsRef<SaturnEUid>,
        context: Context,
    ) -> Result<(), SaturnContextError> {
        let es = self.entities.as_entities(&self.schema)?;
        let q = Request::new(
            principal.as_ref().clone().into(),
            action.as_ref().clone().into(),
            resource.as_ref().clone().into(),
            context,
            Some(&self.schema),
        )
        .map_err(|e| SaturnContextError::Request(e.to_string()))?;
        tracing::debug!(
            "is_authorized request: principal: {}, action: {}, resource: {}",
            principal.as_ref(),
            action.as_ref(),
            resource.as_ref()
        );
        let response = self.authorizer.is_authorized(&q, &self.policies, &es);
        tracing::debug!("Auth response: {:?}", response);
        match response.decision() {
            Decision::Allow => Ok(()),
            Decision::Deny => Err(SaturnContextError::AuthDenied(
                response.diagnostics().clone(),
            )),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::contract::policy::{ActionEnum, builder::build_from_json};

    fn multi_repo_snapshot(root_is_private: bool) -> EntitySnapshot {
        let json = serde_json::json!({
            "users": {
                r#"User::"root-admin""#: {
                    "euid": r#"User::"root-admin""#,
                    "parents": [r#"UserGroup::"admin""#]
                },
                r#"User::"root-maint""#: {
                    "euid": r#"User::"root-maint""#,
                    "parents": [r#"UserGroup::"matainer""#]
                },
                r#"User::"project-maint""#: {
                    "euid": r#"User::"project-maint""#,
                    "parents": [r#"UserGroup::"proj_maint""#]
                },
                r#"User::"sub-a-maint""#: {
                    "euid": r#"User::"sub-a-maint""#,
                    "parents": [r#"UserGroup::"sub_a_maint""#]
                },
                r#"User::"outsider""#: {
                    "euid": r#"User::"outsider""#,
                    "parents": []
                }
            },
            "repos": {
                r#"Repository::"/""#: {
                    "euid": r#"Repository::"/""#,
                    "is_private": root_is_private,
                    "admins": r#"UserGroup::"admin""#,
                    "maintainers": r#"UserGroup::"matainer""#,
                    "readers": r#"UserGroup::"reader""#,
                    "parents": []
                },
                r#"Repository::"/project""#: {
                    "euid": r#"Repository::"/project""#,
                    "is_private": true,
                    "admins": r#"UserGroup::"proj_admin""#,
                    "maintainers": r#"UserGroup::"proj_maint""#,
                    "readers": r#"UserGroup::"proj_reader""#,
                    "parents": []
                },
                r#"Repository::"/project/a""#: {
                    "euid": r#"Repository::"/project/a""#,
                    "is_private": true,
                    "admins": r#"UserGroup::"sub_a_admin""#,
                    "maintainers": r#"UserGroup::"sub_a_maint""#,
                    "readers": r#"UserGroup::"sub_a_reader""#,
                    "parents": []
                },
                r#"Repository::"/project/b""#: {
                    "euid": r#"Repository::"/project/b""#,
                    "is_private": true,
                    "admins": r#"UserGroup::"sub_b_admin""#,
                    "maintainers": r#"UserGroup::"sub_b_maint""#,
                    "readers": r#"UserGroup::"sub_b_reader""#,
                    "parents": []
                }
            },
            "user_groups": {
                r#"UserGroup::"admin""#: { "euid": r#"UserGroup::"admin""#, "parents": [r#"UserGroup::"matainer""#] },
                r#"UserGroup::"matainer""#: { "euid": r#"UserGroup::"matainer""#, "parents": [r#"UserGroup::"reader""#] },
                r#"UserGroup::"reader""#: { "euid": r#"UserGroup::"reader""#, "parents": [] },
                r#"UserGroup::"proj_admin""#: { "euid": r#"UserGroup::"proj_admin""#, "parents": [r#"UserGroup::"proj_maint""#] },
                r#"UserGroup::"proj_maint""#: { "euid": r#"UserGroup::"proj_maint""#, "parents": [r#"UserGroup::"proj_reader""#] },
                r#"UserGroup::"proj_reader""#: { "euid": r#"UserGroup::"proj_reader""#, "parents": [] },
                r#"UserGroup::"sub_a_admin""#: { "euid": r#"UserGroup::"sub_a_admin""#, "parents": [r#"UserGroup::"sub_a_maint""#] },
                r#"UserGroup::"sub_a_maint""#: { "euid": r#"UserGroup::"sub_a_maint""#, "parents": [r#"UserGroup::"sub_a_reader""#] },
                r#"UserGroup::"sub_a_reader""#: { "euid": r#"UserGroup::"sub_a_reader""#, "parents": [] },
                r#"UserGroup::"sub_b_admin""#: { "euid": r#"UserGroup::"sub_b_admin""#, "parents": [r#"UserGroup::"sub_b_maint""#] },
                r#"UserGroup::"sub_b_maint""#: { "euid": r#"UserGroup::"sub_b_maint""#, "parents": [r#"UserGroup::"sub_b_reader""#] },
                r#"UserGroup::"sub_b_reader""#: { "euid": r#"UserGroup::"sub_b_reader""#, "parents": [] }
            },
            "changelists": {},
            "issues": {}
        })
        .to_string();
        build_from_json(&json).expect("build snapshot")
    }

    fn action_uid(action: ActionEnum) -> SaturnEUid {
        format!("Action::\"{action}\"").parse().expect("action uid")
    }

    #[test]
    fn static_engine_reuses_snapshot_entities() {
        let first = static_cedar_engine().expect("first engine init") as *const StaticCedarEngine;
        let second = static_cedar_engine().expect("second engine init") as *const StaticCedarEngine;
        assert_eq!(
            first, second,
            "OnceLock must return the same engine instance"
        );

        let snap = multi_repo_snapshot(true);
        let principal: SaturnEUid = r#"User::"root-admin""#.parse().expect("principal");
        let action = action_uid(ActionEnum::PushRepo);
        assert!(
            evaluate_additive_path_action(&snap, &principal, &action, "/project/a/src")
                .expect("eval")
        );
    }

    #[test]
    fn additive_allows_root_role_on_descendant() {
        let snap = multi_repo_snapshot(true);
        let root_maint: SaturnEUid = r#"User::"root-maint""#.parse().expect("root-maint");
        let push = action_uid(ActionEnum::PushRepo);
        let view = action_uid(ActionEnum::ViewRepo);

        assert!(
            evaluate_additive_path_action(&snap, &root_maint, &push, "/project/a/deep/file.rs")
                .expect("eval push")
        );
        assert!(
            evaluate_additive_path_action(&snap, &root_maint, &view, "/project/b/README.md")
                .expect("eval view")
        );
    }

    #[test]
    fn additive_allows_intermediate_ancestor_on_descendant() {
        let snap = multi_repo_snapshot(true);
        let proj_maint: SaturnEUid = r#"User::"project-maint""#.parse().expect("project-maint");
        let push = action_uid(ActionEnum::PushRepo);

        assert!(
            evaluate_additive_path_action(&snap, &proj_maint, &push, "/project/a/deep/file.rs")
                .expect("intermediate ancestor role must allow descendant")
        );
        assert!(
            !evaluate_additive_path_action(&snap, &proj_maint, &push, "/")
                .expect("intermediate role must not allow root")
        );
    }

    #[test]
    fn additive_allows_root_public_on_descendant() {
        let snap = multi_repo_snapshot(false);
        let outsider: SaturnEUid = r#"User::"outsider""#.parse().expect("outsider");
        let view = action_uid(ActionEnum::ViewRepo);
        let push = action_uid(ActionEnum::PushRepo);

        assert!(
            evaluate_additive_path_action(&snap, &outsider, &view, "/project/a/private-child")
                .expect("public root must allow viewRepo on descendant")
        );
        assert!(
            !evaluate_additive_path_action(&snap, &outsider, &push, "/project/a/private-child")
                .expect("public root must still deny pushRepo for outsider")
        );
    }

    #[test]
    fn additive_denies_sibling_path() {
        let snap = multi_repo_snapshot(true);
        let sub_a_maint: SaturnEUid = r#"User::"sub-a-maint""#.parse().expect("sub-a-maint");
        let push = action_uid(ActionEnum::PushRepo);

        assert!(
            evaluate_additive_path_action(&snap, &sub_a_maint, &push, "/project/a/file.rs")
                .expect("own subpath allowed")
        );
        assert!(
            !evaluate_additive_path_action(&snap, &sub_a_maint, &push, "/project/b/file.rs")
                .expect("sibling subpath must be denied")
        );
    }

    #[test]
    fn additive_denies_root_for_subpath_only_role() {
        let snap = multi_repo_snapshot(true);
        let sub_a_maint: SaturnEUid = r#"User::"sub-a-maint""#.parse().expect("sub-a-maint");
        let push = action_uid(ActionEnum::PushRepo);
        let view = action_uid(ActionEnum::ViewRepo);

        assert!(
            !evaluate_additive_path_action(&snap, &sub_a_maint, &push, "/")
                .expect("subpath-only role must be denied on root push")
        );
        assert!(
            !evaluate_additive_path_action(&snap, &sub_a_maint, &view, "/")
                .expect("subpath-only role must be denied on root view")
        );
    }
}
