# -*- coding: utf-8 -*-
"""Stable workbench API over retrieval, request and audit/asset adapters.

Keep direct re-exports. Wrappers change object identity and can silently
break monkeypatch tests. Preserve the original run_request, search_candidates,
WorkbenchRefused and REQUEST_ACTIONS objects.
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
    _resolve_run_version,
    _assert_citation_belongs,
    run_request,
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
