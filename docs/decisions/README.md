# Decision records

Numbered records of project decisions that the specification leaves open (spec §15 OD-xx) or that
need a recorded review (for example licences, C-07). One file per decision: `NNNN-short-title.md`.

A record states its context, the options considered, the decision with its conditions, and the
consequences. Its status is **Proposed** until the project owner accepts it by merging the PR that adds
it. A later record that changes a decision supersedes the earlier one, which is then not edited
except for its status line.

| Record | Title | Status |
|---|---|---|
| [DR-0001](0001-licence-review-m0.md) | M0 licence review: train-graph component, Grafana, DEM/OSM, DISPLIB (#23) | Accepted |
| [DR-0002](0002-m0-exit-review.md) | M0 exit review: criteria evidence, DSC-10 decision, PR re-check, M1 carry-over (#25) | Accepted |
| [DR-0003](0003-od-04-05-25-policy-rules-horizon.md) | Precedence policy, rule-catalogue ownership and planning horizon (OD-04, OD-05, OD-25) | Accepted |
| [DR-0004](0004-od-33-mvp-extent.md) | MVP extent: full KTV-PSA section, not the VZM-PSA fallback (OD-33, #76) | Accepted |
| [DR-0005](0005-dsc10-passenger-per-train-reference.md) | DSC-10 passenger KPI against each train's own booked time (#137) | Accepted |
| [DR-0006](0006-network-version-governance.md) | Version governance: the network hash covers content; a content change needs a new network_version (#63) | Accepted |
| [DR-0007](0007-static-table-version-stamps.md) | Static tables are exempt from policy and rule-catalogue stamps; N-05 enforces it (#65) | Accepted |
| [DR-0008](0008-m1-exit-review.md) | M1 exit review: criteria evidence, deviations, M2 carry-over (#92) | Accepted |
| [DR-0009](0009-m2-product-owner-decisions.md) | M2 product-owner decisions: DSC-10 residual accepted, A5 termination penalty kept, LightGBM stays the freight run-time model (#150) | Accepted |
| [DR-0010](0010-m2-exit-review.md) | M2 exit review: DSC criteria judged on `main`, deviations, not-met DSS-benefit criteria and root cause, M3 carry-over (#175) | Proposed |
| [DR-0011](0011-dsc11-sme-face-validity.md) | DSC-11 SME face validity for the MVP: an SME panel, or an MVP deviation recorded by the product owner (#241) | Proposed |
| [DR-0012](0012-m3-exit-review.md) | M3 exit review: §12.5 criteria judged on `main` against `dsc-m3.md`, deviations, not-met root causes, M4 carry-over (#246) | Proposed |
