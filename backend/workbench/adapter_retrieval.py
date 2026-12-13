# -*- coding: utf-8 -*-
"""R09 workbench adapters, LAYER 2: candidate retrieval and drawing evidence.

Why this module exists
----------------------
The retrieval half of ``workbench/adapters.py`` is what the browser calls to turn
a typed query into citable rows: normalisation, the deterministic (model-free)
lookup, the BOM projection, the drawing page, the leader overlay and the product
catalogue. It depends only on the layer below it.

Contents
--------
  * ``search_candidates`` -- the browse entry point; it MAY consult the routing
    model for an intent hint and never decides what may be confirmed;
  * ``_search_deterministic`` -- the ONLY retrieval used by confirmation and draft
    pre-checks. NO MODEL (ARC-02: it runs under the store lock);
  * ``resolve_row`` / ``bom_rows`` / ``drawing_page`` / ``occurrence_evidence`` --
    the row and evidence projections;
  * ``evidence_version_pdf`` / ``render_page`` / ``leader_preview`` -- the gated
    page-render path (``public_demo`` is authorised in partresolver.sources);
  * ``product_catalogue`` / ``product_assembly_links`` / ``product_drawing_check`` /
    ``product_bom`` -- the configured product lookups.

Dependency direction (strictly one-way)
---------------------------------------
    adapter_audit_assets  <-  adapter_retrieval  <-  adapter_requests  <-  adapters

NOTE on monkeypatching: ``workbench.adapters.search_candidates`` is patched by the
HTTP hygiene test, so the facade re-exports this function by identity. A patch on
the facade therefore replaces the very object ``server`` calls.
"""
from __future__ import annotations

import hashlib
from contextlib import closing
from pathlib import Path

from partresolver import asset_context, bom, evidence, relations, retrieve, sources
from partresolver import leader_preview as leader_preview_mod
from partresolver.query_guard import normalize_ood_query
from runtime import graph as rgraph, model_routing, routing
from runtime.observability import timed

from . import drawing_hotspots
from .adapter_audit_assets import (  # noqa: F401  (WorkbenchRefused is re-exported for callers)
    WorkbenchRefused,
    _position_options,
    _product_version,
    open_store_readonly,
    require_permission,
)


def search_candidates(text, configuration=None, version=None, principal_id="tech:demo",
                      asset_id=None, store_path=None):
    """Read-only BROWSING lookup: normalisation + a model-advised intent hint.

    This is the browser's browse entry point, so it may ask the routing model for
    a query-intent hint. It is NOT an authority on whether a row may be
    confirmed -- the confirmation pre-checks below go through
    _search_deterministic(), which never consults a model.
    """
    require_permission(principal_id, "case:observe")
    text, applied_rules = normalize_ood_query(text)
    intent = model_routing.lookup_intent(text, contextual=bool(asset_id))
    result = _search_deterministic(text, configuration, version, asset_id, store_path)
    if applied_rules:
        result.setdefault("trace", []).insert(
            0, retrieve.trace_step("normalize_ood_query", applied_rules=applied_rules)
        )
    if intent is not None:
        result["query_intent"] = intent
    return result


def _search_deterministic(text, configuration=None, version=None, asset_id=None,
                          store_path=None, *, assembly=None, position=None):
    """The ONLY retrieval used by confirmation and draft pre-checks. NO MODEL.

    ARC-02 root cause: the confirmation pre-check called search_candidates(),
    which asks model_routing.lookup_intent() -> plan() -> _call() -> urlopen.
    The confirmation path runs while the store lock is held, so a *write*
    decision could be preceded by a network round trip, and the answer could
    depend on a remote model.

    Structurally fixed here: this function performs zero model transport. It
    applies the SAME normalisation the graph applies (retrieve.
    normalize_structured_query) and calls the SAME retrieval tool, so the
    pre-check and the real draft reach one conclusion from one query text.
    """
    normalized = retrieve.normalize_structured_query(
        text, version=version, configuration=configuration,
        assembly=assembly, position=position,
    )
    query_text = normalized["query_text"] or (text or "")
    result = _search_candidates(query_text, configuration, version, asset_id,
                                store_path, structured=normalized["structured"])
    if normalized["applied_rules"]:
        result.setdefault("trace", []).insert(
            0, retrieve.trace_step("normalize_structured_query",
                                   applied_rules=normalized["applied_rules"]))
    result["structured_query"] = {
        "assembly": normalized["assembly"],
        "position": normalized["position"],
        "part_no": normalized["part_no"],
        "structured": normalized["structured"],
        "query_text": query_text,
    }
    return result


