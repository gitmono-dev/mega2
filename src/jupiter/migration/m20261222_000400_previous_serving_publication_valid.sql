CREATE FUNCTION mst2_metadata_publication_valid(instance text,commit_id text,tree_id text,
  sequence_id bigint,epoch_id bigint,receipt_id bigint,current_head boolean DEFAULT false)
RETURNS boolean LANGUAGE sql VOLATILE SET search_path=$Q_SCHEMA$,pg_catalog,pg_temp AS $$
  SELECT EXISTS(SELECT 1 FROM $CORE_SCHEMA$.mst2_native_publication c
    JOIN $CORE_SCHEMA$.mst2_publication p ON p.id=c.receipt_id
    JOIN $CORE_SCHEMA$.mst2_publication_outbox o ON o.operation_id=p.operation_id
    JOIN $CORE_SCHEMA$.mega_commit source ON source.commit_id=c.root_commit AND source.tree=c.root_tree
    JOIN $CORE_SCHEMA$.mega_commit previous ON previous.commit_id=c.old_root_commit AND previous.tree=c.old_root_tree
    JOIN $CORE_SCHEMA$.mega_commit path_source ON path_source.commit_id=c.path_commit AND path_source.tree=c.path_tree
    WHERE c.receipt_id=$6 AND c.namespace='/' AND c.instance_id=$1
      AND c.root_commit=$2 AND c.root_tree=$3 AND c.sequence=$4 AND c.writer_epoch=$5
      AND $4>0 AND $5>0 AND p.writer_epoch=$5 AND p.writer_kind='trunk_push'
      AND p.native_certificate_version=1 AND p.request_digest_version=1
      AND p.request_digest ~ '^sha256:[0-9a-f]{64}$' AND c.origin_ref='refs/heads/main'
      AND c.origin_path=p.namespace AND c.path_commit=p.new_oid AND c.old_root_commit=p.old_oid
      AND c.old_path_commit IS DISTINCT FROM c.path_commit AND o.namespace=p.namespace AND o.sequence=p.sequence
      AND (NOT $7 OR (EXISTS(SELECT 1 FROM $CORE_SCHEMA$.mst2_native_head h
          WHERE h.namespace='/' AND h.state='READY' AND h.instance_id=$1 AND h.root_commit=$2
            AND h.root_tree=$3 AND h.sequence=$4 AND h.writer_epoch=$5
            AND h.certificate_receipt_id=$6)
        AND (SELECT count(*) FROM $CORE_SCHEMA$.mega_refs r
          WHERE r.path='/' AND r.ref_name='refs/heads/main' AND NOT r.is_cl)=1
        AND EXISTS(SELECT 1 FROM $CORE_SCHEMA$.mega_refs r WHERE r.path='/'
          AND r.ref_name='refs/heads/main' AND NOT r.is_cl AND r.ref_commit_hash=$2 AND r.ref_tree_hash=$3))))
$$;