# -*- coding: utf-8 -*-
"""R09 workbench adapters: a THIN FACADE over three flat sub-modules.

Design rule (the whole point of this module)
-------------------------------------------
This file contains NO business rules and now almost no code. Every decision --
who may confirm, who may approve, whether a part is citable, whether a draft is
allowed, whether a delivery is gated -- is still made by partresolver.policy /
request / approval / dispatch / runtime.graph, exactly as R01-R07 were accepted.

What the adapter adds is only the transport shape:
  * a stable JSON envelope for the three-column UI,
  * read projections (candidates, BOM rows, drawing page) that the browser needs,
  * an allow-list that refuses to let the browser name its own principal.

The one thing the adapter must NOT do is trust the client. A browser can post any
    {"principal_id": "eng:demo"}
so the server resolves the role from policy.PRINCIPALS and ignores any client
claim about permissions.

Split (Wave 5, pure structural refactor -- behaviour unchanged)
-------------------------------------------------------------
The 1,951-line single file became three flat, single-responsibility modules plus
this facade. The dependency direction is strictly one-way, so there is no import
cycle and every module can be read top-to-bottom on its own:

    adapter_audit_assets      permissions, store handles, audit and asset views
          ^
    adapter_retrieval         candidates, BOM rows, drawing evidence, catalogue
          ^
    adapter_requests          run_request, approval, product request queue
          ^
    adapters (this facade)    re-exports every name callers already import

Why the facade re-exports PRIVATE names as well
-----------------------------------------------
Tests and the server reach into this module by attribute -- for example
``monkeypatch.setattr(adapters, "run_request", ...)`` in test_product_workbench.py
and ``monkeypatch.setattr("workbench.adapters.search_candidates", ...)`` in
test_http_ops_hygiene.py. Those patches only take effect if the object stored on
THIS module is the same object the server calls, so the re-export must be a direct
``from ... import name`` (identity preserved) rather than a wrapper function. The
same reasoning applies to ``_search_deterministic``, ``_position_options``,
``_predict_confirmed_occurrence``, ``REQUEST_ACTIONS`` and ``WorkbenchRefused``,
which the tests import by name.
"""
from __future__ import annotations

from .adapter_audit_assets import (  # noqa: F401  (facade re-export)
    WorkbenchRefused,
    resolve_principal,
    require_permission,
    open_store,
    open_store_readonly,
    table_counts,
    DRAFT_TABLES,
    DELIVERY_TABLES,
    _require_case_reader,
    ask_inventory_risk,
    _require_work_order_reader,
    find_work_order_impact,
    compare_engineering_change,
    list_assets,
    resolve_asset,
    update_asset_retrofit,
    _position_options,
    _position_options_for_text,
    _product_version,
    read_request,
    trace_chain,
    case_state,
    work_order_chain,
    product_overview,
    workflow_overview,
)
from .adapter_retrieval import (  # noqa: F401  (facade re-export)
    search_candidates,
    _search_deterministic,
    _with_version,
    _search_candidates,
    resolve_row,
    bom_rows,
    drawing_page,
    _drawing_review,
    leader_preview,
    _page_render_gate,
    evidence_version_pdf,
    render_page,
    occurrence_evidence,
    product_catalogue,
    product_assembly_links,
    product_drawing_check,
    product_bom,
)
from .adapter_requests import (  # noqa: F401  (facade re-export)
    _inherited_text,
    _store_case_version,
    _store_case_asset,
    _store_case_configuration,
    _resolve_run_version,
    _assert_citation_belongs,
    run_request,
    _approved_occurrences,
    _discard_draft,
    approve,
    submit,
    reconcile,
    _predict_confirmed_occurrence,
    REQUEST_ACTIONS,
    _require_action_authority,
    product_request_action,
    _close_product_request,
    product_work_order,
    replay_product_request,
    _product_request_scope,
    product_request_queue,
    product_request,
)