def _with_version(candidates, resolved_version):
    """Attach each candidate's own document_version_id.

    The row identity the browser submits must be the row's edition. The graph's
    projection keeps only a fixed key set, so the version per candidate is
    re-attached here from the resolved answer. This is a transport fix, not a
    business rule: the value comes from retrieval, not from the client.
    """
    out = []
    for candidate in candidates:
        item = dict(candidate)
        if not item.get("document_version_id"):
            item["document_version_id"] = item.get("version") or resolved_version
        out.append(item)
    return out


@timed("retrieval_ms")
def _search_candidates(text, configuration, version, asset_id, store_path,
                       structured=None):
    """Retrieval for ONE query text. Input is already normalised by the caller.

    `structured` says the caller already resolved an explicit slot query (see
    retrieve.normalize_structured_query). It defaults to the historical
    "looks like an exact slot" test so an un-normalised caller keeps its
    behaviour, but a normalised caller passes its own verdict and the text is
    NOT rewritten a second time.
    """
    asset_ctx = None
    # structured is None  -> caller did NOT normalise: legacy behaviour (append
    #                         the BOM cue when the text looks like an exact slot).
    # structured is not None -> caller already normalised the text; the cue is
    #                         already in it, so a second rewrite would double it.
    normalised = structured is not None
    explicit_slot = (bool(structured) if normalised
                     else routing.explicit_slot(text)) and not asset_id
    query_text = text.strip() + " BOM" if (explicit_slot and not normalised) else text
    if asset_id or asset_context.match_option_rule(text) is not None:
        if store_path and Path(store_path).is_file():
            with closing(open_store_readonly(store_path)) as conn:
                asset_ctx = asset_context.resolve_asset_context(
                    conn, asset_id, query_text=text, version=version, require_asset=bool(asset_id)
                )
        else:
            asset_ctx = asset_context.resolve_asset_context(
                None, asset_id, query_text=text, version=version, require_asset=bool(asset_id)
            )
        if asset_ctx.get("status") != "ok":
            return {
                "status": "clarify",
                "decision": "clarify",
                "verdict_reason": asset_ctx.get("code"),
                "document_version_id": evidence.resolve_version(version),
                "candidates": [],
                "constraints": {},
                "clarification": {
                    "ask": asset_ctx.get("message") or "需要有效的资产编号与改装依据",
                    "policy": "asset_context_required",
                    "missing_fields": asset_ctx.get("missing_fields") or [],
                },
                "part_numbers": [],
                "position_options": [],
                "asset_context": asset_ctx,
                "tool_calls": [],
            }
        target_rec = asset_ctx.get("target_record") or {}
        if asset_context.match_option_rule(text) is not None and target_rec.get("part_number"):
            query_text = "%s %s Pos %s" % (
                text, target_rec["part_number"], target_rec.get("bom_position") or ""
            )
        version = version or asset_ctx.get("document_version_id")
        configuration = configuration or asset_ctx.get("configuration_id")

    result = rgraph.call_tool("search_candidates", {"budget_left": 4},
                              text=query_text.strip(), version=version,
                              configuration=configuration)
    if asset_ctx and asset_ctx.get("status") == "ok":
        eff_assy = str(asset_ctx.get("effective_assembly_number") or "")
        eff_pos = str(asset_ctx.get("effective_bom_position") or "")
        eff_pn = str(asset_ctx.get("effective_part_number") or "")
        raw_cands = (result[0] or {}).get("candidates") or []
        mismatch = [
            c for c in raw_cands
            if str(c.get("assembly_number") or "") == eff_assy
            and str(c.get("bom_position") or "") == eff_pos
            and str(c.get("part_number") or "") != eff_pn
        ]
        if mismatch and len(mismatch) == len(raw_cands):
            return {
                "status": "clarify",
                "decision": "clarify",
                "verdict_reason": "asset_option_mismatch",
                "document_version_id": (result[0] or {}).get("document_version_id"),
                "candidates": [],
                "constraints": (result[0] or {}).get("constraints") or {},
                "clarification": {
                    "ask": "所查料号 %s 与资产 %s 当前有效装机选件 %s（%s）不一致"
                    % (mismatch[0].get("part_number"), asset_ctx.get("asset_id"),
                       eff_pn, asset_ctx.get("effective_option_code")),
                    "policy": "asset_option_must_match_effective_record",
                },
                "part_numbers": [],
                "position_options": [],
                "asset_context": asset_ctx,
                "tool_calls": [{"tool": c["tool"], "ok": c["ok"]} for c in result[1]],
            }
    payload, calls, ok = result
    if not ok:
        raise WorkbenchRefused("tool_error", "检索工具失败", tool="search_candidates")
    if explicit_slot and len(payload.get("candidates") or []) > 1:
        payload.update(status="clarify", decision="clarify", candidates=[],
                       verdict_reason="slot_not_unique",
                       clarification={"ask": "该装配位号对应多条 BOM 行，请核对版次与证据。",
                                      "policy": "slot_requires_unique_occurrence"})
    return {
        "status": payload.get("status"),
        "decision": payload.get("decision"),
        "verdict_reason": payload.get("verdict_reason"),
        "document_version_id": payload.get("document_version_id"),
        # The graph's tool projection drops each candidate's own
        # document_version_id, but the browser must submit the EDITION THE ROW
        # CAME FROM. Enrich from the raw retrieval result, matched by occurrence.
        "candidates": _with_version(payload.get("candidates") or [],
                                    payload.get("document_version_id")),
        "constraints": payload.get("constraints") or {},
        "clarification": payload.get("clarification"),
        # A clarify response carries NO candidates on purpose -- a listing is
        # browsable, never draftable. The user still has to be able to say which
        # position they mean, so the options are exposed SEPARATELY and are
        # explicitly NOT candidates: choosing one re-runs the case with that
        # position, it does not pre-select a draft line.
        # Part numbers the clarification is about (the retrieve layer keeps them
        # out of "candidates" so nothing looks draftable; it reports them in the
        # clarify payload instead).
        "part_numbers": sorted({c.get("part_number") for c in payload.get("candidates") or []
                                if c.get("part_number")}),
        "position_options": _position_options(payload),
        "asset_context": asset_ctx,
        "tool_calls": [{"tool": c["tool"], "ok": c["ok"]} for c in calls],
    }


