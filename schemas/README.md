# Schemas

| What | Where | Owner |
|---|---|---|
| Requirement (one version) | `requirement.schema.json` | humans (guardrail) |
| Lakebase operational state (DDL) | `controller/factory/migrations/NNN_*.sql`, schema `factory` in Lakebase project `software-factory` | applied by the app at start; the app's service principal owns the schema |
| UC traceability graph | `uc/traceability_views.sql` over Lakehouse Sync history tables in `supertelco_us_east_2_catalog.software_factory` | humans |
