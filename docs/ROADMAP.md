# Product readiness roadmap

The initial hardening change retains the existing SQLite transaction and evidence rules.

| Milestone | Deliverables | Acceptance |
| --- | --- | --- |
| Public baseline | Synthetic catalogue and drawings, reproducible setup, browser CI, versioned release | Fresh clone completes a lookup, evidence review, audit and approval with synthetic data |
| Architecture | Typed API contract, explicit W6 connection factory, versioned database migrations | Existing regression suite and domain transaction tests pass |
| Enterprise identity | Trusted identity context, resource scopes, mandatory SoD in enterprise mode | Deny-by-default authorization and cross-resource isolation tests |
| Audit workspace | Persistent audit runs, issue review states, source navigation and export | Users can resume and trace a review |
| Operations | Durable worker scheduling, monitoring, backups, deployment and ERP adapter | Restore drill and pilot load tests pass |
| AI evaluation | Independent holdouts, tool parameter accuracy and false-acceptance rates | Per-category metrics and versioned results |

Public browser CI selects synthetic ChatBI/RAG scenarios and a mocked audit UI lifecycle test. The licensed catalogue E2E remains an authorized-data acceptance step. A public-ready response is a storage readiness contract, rather than a claim of full catalogue readiness.


Audit integrity baseline: bounded OOXML preflight, lazy row iteration, strict offline policy validation and server-owned browser rules. Reports carry explicit COMPLETE/PARTIAL/INVALID coverage and review readiness. Next: catalogue scope selection, immutable policy snapshots, formula/cell-level remediation, process-isolated parsing and persistent review projects.

Catalogue scope baseline: unique active document/version/configuration selection, parameterized evidence scope isolation, scope discovery and report provenance. Next: original synthetic catalogue release and immutable evidence snapshot identity.

Public synthetic audit vertical slice: original generated manuals, scoped BOM catalogue, purchase truth set, actual HTTP and browser acceptance; inventory/work-order samples are generated for later domain integration.