@timed("retrieval_ms")
def resolve_row(version=None, assembly_number="", position="", configuration=None,
                principal_id="tech:demo"):
    """Resolve ONE BOM row from (edition, assembly, position). READ-ONLY.

    R09 reacceptance4 P0: F01 supply-the-position used to confirm a row it had
    never read. The page sent {"position": "A023.1", "confirmed_by": ...} and the
    graph picked whatever row retrieval happened to land on; the BOM line, its
    evidence id and the edition id only appeared afterwards, when the page read
    the new draft back. The confirmation was therefore a statement about a row
    nobody had identified at the moment of confirming.

    The browser calls this BEFORE the confirmation and submits what it returns.
    Ambiguity is REFUSED rather than guessed: two rows with the same position in
    the same edition are not the same evidence.
    """
    require_permission(principal_id, "case:observe")
    pos = str(position or "").strip()
    if not pos:
        raise WorkbenchRefused("position_required", "需要位号才能绑定证据")
    rows = bom.records("1=1", (), version, include_text=False)
    match = [r for r in rows if str(r.get("bom_position") or "").strip() == pos]
    if str(assembly_number or "").strip():
        match = [r for r in match
                 if str(r.get("assembly_number") or "").strip()
                 == str(assembly_number).strip()]
    if str(configuration or "").strip():
        # R09 reacceptance5: an explicit configuration must NARROW, and a
        # configuration nothing matches must REFUSE. The previous version only
        # narrowed when the intersection was non-empty, so asking for
        # "630451-0300" quietly returned a row belonging to "630451-0200" -- the
        # read-only evidence step then vouched for a row the real confirmation
        # graph (which rejects the unknown configuration) could never confirm.
        # "Not applicable" is an answer, and it is not the answer "here is your row".
        known = {str(r.get("configuration_id") or "").strip() for r in rows}
        if str(configuration).strip() not in known:
            raise WorkbenchRefused(
                "unknown_configuration",
                "该配置不在本版次内，拒绝按它取证",
                configuration=configuration, position=pos,
                assembly_number=assembly_number,
                known_configurations=sorted(c for c in known if c))
        match = [r for r in match
                 if str(r.get("configuration_id") or "").strip()
                 == str(configuration).strip()]
        if not match:
            raise WorkbenchRefused(
                "row_not_in_configuration",
                "该位号不属于指定配置，拒绝按它取证",
                configuration=configuration, position=pos,
                assembly_number=assembly_number)
    if not match:
        raise WorkbenchRefused(
            "row_not_found", "该版次下找不到这个位号的 BOM 行",
            position=pos, assembly_number=assembly_number,
            resolved_version=evidence.resolve_version(version))
    if len(match) > 1:
        raise WorkbenchRefused(
            "row_ambiguous", "该位号在该版次下不唯一，需要装配或配置进一步限定",
            position=pos, assembly_number=assembly_number,
            candidates=[{"occurrence_id": r.get("occurrence_id"),
                         "assembly_number": r.get("assembly_number"),
                         "configuration_id": r.get("configuration_id")}
                        for r in match])
    rec = match[0]
    return {
        "occurrence_id": rec["occurrence_id"],
        "evidence_id": rec["evidence_id"],
        "document_version_id": rec.get("document_version_id"),
        "part_number": rec["part_number"],
        "bom_position": rec["bom_position"],
        "assembly_number": rec.get("assembly_number"),
        "quantity": rec.get("quantity"),
        "pdf_page": rec.get("pdf_page"),
        "document_id": rec.get("document_id"),
        "configuration_id": rec.get("configuration_id"),
    }


