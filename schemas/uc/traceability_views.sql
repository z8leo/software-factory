-- Traceability graph in Unity Catalog (concept §9.4, REQ-FAC-070).
-- Source: Lakehouse Sync (CDC) of Lakebase schema `factory` into
-- supertelco_us_east_2_catalog.software_factory as lb_<table>_history (SCD2 change rows).
-- Enable once (as a human, non-delegated identity):
--   databricks postgres create-cdf-config \
--     projects/software-factory/branches/production/databases/databricks-postgres \
--     supertelco_us_east_2_catalog software_factory factory --cdf-config-id factory_to_uc
-- Then run this file in a SQL warehouse.

USE CATALOG supertelco_us_east_2_catalog;
USE SCHEMA software_factory;

-- Latest state of each operational table (drops pre-images and deleted rows).
CREATE OR REPLACE VIEW requirement AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_requirement_history
WHERE _pg_change_type <> 'update_preimage'
QUALIFY row_number() OVER (PARTITION BY id, version ORDER BY _sort_by DESC) = 1 AND _pg_change_type <> 'delete';

CREATE OR REPLACE VIEW work_order AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_work_order_history
WHERE _pg_change_type <> 'update_preimage'
QUALIFY row_number() OVER (PARTITION BY id ORDER BY _sort_by DESC) = 1 AND _pg_change_type <> 'delete';

CREATE OR REPLACE VIEW agent_run AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_agent_run_history
WHERE _pg_change_type <> 'update_preimage'
QUALIFY row_number() OVER (PARTITION BY id ORDER BY _sort_by DESC) = 1 AND _pg_change_type <> 'delete';

CREATE OR REPLACE VIEW project AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_project_history
WHERE _pg_change_type <> 'update_preimage'
QUALIFY row_number() OVER (PARTITION BY id ORDER BY _sort_by DESC) = 1 AND _pg_change_type <> 'delete';

CREATE OR REPLACE VIEW project_repo AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_project_repo_history
WHERE _pg_change_type <> 'update_preimage'
QUALIFY row_number() OVER (PARTITION BY id ORDER BY _sort_by DESC) = 1 AND _pg_change_type <> 'delete';

CREATE OR REPLACE VIEW budget AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_budget_history
WHERE _pg_change_type <> 'update_preimage'
QUALIFY row_number() OVER (PARTITION BY work_order_id ORDER BY _sort_by DESC) = 1 AND _pg_change_type <> 'delete';

-- Append-only tables: every insert is a fact.
CREATE OR REPLACE VIEW evidence AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_evidence_history WHERE _pg_change_type = 'insert';
CREATE OR REPLACE VIEW review_decision AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_review_decision_history WHERE _pg_change_type = 'insert';
CREATE OR REPLACE VIEW commit_link AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_commit_link_history WHERE _pg_change_type = 'insert';
CREATE OR REPLACE VIEW approval AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_approval_history WHERE _pg_change_type = 'insert';
CREATE OR REPLACE VIEW event AS
SELECT * EXCEPT (_pg_change_type, _pg_lsn, _pg_xid, _timestamp, _sort_by) FROM lb_event_history WHERE _pg_change_type = 'insert';

-- requirement ↔ work order ↔ agent run ↔ commit ↔ evidence ↔ review (one row per link).
CREATE OR REPLACE VIEW traceability AS
WITH pins AS (
  SELECT wo.id AS work_order_id, wo.status AS work_order_status, wo.pr_url, wo.policy_hash,
         split(ref, '@v')[0] AS requirement_id, CAST(split(ref, '@v')[1] AS INT) AS requirement_version
  FROM work_order wo LATERAL VIEW explode(from_json(CAST(wo.req_refs AS STRING), 'array<string>')) AS ref
)
SELECT r.product_id AS project_id, r.id AS requirement_id, r.version AS requirement_version, r.risk_tier,
       r.status AS requirement_status,
       r.approved_by, p.work_order_id, p.work_order_status, p.pr_url, p.policy_hash,
       ar.omnigent_session_id, ar.role AS agent_role, ar.model, ar.harness,
       c.repo, c.sha AS commit_sha, e.type AS evidence_type, e.result AS evidence_result, e.ci_run_url,
       rd.reviewer, rd.reviewer_kind, rd.verdict
FROM requirement r
LEFT JOIN pins p ON p.requirement_id = r.id AND p.requirement_version = r.version
LEFT JOIN agent_run ar ON ar.work_order_id = p.work_order_id
LEFT JOIN commit_link c ON c.work_order_id = p.work_order_id
LEFT JOIN evidence e ON e.work_order_id = p.work_order_id
     AND (e.requirement_ref = concat(r.id, '@v', r.version) OR e.requirement_ref IS NULL)
LEFT JOIN review_decision rd ON rd.work_order_id = p.work_order_id;

-- Reporting starter (concept §9.4): approved requirements without passing evidence.
CREATE OR REPLACE VIEW requirements_without_evidence AS
SELECT r.id, r.version, r.title, r.risk_tier
FROM requirement r
WHERE r.status = 'APPROVED'
  AND NOT EXISTS (SELECT 1 FROM evidence e WHERE e.requirement_ref = concat(r.id, '@v', r.version) AND e.result = 'pass');

-- Factory metrics (REQ-FAC-101): merge rate, rework and spend per project.
CREATE OR REPLACE VIEW factory_metrics AS
SELECT wo.product_id AS project_id,
       count(*) AS work_orders,
       count_if(wo.status IN ('MERGED', 'RELEASED')) AS merged,
       count_if(wo.status IN ('MERGED', 'RELEASED')) / nullif(count_if(wo.session_id IS NOT NULL OR
         wo.status IN ('MERGED', 'RELEASED')), 0) AS merge_rate,
       avg(wo.revision) AS avg_revisions,
       sum(b.spent_usd) AS spent_usd
FROM work_order wo LEFT JOIN budget b ON b.work_order_id = wo.id
GROUP BY wo.product_id;
