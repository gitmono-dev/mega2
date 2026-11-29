use sea_orm::entity::prelude::*;

use crate::callisto::{
    entity_ext::generate_id,
    mega_conversation::{self, Column, Entity},
    sea_orm_active_enums::ConvTypeEnum,
};

#[derive(Copy, Clone, Debug, EnumIter)]
pub enum Relation {
    MegaCl,
}

impl RelationTrait for Relation {
    fn def(&self) -> RelationDef {
        match self {
            Self::MegaCl => Entity::belongs_to(crate::callisto::mega_cl::Entity)
                .from(Column::Link)
                .to(crate::callisto::mega_cl::Column::Link)
                .into(),
        }
    }
}

impl Related<crate::callisto::mega_cl::Entity> for Entity {
    fn to() -> RelationDef {
        Relation::MegaCl.def()
    }
}

impl mega_conversation::Model {
    pub fn new(
        link: &str,
        conv_type: ConvTypeEnum,
        comment: Option<String>,
        username: &str,
    ) -> Self {
        let now = chrono::Utc::now().naive_utc();
        let resolved = if conv_type == ConvTypeEnum::Review {
            Some(false)
        } else {
            None
        };

        Self {
            id: generate_id(),
            link: link.to_owned(),
            conv_type,
            comment,
            created_at: now,
            updated_at: now,
            username: username.to_owned(),
            resolved,
        }
    }
}

#[cfg(test)]
mod tests {
    use sea_orm::{ActiveModelTrait, EntityName, EntityTrait, IntoIdentity, Iterable};

    use super::*;

    #[test]
    fn mega_conversation_relation_has_only_mega_cl_pointing_to_mega_cl_link() {
        let variants: Vec<Relation> = Relation::iter().collect();
        assert_eq!(variants.len(), 1);
        assert!(matches!(variants[0], Relation::MegaCl));

        let def = <Entity as Related<crate::callisto::mega_cl::Entity>>::to();
        assert_eq!(def.from_tbl, Entity.table_ref());
        assert_eq!(def.to_tbl, crate::callisto::mega_cl::Entity.table_ref());
        assert_eq!(def.from_col, Column::Link.into_identity());
        assert_eq!(
            def.to_col,
            crate::callisto::mega_cl::Column::Link.into_identity()
        );
    }

    #[tokio::test]
    async fn mega_conversation_mega_cl_relation_joins_after_apply_migrations() {
        let dir = tempfile::tempdir().expect("tempdir");
        let db = crate::jupiter::tests::test_db_connection(dir.path()).await;
        crate::jupiter::migration::apply_migrations(&db, true)
            .await
            .expect("apply_migrations");

        let cl = crate::callisto::mega_cl::Model::new(
            "/project".to_owned(),
            "test cl".to_owned(),
            "CLMR01A1".to_owned(),
            "main".to_owned(),
            "1111111111111111111111111111111111111111".to_owned(),
            "2222222222222222222222222222222222222222".to_owned(),
            "alice".to_owned(),
        );
        let cl_active: crate::callisto::mega_cl::ActiveModel = cl.clone().into();
        cl_active.insert(&db).await.expect("insert mega_cl");

        let conv = mega_conversation::Model::new(
            "CLMR01A1",
            ConvTypeEnum::Comment,
            Some("hello".to_owned()),
            "alice",
        );
        let conv_active: mega_conversation::ActiveModel = conv.clone().into();
        conv_active
            .insert(&db)
            .await
            .expect("insert mega_conversation");

        let joined = Entity::find_by_id(conv.id)
            .find_also_related(crate::callisto::mega_cl::Entity)
            .one(&db)
            .await
            .expect("query related mega_cl")
            .expect("conversation row");
        assert_eq!(joined.0.id, conv.id);
        assert_eq!(joined.1.as_ref().map(|c| c.id), Some(cl.id));
        assert_eq!(joined.1.as_ref().map(|c| c.link.as_str()), Some("CLMR01A1"));
    }
}