@timed("retrieval_ms")
def bom_rows(assembly_number, version=None, configuration=None, principal_id="tech:demo"):
    """Full BOM page listing for one assembly, with the occurrence identity."""
    require_permission(principal_id, "case:observe")
    data = evidence.full_bom(assembly_number, version)
    lines = []
    for line in data.get("lines") or []:
        lines.append({
            "part_number": line.get("part_number"),
            "bom_position": line.get("bom_position"),
            "quantity": line.get("quantity"),
            "description": line.get("description"),
            "occurrence_id": line.get("occurrence_id"),
            "evidence_id": line.get("evidence_id"),
            "pdf_page": line.get("pdf_page"),
            "document_id": line.get("document_id"),
            "assembly_number": line.get("assembly_number"),
        })
    return {
        "assembly_number": assembly_number,
        "document_version_id": data.get("document_version_id"),
        "row_count": data.get("row_count"),
        "returned": data.get("returned"),
        # R02-D: a truncated listing must SAY it is truncated.
        "complete": data.get("complete"),
        "lines": lines,
    }


@timed("retrieval_ms")
def drawing_page(assembly_number, version=None, principal_id="tech:demo",
                 occurrence_id=None):
    """The assembly drawing sheet, with byte identity and page verdict.

    R09 rework bug #4 (two parts):
      * pass the VERSION-MATCHED PDF explicitly, so a 2003 lookup verifies
        against the 2003 bytes instead of the issue-B file;
      * report the BOM page OF THIS OCCURRENCE, not the assembly's first BOM
        page. F01's A023.1/A025.1 rows live on page 471 while the assembly's
        first BOM page is 469, so preferring the latter jumped to the wrong page.
    """
    require_permission(principal_id, "case:observe")
    pdf = evidence_version_pdf(version)
    located = evidence.locate_drawing_page(assembly_number, version, pdf_path=pdf)
    record = None
    if occurrence_id:
        try:
            record = bom.record_by_occurrence(occurrence_id, version)
        except Exception:
            record = None
    if record and record.get("assembly_number") != located.get("assembly_number"):
        record = None
    hotspots = drawing_hotspots.lookup(located, record, pdf, sources.require_path)
    return dict(_drawing_review(located), **{
        "occurrence_pdf_page": record.get("pdf_page") if record else None,
        "pdf_path": located.get("pdf_path"),
        "hotspots": hotspots,
        "hotspot_status": ("LEADER" if hotspots[0]["leader"] else "LABEL_ONLY") if hotspots else "UNVERIFIED",
    })


def _drawing_review(located):
    return {
        "found": bool(located.get("found")),
        "assembly_number": located.get("assembly_number"),
        "drawing_reference": located.get("drawing_reference"),
        "drawing_reference_source": located.get("drawing_reference_source"),
        "drawing_pdf_page": located.get("drawing_pdf_page"),
        "bom_pdf_page": located.get("bom_pdf_page"),
        "verification": located.get("verification"),
        "reason": located.get("reason"),
        "pdf_sha256": located.get("pdf_sha256"),
        "expected_pdf_sha256": located.get("expected_pdf_sha256"),
        "candidates": located.get("candidates", []),
        "disambiguation": located.get("disambiguation"),
    }


@timed("render_ms")
def leader_preview(occurrence_id, version=None, principal_id="tech:demo",
                   require_demo_permission=True):
    """Candidate leader overlay for ONE bound BOM occurrence. Read-only.

    PR-DRAWING-WORKBENCH: the browser asks for this AFTER selecting a BOM
    record, so the occurrence is already bound. The server-side rules are not
    duplicated here -- permission, source gating, the annotation pin and the
    W3 version check all live in ``partresolver.leader_preview``. This wrapper
    only adds the workbench permission check and guarantees the caller never
    gets an exception instead of an answer.
    """
    require_permission(principal_id, "case:observe")
    # The overlay is drawn ON the original sheet, so it must pass the same
    # public_demo gate that ``render_page`` uses. Acceptance found the preview
    # returned matched geometry while the sheet itself was refused for the same
    # identity -- the overlay leaked a page the user may not see.
    if require_demo_permission:
        try:
            pdf = evidence_version_pdf(version)
            sources.require_path(pdf, "public_demo", "workbench_leader_preview")
        except PermissionError as exc:
            return {
                "status": "refused",
                "reason": "public_demo_not_authorised: %s" % str(exc)[:160],
                "leader": None,
                "bbox": None,
                "overlay_is": "candidate",
            }
    try:
        return leader_preview_mod.preview(
            occurrence_id=occurrence_id, version=version)
    except Exception as exc:  # the UI must get a reason, not a stack trace
        return {
            "status": "refused",
            "reason": "preview_error: %s" % str(exc)[:200],
            "leader": None,
            "bbox": None,
            "overlay_is": "candidate",
        }


def _page_render_gate(version=None):
    """Authorise PDF page rendering for PUBLIC DEMO before any pixel is drawn.

    R09: the owner explicitly authorised public_demo for the catalogue. The gate
    still runs, because "the owner said yes once" must be a registry fact, not an
    assumption baked into the UI. If the permission ever goes back to pending,
    rendering stops here and the UI falls back to the synthetic sheet.
    """
    from partresolver import sources as sources_mod
    pdf = evidence_version_pdf(version)
    sources_mod.require_path(pdf, "public_demo", "workbench_render")
    return pdf


def evidence_version_pdf(version=None):
    """Which PDF file backs a document version.

    R09 rework bug #4: this used to compare the SUBSTRING "2743b9" against
    resolve_version(version). But resolve_version already returns the ID, and the
    guard was written against the raw label ("2003"), so every edition fell
    through to the issue-B PDF. The workbench then opened the WRONG document for
    the 2003 anchors: locate_drawing_page saw a SHA mismatch, refused to locate,
    and the UI fell back while the BOM pager still reported issue-B pages.

    Map by the RECORDED SHA instead of by an ID substring: the SHA is the thing
    the locator verifies, so choosing the file by it cannot drift from the check.
    """
    from partresolver import config as _config
    resolved = evidence.resolve_version(version)
    sha = evidence.version_sha(resolved)
    candidates = [
        (_config.W3_PDF_ISSUE_B, "a0055ae8faea2fba422ee9b195d2305eaef2646fcaf6563bad1a6457a39940c0"),
        (_config.ROOT / "data" / "private" / "tetrapak" / "raw" / "TP-A1-SPC-85603-0106.pdf",
         "5360c5c1f26c80c2ad57d800e5ceb21b5cdd2893648bd80726dc320e0eea0831"),
    ]
    if sha:
        for path, known_sha in candidates:
            if known_sha == sha:
                return path
    # Unknown edition: return the file whose recorded SHA matches, else raise
    # rather than silently falling back to the wrong document.
    raise WorkbenchRefused(
        "unknown_document_version",
        "无法为版次 %r 找到匹配的 PDF（recorded sha=%s）" % (version, str(sha)[:16]))


@timed("render_ms")
def render_page(version=None, page=None, dpi=150, principal_id="tech:demo"):
    """Render ONE real catalogue page to PNG, gated by public_demo permission."""
    require_permission(principal_id, "case:observe")
    if page is None:
        raise WorkbenchRefused("page_required", "需要页号")
    page = int(page)
    if page < 1:
        raise WorkbenchRefused("bad_page", "页号必须为正")
    try:
        from partresolver import sources as sources_mod
        pdf = evidence_version_pdf(version)
        sources_mod.require_path(pdf, "public_demo", "workbench_render")
    except PermissionError as exc:
        raise WorkbenchRefused("public_demo_not_authorised", str(exc)[:200]) from exc
    try:
        import fitz
    except ImportError as exc:
        raise WorkbenchRefused("no_pymupdf", "PyMuPDF 不可用，无法渲染真实页") from exc
    dpi = max(72, min(220, int(dpi)))
    pdf_bytes = pdf.read_bytes()
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        if page > doc.page_count:
            raise WorkbenchRefused("page_out_of_range",
                                   "页号超出范围（共 %d 页）" % doc.page_count)
        sheet = doc[page - 1]
        page_rect = tuple(sheet.rect)
        rotation = sheet.rotation
        rendered = sheet.get_pixmap(dpi=dpi)
        import base64
        png = base64.b64encode(rendered.tobytes("png")).decode("ascii")
    expected_sha = evidence.version_sha(version)
    return {
        "page": page,
        "dpi": dpi,
        "png_base64": png,
        "media_type": "image/png",
        "width": rendered.width,
        "height": rendered.height,
        "page_rect": page_rect,
        "rotation": rotation,
        "pdf_path": str(pdf),
        "pdf_sha256": sha,
        "expected_pdf_sha256": expected_sha,
        "sha_matches": sha == expected_sha,
        "source_id": "DOC:TP-A1-SPC-85603-0106",
    }


@timed("retrieval_ms")
def occurrence_evidence(occurrence_id, version=None, principal_id="tech:demo"):
    """Evidence for ONE occurrence: the identity triple the UI must display."""
    require_permission(principal_id, "case:observe")
    record = bom.record_by_occurrence(occurrence_id, version)
    if record is None:
        raise WorkbenchRefused("occurrence_not_found",
                               "找不到该 occurrence", occurrence_id=occurrence_id)
    return {
        "occurrence_id": record["occurrence_id"],
        "evidence_id": record["evidence_id"],
        "part_number": record["part_number"],
        "bom_position": record["bom_position"],
        "quantity": record["quantity"],
        "pdf_page": record["pdf_page"],
        "document_id": record["document_id"],
        "document_version_id": record.get("document_version_id"),
        "pdf_sha256": record["pdf_sha256"],
        "version_sha": evidence.version_sha(version),
    }


@timed("retrieval_ms")
def product_catalogue(version, configuration, principal):
    require_permission(principal, "case:observe")
    version_id = _product_version(version)
    configurations = relations.configurations(version_id)
    if configuration and configuration not in configurations:
        raise WorkbenchRefused("unknown_configuration", "当前版次没有该配置")
    return {"document_version_id": version_id, "configurations": configurations,
            "assemblies": relations.assemblies_in_configuration(configuration, version_id)
            if configuration else []}


def product_assembly_links(version, configuration, principal):
    catalogue = product_catalogue(version, configuration, principal)
    if not configuration:
        raise WorkbenchRefused("unknown_configuration", "请选择当前版次的有效配置")
    version_id = catalogue["document_version_id"]
    return {"document_version_id": version_id, "configuration": configuration,
            "links": relations.assembly_links(configuration, version_id)}


@timed("retrieval_ms")
def product_drawing_check(assemblies, version, configuration, principal):
    catalogue = product_catalogue(version, configuration, principal)
    requested = list(dict.fromkeys(item.strip() for item in (assemblies or "").split(",") if item.strip()))
    if not 1 <= len(requested) <= 8:
        raise WorkbenchRefused("bad_batch", "请选择 1 至 8 个装配进行核对")
    known = {item["assembly_number"] for item in catalogue["assemblies"]}
    if not known.issuperset(requested):
        raise WorkbenchRefused("unknown_assembly", "待核对装配必须属于当前配置与版次")
    try:
        pdf = _page_render_gate(version)
        located = evidence.locate_drawing_pages(requested, catalogue["document_version_id"], pdf_path=pdf)
    except PermissionError as exc:
        raise WorkbenchRefused("drawing_source_not_authorised", "当前资料未授权审图查页") from exc
    return {"configuration": configuration, "document_version_id": catalogue["document_version_id"],
            "results": [_drawing_review(item) for item in located]}


@timed("retrieval_ms")
def product_bom(assembly, version, configuration, principal):
    require_permission(principal, "case:observe")
    version_id = _product_version(version)
    if not configuration or configuration not in relations.configurations(version_id):
        raise WorkbenchRefused("unknown_configuration", "请选择当前版次的有效配置")
    if not assembly:
        raise WorkbenchRefused("assembly_required", "需要装配号")
    lines = bom.records("o.assembly_number=? AND o.configuration_id=?", (assembly, configuration),
                        version_id)
    return {"assembly_number": assembly, "document_version_id": version_id,
            "row_count": len(lines), "returned": len(lines), "complete": True, "lines": lines}
