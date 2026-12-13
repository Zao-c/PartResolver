# -*- coding: utf-8 -*-
"""Page-level visual fallback: pay for a model only where vectors cannot work.

Why this module exists
----------------------
The catalogue PDFs are not one kind of page. A sampled sweep of the nine
shipped Tetra Pak files found three physically different classes:

  * ruled BOM sheets with a real text layer (fast, exact, free);
  * pure raster scans -- 1176 of 1256 pages in TP-TBA19-EM-81569-0105 carry no
    text layer at all, get_text() returns the empty string;
  * "flattened" sheets whose lettering was converted to vector paths, e.g.
    TP-A1-SPC-85603-0106 p400 prints 82 characters of header text over an
    image covering 61% of the page, while p1 draws 89112 vector objects to
    carry 64 characters.

A pipeline that always runs PyMuPDF returns zero rows on the last two classes,
and it returns them silently: an empty list is indistinguishable from "this
page simply has no BOM". This module makes that difference observable. It
detects the page mode first, leaves the vector chain untouched for clear pages,
and only then downgrades to a visual/OCR engine -- recording which engine ran,
what it cost, and why it ran.

Non-negotiable honesty rule
---------------------------
When no engine is usable (no credential, OCR package not installed) the result
says so: engine="none", degraded=True, rows=[], and a fallback_reason naming
the missing capability. This module never reports a page as "seen" by a model
that was never called.

Configuration
-------------
Every threshold lives in PagePolicy. No numeric literal decides a route, so a
different document family is re-tuned by passing a different policy instead of
editing branches.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import config

# Markdown fence, spelled without a literal backtick so this source stays
# copy-paste safe inside any quoting context.
FENCE = chr(96) * 3

# The engine registry is process-wide and additive: a caller may register a
# local VLM without touching this module.
_ENGINES = {}


# ---------------------------------------------------------------------------
# Policy: every threshold, model, dpi and timeout in one place.
# ---------------------------------------------------------------------------
# Statuses worth retrying. 402 is here deliberately: this provider answers 402
# when it declines to serve a request under load, not only when the balance is
# empty. A page marked "unavailable" for that reason silently drops out of the
# A/B comparison while the account is funded.
RETRYABLE_STATUS = frozenset({402, 429, 502, 503, 504})


@dataclass(frozen=True)
class VisionEngineConfig:
    """Transport and budget for one remote VLM call."""

    model: str = "qwen/qwen2.5-vl-72b-instruct"
    base_url: str = "https://openrouter.ai/api/v1/chat/completions"
    timeout_s: float = 90.0
    # Enough room for a full BOM page, and no more than the key will fund.
    # OpenRouter pre-authorises the WORST-CASE cost of a request (image tokens
    # plus this ceiling) and answers 402 weight_exceeds_budget when that
    # estimate passes the available credit -- even when credit remains.
    # Measured on this host with the table prompt plus a cropped table image:
    # 1100+ is refused, 1000 is served. A dense table still fits inside 1000,
    # and a truncated answer is repaired by parse_model_json rather than lost.
    # Raise PR_VISION_MAX_TOKENS when the key carries a bigger budget.
    max_tokens: int = 1000
    # Upstream rate limits a burst of page calls; retry before declaring failure.
    # 402 stays retryable because the provider also returns it transiently under
    # load (observed alongside genuine budget refusals). The durable fix for the
    # budget variant is the max_tokens ceiling above, not a retry; a page that
    # still fails here is reported as unavailable, never as an empty read.
    retries: int = 3
    retry_backoff_s: float = 4.0
    retry_max_backoff_s: float = 20.0
    temperature: float = 0.0
    # USD per million tokens, used only when the provider omits its own cost.
    price_prompt_usd_per_million: float = 0.35
    price_completion_usd_per_million: float = 1.20
    credentials_provider: str = "openrouter"
    max_rows: int = 300


@dataclass(frozen=True)
class PagePolicy:
    """Routing thresholds. Values come from the sampled page sweep."""

    render_dpi: int = 150
    # A page printing fewer non-space characters than this has no usable text
    # layer. Measured: real BOM sheets print more than 400.
    vector_min_chars: int = 200
    # Raster coverage above which the page is a scan or a pasted image.
    scan_image_ratio: float = 0.35
    # Path objects above which the lettering was very likely flattened.
    dense_path_drawings: int = 2000
    # Ruled-table detection: axis-aligned segments per direction.
    table_rule_lines: int = 12
    # A ruled table carrying fewer characters than this is too dense to read
    # from the text layer alone.
    dense_table_max_chars: int = 600
    # Above this drawing count we stop enumerating segments (cost control).
    max_drawings_inspect: int = 20000
    # Oversized pages: sample path order for shape evidence, but always include
    # every path whose box could contain a long grid rail. Zero disables this pass.
    oversized_sample_paths: int = 512
    oversized_item_budget: int = 4096
    drawing_disambiguation: bool = True
    axis_tolerance_pt: float = 1.0
    drawing_axis_max_slope: float = 0.10
    drawing_min_nonorthogonal_ratio: float = 0.25
    drawing_labeled_min_nonorthogonal_ratio: float = 0.17
    drawing_min_nonorthogonal_area_fraction: float = 0.025
    drawing_max_image_ratio: float = 0.10
    drawing_min_short_labels: int = 6
    drawing_label_max_chars: int = 5
    grid_rule_min_page_fraction: float = 0.075
    grid_min_rails: int = 3
    grid_max_pairs: int = 250_000
    # Table crop: the dense rule band to send instead of the whole page.
    table_crop_min_gap: float = 40.0
    table_crop_min_height: float = 60.0
    table_crop_pad: float = 8.0
    table_crop_min_side: float = 60.0
    engine: VisionEngineConfig = field(default_factory=VisionEngineConfig)


def policy_from_env(base=None):
    """Overlay environment switches on a policy so runs stay reproducible."""
    base = base or PagePolicy()
    engine = replace(
        base.engine,
        model=os.getenv("PR_VISION_MODEL", base.engine.model),
        base_url=os.getenv("PR_VISION_BASE_URL", base.engine.base_url),
        timeout_s=float(os.getenv("PR_VISION_TIMEOUT_S", base.engine.timeout_s)),
        max_tokens=int(os.getenv("PR_VISION_MAX_TOKENS", base.engine.max_tokens)),
    )
    return replace(
        base,
        render_dpi=int(os.getenv("PR_VISION_DPI", base.render_dpi)),
        engine=engine,
    )


# ---------------------------------------------------------------------------
# Page measurement
# ---------------------------------------------------------------------------
def _axis_aligned_counts(drawings, tolerance):
    """Keep the original straight-segment counts for the table candidate gate."""
    horizontal = 0
    vertical = 0
    for item in drawings:
        for line in item.get("items") or ():
            if not line or line[0] != "l":
                continue
            p1, p2 = line[1], line[2]
            dx = abs(p1.x - p2.x)
            dy = abs(p1.y - p2.y)
            if dy <= tolerance and dx > dy:
                horizontal += 1
            elif dx <= tolerance and dy > dx:
                vertical += 1
    return horizontal, vertical


def _has_orthogonal_grid(horizontal, vertical, policy):
    """Find repeated intersections across distinct row and column coordinates."""
    if len(horizontal) * len(vertical) > policy.grid_max_pairs:
        return True  # Beyond the geometry budget, preserve the fallback.
    tolerance = policy.axis_tolerance_pt
    supported_columns = []
    for x, top, bottom in vertical:
        if any(abs(x - column) <= tolerance for column in supported_columns):
            continue
        rows = sorted(y for y, left, right in horizontal
                      if top - tolerance <= y <= bottom + tolerance
                      and left - tolerance <= x <= right + tolerance)
        distinct_rows = []
        for y in rows:
            if not distinct_rows or y - distinct_rows[-1] > tolerance:
                distinct_rows.append(y)
        if len(distinct_rows) >= policy.grid_min_rails:
            supported_columns.append(x)
            if len(supported_columns) >= policy.grid_min_rails:
                return True
    return False


def _drawing_features(drawings, blocks, rect, policy):
    """Separate angled/curved CAD primitives from connected table rails."""
    horizontal, vertical, angled_bounds = [], [], []
    diagonal = curved = orthogonal = 0
    tolerance = policy.axis_tolerance_pt
    min_length = min(rect.width, rect.height) * policy.grid_rule_min_page_fraction

    def add_edge(a, b):
        nonlocal orthogonal, diagonal
        dx, dy = abs(a.x - b.x), abs(a.y - b.y)
        if dx and dy <= min(tolerance, dx * policy.drawing_axis_max_slope):
            orthogonal += 1
            if dx >= min_length:
                horizontal.append(((a.y + b.y) / 2, min(a.x, b.x), max(a.x, b.x)))
        elif dy and dx <= min(tolerance, dy * policy.drawing_axis_max_slope):
            orthogonal += 1
            if dy >= min_length:
                vertical.append(((a.x + b.x) / 2, min(a.y, b.y), max(a.y, b.y)))
        elif dx or dy:
            diagonal += 1

    for path in drawings:
        nonorthogonal_before = diagonal + curved
        for item in path["items"]:
            if item[0] == "l":
                add_edge(item[1], item[2])
            elif item[0] in ("re", "qu"):
                shape = item[1]
                corners = ((shape.tl, shape.tr, shape.br, shape.bl) if item[0] == "re"
                           else (shape.ul, shape.ur, shape.lr, shape.ll))
                for a, b in zip(corners, corners[1:] + corners[:1]):
                    add_edge(a, b)
            elif item[0] == "c":
                curved += 1
        if diagonal + curved > nonorthogonal_before:
            angled_bounds.append(path["rect"])

    area_fraction = 0.0
    if angled_bounds:
        width = max(box.x1 for box in angled_bounds) - min(box.x0 for box in angled_bounds)
        height = max(box.y1 for box in angled_bounds) - min(box.y0 for box in angled_bounds)
        area_fraction = width * height / max(1.0, rect.width * rect.height)

    # Single short text lines are a proxy for callout numbers. Numbers inside
    # multi-line blocks are less specific and do not contribute.
    short_labels = 0
    for block in blocks:
        lines = block.get("lines") or ()
        if len(lines) == 1:
            label = "".join(span.get("text", "") for span in lines[0]["spans"]).strip()
            if len(label) <= policy.drawing_label_max_chars and re.fullmatch(r"[A-Z]?\d+(?:\.\d+)?", label):
                short_labels += 1
    return {
        "diagonal_segments": diagonal,
        "curve_segments": curved,
        "nonorthogonal_ratio": (diagonal + curved) / max(1, orthogonal + diagonal + curved),
        "nonorthogonal_area_fraction": area_fraction,
        "short_labels": short_labels,
        "orthogonal_grid": _has_orthogonal_grid(horizontal, vertical, policy),
    }


def _oversized_drawing_features(drawings, blocks, rect, policy):
    count = len(drawings)
    sample_size = min(policy.oversized_sample_paths, policy.max_drawings_inspect, count)
    if sample_size <= 0:
        return {}
    sample = {i * count // sample_size for i in range(sample_size)}
    min_rail = min(rect.width, rect.height) * policy.grid_rule_min_page_fraction
    selected = []
    items = 0
    for index, path in enumerate(drawings):
        box = path["rect"]
        if index not in sample and max(box.width, box.height) < min_rail:
            continue
        items += len(path["items"])
        if len(selected) >= policy.max_drawings_inspect or items > policy.oversized_item_budget:
            return {"oversized_geometry_complete": False}
        selected.append(path)
    # Overview drawings often put callout numbers in a single printed legend.
    # Count distinct numbered descriptions, independently of isolated callouts.
    legend_labels = set()
    for block in blocks:
        for line in block.get("lines", ()):
            label = "".join(span["text"] for span in line["spans"]).strip()
            match = re.fullmatch(r"(\d+)\s+[-–—]\s+[^\W\d_].*", label)
            if match and len(match[1]) <= policy.drawing_label_max_chars:
                legend_labels.add(match[1])
    return {
        **_drawing_features(selected, blocks, rect, policy),
        "legend_labels": len(legend_labels),
        "oversized_geometry_complete": True,
        "inspected_paths": len(selected),
        "inspected_items": items,
    }


def inspect_page_mode(target, page_number=None, policy=None):
    """Measure ONE page and decide vector_fast vs vision_fallback.

    ``target`` is a fitz page, or a fitz document plus ``page_number``
    (1-based, matching the printed PDF page numbering used everywhere else).

    Returns a plain dict so the decision is loggable and diffable.
    """
    policy = policy or PagePolicy()
    page = _as_page(target, page_number)
    rect = page.rect
    area = max(abs(rect.width * rect.height), 1.0)

    raw_text = page.get_text("text") or ""
    chars = len("".join(raw_text.split()))
    blocks = (page.get_text("dict") or {}).get("blocks") or []

    image_area = 0.0
    image_count = 0
    for info in page.get_image_info() or ():
        image_count += 1
        clipped = _clip(info.get("bbox"), rect)
        if clipped is not None:
            image_area += abs(clipped.width * clipped.height)
    image_ratio = min(image_area / area, 1.0)

    drawings = page.get_drawings() or []
    drawing_count = len(drawings)
    if drawing_count <= policy.max_drawings_inspect:
        hlines, vlines = _axis_aligned_counts(drawings, policy.axis_tolerance_pt)
    else:
        # Enumerating tens of thousands of segments is pure cost: the page is
        # already known to be path-dense.
        hlines = vlines = policy.max_drawings_inspect

    row_tokens = 0
    for block in blocks:
        for line in block.get("lines") or ():
            for span in line.get("spans") or ():
                text = (span.get("text") or "").strip()
                if text and (PART_NUMBER_RE.match(text) or POSITION_RE.match(text)):
                    row_tokens += 1

    metrics = {
        "chars": chars,
        "row_tokens": row_tokens,
        "blocks": len(blocks),
        "images": image_count,
        "image_ratio": round(image_ratio, 4),
        "image_ratio_pct": round(image_ratio * 100, 1),
        "drawings": drawing_count,
        "hlines": hlines,
        "vlines": vlines,
        "page_area_pt2": round(area, 1),
        "text_preview": raw_text.strip()[:160],
    }
    if (policy.drawing_disambiguation and _rule_dense_ruled_table(metrics, policy)
            and metrics["image_ratio"] <= policy.drawing_max_image_ratio
            and not _rule_heavy_raster(metrics, policy)
            and not _rule_flattened_lettering(metrics, policy)):
        if drawing_count <= policy.max_drawings_inspect:
            metrics.update(_drawing_features(drawings, blocks, rect, policy))
        else:
            metrics.update(_oversized_drawing_features(drawings, blocks, rect, policy))
    kind, route, reason = classify_page(metrics, policy)
    metrics.update(page_kind=kind, route_mode=route, route_reason=reason)
    return metrics


def _clip(bbox, rect):
    if not bbox:
        return None
    import fitz

    clipped = fitz.Rect(bbox) & rect
    return None if clipped.is_empty else clipped


def _as_page(target, page_number):
    if hasattr(target, "get_text"):
        return target
    if not hasattr(target, "load_page"):
        raise TypeError("expected a fitz page or document, got %r" % type(target))
    if page_number is None:
        raise ValueError("page_number is required when target is a document")
    return target.load_page(page_number - 1)


def _rule_no_text_layer(m, p):
    """A scan: nothing extractable AND a raster covering the sheet."""
    return m["chars"] < p.vector_min_chars and m["image_ratio"] >= p.scan_image_ratio


def _rule_flattened_lettering(m, p):
    """Lettering converted to path objects: text gone, geometry exploded."""
    return m["chars"] < p.vector_min_chars and m["drawings"] >= p.dense_path_drawings


def _rule_heavy_raster(m, p):
    """Text present but mostly an embedded picture (pasted drawing)."""
    return m["image_ratio"] >= p.scan_image_ratio


def _rule_dense_ruled_table(m, p):
    """A ruled grid the text layer cannot serve.

    The first version of this rule fired on character count alone, and the
    measured consequence was a regression: TP-A1-SPC-85603-0106 p35 is a
    perfectly good BOM page -- 12 part numbers on 94/70 rules -- but it prints
    fewer than 600 characters, so the router demoted it to the model and the
    row count fell from 21 to 9. A big table is not a broken table.

    The question that actually matters is whether the vector chain can get a
    row out of the grid, so the rule now requires zero row tokens. A grid with
    findable text stays on the free path; a grid without it is a picture of a
    table and belongs to the visual engine.
    """
    return (m["hlines"] >= p.table_rule_lines and m["vlines"] >= p.table_rule_lines
            and m["chars"] < p.dense_table_max_chars
            and m.get("row_tokens", 0) == 0)


def _rule_sparse_text(m, p):
    """Header only: the sheet body never made it into the text layer."""
    return m["chars"] < p.vector_min_chars


def _rule_engineering_drawing(m, p):
    if (not p.drawing_disambiguation or m.get("orthogonal_grid") is not False
            or m["image_ratio"] > p.drawing_max_image_ratio):
        return False
    threshold = (p.drawing_labeled_min_nonorthogonal_ratio
                 if max(m["short_labels"], m.get("legend_labels", 0)) >= p.drawing_min_short_labels
                 else p.drawing_min_nonorthogonal_ratio)
    return (_rule_dense_ruled_table(m, p) and m["nonorthogonal_ratio"] >= threshold
            and m["nonorthogonal_area_fraction"] >= p.drawing_min_nonorthogonal_area_fraction)


# Ordered rules. First match wins; the final entry is unconditional. Each entry
# is (page_kind, predicate, route, reason-template), so a new document family
# is one tuple rather than a new branch inside a decision function.
ROUTING_RULES = (
    ("raster_scan", _rule_no_text_layer, "vision_fallback",
     "no_text_layer: %(chars)d chars under a raster covering %(image_ratio_pct).0f%%"),
    ("flattened_vector", _rule_flattened_lettering, "vision_fallback",
     "lettering_flattened: %(chars)d chars but %(drawings)d vector objects"),
    ("heavy_raster", _rule_heavy_raster, "vision_fallback",
     "image_dominant: raster covers %(image_ratio_pct).0f%% of the page"),
    ("engineering_drawing", _rule_engineering_drawing, "vector_fast",
     "engineering_drawing: nonorthogonal ratio %(nonorthogonal_ratio).3f, "
     "nonorthogonal area fraction %(nonorthogonal_area_fraction).3f, no coherent grid"),
    ("complex_table", _rule_dense_ruled_table, "vision_fallback",
     "dense_ruled_table: %(hlines)d h / %(vlines)d v rules for %(chars)d chars"),
    ("sparse_text", _rule_sparse_text, "vision_fallback",
     "sparse_text: only %(chars)d characters extractable"),
    ("vector_text", lambda m, p: True, "vector_fast",
     "vector_text: %(chars)d chars over %(blocks)d blocks"),
)


def classify_page(metrics, policy):
    """Apply ROUTING_RULES in order and return (page_kind, route, reason)."""
    for kind, predicate, route, template in ROUTING_RULES:
        if predicate(metrics, policy):
            return kind, route, template % metrics
    raise AssertionError("ROUTING_RULES must end with an unconditional entry")


# ---------------------------------------------------------------------------
# Engine layer: an abstract adapter plus an explicit registry.
# ---------------------------------------------------------------------------
class EngineResult(object):
    """One engine answer, including whether the engine actually looked."""

    def __init__(self, engine, outcome, rows=None, text="", confidence=None,
                 tokens=None, cost_usd=0.0, fallback_reason=None, raw=None):
        self.engine = engine
        self.outcome = outcome
        self.rows = rows or []
        self.text = text or ""
        self.confidence = confidence
        self.tokens = tokens or {"prompt": 0, "completion": 0, "total": 0}
        self.cost_usd = cost_usd
        self.fallback_reason = fallback_reason
        self.raw = raw

    @property
    def degraded(self):
        return self.outcome != "ok"

    def as_dict(self):
        return {
            "engine": self.engine,
            "outcome": self.outcome,
            "row_count": len(self.rows),
            "text_chars": len(self.text),
            "confidence": self.confidence,
            "tokens": self.tokens,
            "cost_usd": round(self.cost_usd, 6),
            "fallback_reason": self.fallback_reason,
        }


class Engine(object):
    """Adapter contract. An engine either reads the page or says it cannot."""

    name = "abstract"
    kind = "abstract"

    def available(self):
        raise NotImplementedError

    def unavailable_reason(self):
        return None

    def analyze(self, image_png, page_number, policy, table_mode=False,
                crop_rect=None, source_status="pending"):
        raise NotImplementedError


class OpenRouterVLMEngine(Engine):
    """qwen2.5-vl-72b through OpenRouter.

    The local shell exports HTTP(S)_PROXY; httpx honours those variables and
    then fails with InvalidURL against this endpoint. trust_env=False is part
    of the engine contract here, not a tuning knob.
    """

    kind = "vlm"

    def __init__(self, engine_config=None):
        self.config = engine_config or VisionEngineConfig()
        self.name = "openrouter:" + self.config.model

    def _api_key(self):
        env_key = os.getenv("PR_VISION_API_KEY")
        if env_key:
            return env_key
        path = Path(os.getenv("PR_CREDENTIALS_PATH")
                    or str(config.repo_root() / "API_KEY" / "credentials.json"))
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            return data["providers"][self.config.credentials_provider]["api_key"]
        except (OSError, KeyError, ValueError, TypeError):
            return None

    def available(self):
        return bool(self._api_key())

    def unavailable_reason(self):
        """Only report a missing credential when the credential is missing.

        The earlier form returned this string unconditionally, which made the
        engine permanently "unavailable" while available() said otherwise --
        the fallback then reported no_engine_available on a usable host.
        """
        if self._api_key():
            return None
        return ("credential_missing: providers.%s.api_key not found"
                % self.config.credentials_provider)

    def analyze(self, image_png, page_number, policy, table_mode=False,
                crop_rect=None, source_status=None):
        """Send one page image. ``source_status=None`` is LEGACY compatibility.

        This engine is a transport adapter, not a policy layer. Production
        paths must never rely on this None-means-approved branch:

          * ``analyze_page`` (the page entry point) defaults to the strict
            "pending", so a caller that states nothing is refused;
          * ``analyze_document`` (the document entry point) resolves the real
            ``permissions.model_processing`` value from the source registry and
            passes it through; an unresolvable document becomes "unknown",
            which the gate refuses;
          * ``run_p2_vision_eval.py`` decides between "pending" and the
            registry value from its ``--allow-remote-vision`` flag.

        The None-means-approved branch exists only because two existing
        transport tests drive this engine directly without a source status and
        assert that a request really leaves:
        ``test_model_routing_and_egress.py::test_approved_source_still_reaches_every_transport``
        and ``::test_vision_array_content_degrades_instead_of_raising``.
        Changing this default is a product decision about those tests, not a
        hardening fix -- so it stays here, named, rather than being re-derived
        by each future caller.
        """
        import httpx

        if source_status is None:
            # LEGACY ONLY. No production path reaches here with None.
            source_status = "approved"
        allowed, reason = check_egress_allowed("vision", source_status)
        if not allowed:
            # Refused before the image is even encoded: zero bytes leave here.
            return EngineResult(self.name, reason,
                                fallback_reason="egress_refused: " + reason)
        key = self._api_key()
        if not key:
            return EngineResult(self.name, "unavailable",
                                fallback_reason=self.unavailable_reason())

        body = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": (build_table_prompt(page_number, self.config.max_rows)
                                 if table_mode else
                                 build_prompt(page_number, self.config.max_rows))},
                {"type": "image_url", "image_url": {"url": _data_url(image_png)}},
            ]}],
        }
        trust_env = not self.config.base_url.startswith(("http://127.0.0.1", "http://localhost", "http://[::1]"))
        try:
            with httpx.Client(trust_env=trust_env, timeout=self.config.timeout_s) as client:
                response = client.post(
                    self.config.base_url,
                    headers={"Authorization": "Bearer " + key,
                             "Content-Type": "application/json"},
                    json=body,
                )
        except Exception as exc:  # a transport failure is an outcome, not a crash
            return EngineResult(self.name, "transport_error",
                                fallback_reason="%s: %s" % (type(exc).__name__, exc))

        if response.status_code != 200:
            retryable = response.status_code in RETRYABLE_STATUS
            if retryable and self.config.retries > 0:
                attempt = 0
                delay = self.config.retry_backoff_s
                if response.status_code == 402:
                    try:
                        delay = max(delay, float(response.headers.get("Retry-After") or 0))
                    except (TypeError, ValueError):
                        delay = max(delay, self.config.retry_max_backoff_s)
                while attempt < self.config.retries and retryable:
                    time.sleep(delay)
                    attempt += 1
                    try:
                        with httpx.Client(trust_env=trust_env,
                                          timeout=self.config.timeout_s) as client:
                            response = client.post(
                                self.config.base_url,
                                headers={"Authorization": "Bearer " + key,
                                         "Content-Type": "application/json"},
                                json=body,
                            )
                    except Exception as exc:
                        return EngineResult(self.name, "transport_error",
                                            fallback_reason="%s: %s" % (type(exc).__name__, exc))
                    retryable = response.status_code in RETRYABLE_STATUS
                    delay = min(delay * 2, self.config.retry_max_backoff_s)
            if response.status_code != 200:
                return EngineResult(self.name, "http_%d" % response.status_code,
                                    fallback_reason="provider returned %d: %s"
                                    % (response.status_code, response.text[:200]))

        try:
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
            usage = payload.get("usage") or {}
        except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
            return EngineResult(self.name, "malformed_response",
                                fallback_reason="response shape unexpected: %s" % exc)
        if not isinstance(content, str):
            # Some providers answer with content parts (a list) or null. That is
            # an unreadable answer, and it must degrade instead of raising.
            return EngineResult(self.name, "malformed_response",
                                fallback_reason="content was %s, not text"
                                % type(content).__name__)
        if not isinstance(usage, dict):
            usage = {}

        parsed = parse_model_json(content)
        tokens = {
            "prompt": int(usage.get("prompt_tokens") or 0),
            "completion": int(usage.get("completion_tokens") or 0),
        }
        tokens["total"] = tokens["prompt"] + tokens["completion"]
        cost = usage.get("cost")
        if not isinstance(cost, (int, float)):
            cost = (tokens["prompt"] * self.config.price_prompt_usd_per_million
                    + tokens["completion"] * self.config.price_completion_usd_per_million) / 1e6

        if parsed is None:
            return EngineResult(self.name, "invalid_json", text=content or "",
                                tokens=tokens, cost_usd=float(cost),
                                fallback_reason="model text was not parseable JSON")

        if table_mode:
            rows = normalize_table_rows(parsed, self.config.max_rows)
        else:
            rows = normalize_rows(parsed.get("rows") or [], self.config.max_rows)

        return EngineResult(
            self.name, "ok",
            rows=rows,
            text=str(parsed.get("page_text") or ""),
            confidence=_clamp_confidence(parsed.get("confidence")),
            tokens=tokens, cost_usd=float(cost), raw=parsed,
        )


class OcrEngine(Engine):
    """Placeholder for a local OCR stack that this host does not ship.

    pytesseract and docling are absent from the interpreter. Rather than
    silently claiming a read, availability() probes the package and its
    binary, and a missing stack becomes an explicit unavailable outcome
    carrying the reason -- so the evaluator reports "fallback not available"
    instead of a suspiciously empty success.
    """

    kind = "ocr"

    def __init__(self, module_name, binary=None):
        self.module_name = module_name
        self.binary = binary
        self.name = "ocr:" + module_name

    def unavailable_reason(self):
        if importlib.util.find_spec(self.module_name) is None:
            return "ocr_unavailable: python package %r is not installed" % self.module_name
        if self.binary:
            from shutil import which

            if which(self.binary) is None:
                return "ocr_unavailable: binary %r not found on PATH" % self.binary
        return None

    def available(self):
        return self.unavailable_reason() is None

    def analyze(self, image_png, page_number, policy, table_mode=False,
                crop_rect=None):
        reason = self.unavailable_reason()
        if reason:
            return EngineResult(self.name, "unavailable", fallback_reason=reason)
        # A real local OCR integration lands here. No page is ever claimed as
        # read on a host where the stack is absent, which is the point.
        return EngineResult(self.name, "unavailable",
                            fallback_reason="ocr_unavailable: adapter has no extraction path")


def register_engine(engine):
    """Add an engine to the process-wide registry; returns it for chaining."""
    _ENGINES[engine.name] = engine
    return engine


def get_engine(name):
    return _ENGINES.get(name)


def registered_engines():
    return dict(_ENGINES)


def default_engine_chain(policy=None):
    """Ordered engines: the real VLM first, then the OCR placeholders."""
    policy = policy or PagePolicy()
    return [
        register_engine(OpenRouterVLMEngine(policy.engine)),
        register_engine(OcrEngine("pytesseract", binary="tesseract")),
        register_engine(OcrEngine("docling")),
    ]


def available_engines(chain=None):
    chain = chain if chain is not None else default_engine_chain()
    return [engine.name for engine in chain if engine.available()]


# ---------------------------------------------------------------------------
# Prompt + parsing
# ---------------------------------------------------------------------------
PROMPT_TEMPLATE = """You are reading one page of an industrial spare-parts / technical document.

Transcribe the page as structured data. Never guess a value that is not printed.

Return ONE JSON object and nothing else:
{
  "layout": "bom_table" | "spec_table" | "drawing" | "text" | "other",
  "confidence": <0.0-1.0, how certain you are that the transcription is complete>,
  "page_text": "<all visible text, line-ordered>",
  "rows": [
    {"position": "<pos/位号 or empty>",
     "part_number": "<料号, e.g. 630451-0200, or empty>",
     "quantity": "<qty or empty>",
     "unit": "<unit or empty>",
     "description": "<description or empty>",
     "page_no": "<page-reference column or empty>"}
  ]
}

Rules:
- One object in "rows" per printed table line. If the page shows no table, return "rows": [].
- Copy values character by character; keep hyphens and dots exactly as printed.
- Never invent a part number. If a cell is unreadable, use an empty string.
- If the page is a drawing or an illustration, describe it in "page_text" and return "rows": [].
- If the page is unreadable noise (damaged scan, smeared bitmap), set "layout": "illegible",
  describe that in one short sentence, and return "rows": []. Do NOT transcribe noise character by character.
- Keep "page_text" under 800 characters; summarise rather than paste.
- This is page <PAGE>. Return at most <MAX_ROWS> rows."""


def build_prompt(page_number, max_rows):
    """The one prompt the visual engine sends. Page number lets it self-locate.

    Placeholders are <PAGE>/<MAX_ROWS> rather than str.format fields because
    the template itself is a JSON example: braces there are literal.
    """
    return (PROMPT_TEMPLATE
            .replace("<PAGE>", str(page_number))
            .replace("<MAX_ROWS>", str(max_rows)))


_JSON_OBJECT = re.compile(r"\{.*\}", re.S)


def parse_model_json(content):
    """Tolerant JSON extraction: models wrap JSON in fences or in prose."""
    if not content:
        return None
    text = content.strip()
    if text.startswith(FENCE):
        text = text[len(FENCE):]
        if text.startswith("json"):
            text = text[4:]
        end = text.rfind(FENCE)
        if end > 0:
            text = text[:end]
        text = text.strip()
    candidates = [text]
    match = _JSON_OBJECT.search(text)
    if match:
        candidates.append(match.group(0))
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed

    # A model that runs out of tokens leaves the object unterminated. Salvaging
    # the readable prefix keeps the rows it did emit, and the caller is told the
    # payload was repaired rather than complete.
    repaired = repair_truncated_json(candidates[0]) if candidates else None
    if repaired is None:
        return None
    repaired["_repaired"] = True
    return repaired


def repair_truncated_json(text):
    """Salvage the readable prefix of an object the model ran out of tokens in.

    The previous version searched backwards for the last '}' and appended one.
    Measured against four real truncation shapes it recovered none of them: a
    cut almost always lands inside a row of "rows", after an '[' and before its
    ']', so there is no trailing '}' to reuse -- rfind fell back to a '}' in an
    earlier field and the rebuilt text was still invalid.

    This walks once and remembers every point where the text is at a legal
    element boundary (just after ',' or a closing bracket at depth >= 1),
    keeping the bracket stack at that point. Then it tries those candidates
    from the last one backwards, closing whatever was still open. First parse
    that succeeds wins, so the rows before the tear are kept and the torn one
    is dropped.
    """
    if not text or not text.startswith("{"):
        return None

    stack = []
    candidates = []
    in_string = False
    escaped = False
    for index, character in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif character == chr(92):
                escaped = True
            elif character == chr(34):
                in_string = False
            continue
        if character == chr(34):
            in_string = True
        elif character in "{[":
            stack.append(character)
        elif character in "}]":
            if stack:
                stack.pop()
            if stack:
                candidates.append((index + 1, tuple(stack)))
        elif character == "," and stack:
            candidates.append((index, tuple(stack)))

    if not stack:
        return None

    for cut, open_at_cut in reversed(candidates):
        closing = "".join("]" if opener == "[" else "}" for opener in reversed(open_at_cut))
        try:
            parsed = json.loads(text[:cut] + closing)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


ROW_FIELDS = ("position", "part_number", "quantity", "unit", "description", "page_no")


def normalize_rows(raw_rows, max_rows):
    """Coerce model rows into the fixed field set; drop objects with nothing."""
    rows = []
    for item in list(raw_rows)[:max_rows]:
        if not isinstance(item, dict):
            continue
        row = {key: str(item.get(key) or "").strip() for key in ROW_FIELDS}
        if any(row[key] for key in ROW_FIELDS):
            rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Table mode: a grid the BOM prompt cannot express
# ---------------------------------------------------------------------------
# The BOM prompt asks for part_number/quantity/description. A POSITION SUMMARY
# sheet prints "Sheet | Position | Sheet" -- no part numbers at all -- so the
# general prompt correctly answers rows=[] while a human plainly sees a table.
# That is a prompt-shape limit, not a vision limit, and the measured cost was a
# page the vector chain cannot read (66 chars) and the model declined to
# structure, even though its picture holds ~25 rows.
#
# The trigger is a page property, never a file name: ruled grid present AND no
# row token recoverable from the text layer. Anything that satisfies it gets
# asked as a table.
TABLE_PROMPT_TEMPLATE = """You are reading one page of an industrial technical document.

This page contains a scanned or rasterised TABLE. Read the table cell by cell.

Return ONE JSON object and nothing else:
{
  "layout": "table" | "drawing" | "text" | "other",
  "title": "<the table's own heading, or empty>",
  "confidence": <0.0-1.0>,
  "columns": ["<header 1>", "<header 2>", "..."],
  "rows": [["<cell 1>", "<cell 2>", "..."]],
  "row_count": <number of data rows you actually read>
}

Rules:
- "rows" is a list of lists, one inner list per printed table line, in order.
- Read every readable line; do not stop after the first few.
- Copy cell text character by character. Keep colons, dots and hyphens exactly.
- Leave a cell as "" when it is blank on the page. Never invent a value.
- If the page is a drawing with no table, return "rows": [], "row_count": 0.
- This is page <PAGE>. Return at most <MAX_ROWS> rows."""


def build_table_prompt(page_number, max_rows):
    """Prompt for grid pages. Same <PLACEHOLDER> convention as build_prompt."""
    return (TABLE_PROMPT_TEMPLATE
            .replace("<PAGE>", str(page_number))
            .replace("<MAX_ROWS>", str(max_rows)))


def table_crop_rect(page, metrics, policy):
    """The region of the page that holds the ruled grid, or None.

    Measured history, because two simpler heuristics both failed here:
      * sending the whole page: the illustration dominates and the model
        answered layout="drawing", rows=[] on a legible 26-row table;
      * taking the min/max of every rule line: the table's left half was
        clipped while an unrelated circuit diagram was pulled in, and the
        model again read no table.

    On this sheet the table is its own embedded raster rectangle: the grid is
    inside an image whose bbox is [56.5, 438.4, 198.2, 749.6], separate from
    the circuit diagram beside it. So the crop is the image region that
    carries rules, which is a page property and works for any sheet laid out
    the same way.
    """
    if not looks_like_table_grid(metrics, policy):
        return None
    import fitz

    rules_y, rules_x = _rule_positions(page)
    if len(rules_y) < policy.table_rule_lines or len(rules_x) < policy.table_rule_lines:
        return None

    page_rect = page.rect
    best = None
    for info in page.get_image_info() or ():
        rect = _clip(info.get("bbox"), page_rect)
        if rect is None:
            continue
        if rect.width < policy.table_crop_min_side or rect.height < policy.table_crop_min_side:
            continue
        inside = sum(1 for y in rules_y if rect.y0 <= y <= rect.y1)
        inside += sum(1 for x in rules_x if rect.x0 <= x <= rect.x1)
        if inside < policy.table_rule_lines:
            continue
        score = inside / max(float(rect.width * rect.height), 1.0)
        if best is None or score > best[0]:
            best = (score, rect)

    if best is not None:
        rect = best[1]
    else:
        # No raster of its own: fall back to the bounds of the rules.
        rect = fitz.Rect(min(rules_x), min(rules_y), max(rules_x), max(rules_y))

    if rect.is_empty or rect.height < policy.table_crop_min_height:
        return None
    pad = policy.table_crop_pad
    return fitz.Rect(max(page_rect.x0, rect.x0 - pad),
                     max(page_rect.y0, rect.y0 - pad),
                     min(page_rect.x1, rect.x1 + pad),
                     min(page_rect.y1, rect.y1 + pad))


def _rule_positions(page):
    """Horizontal and vertical rule coordinates, de-duplicated into lines."""
    ys, xs = [], []
    for item in page.get_drawings() or ():
        for line in item.get("items") or ():
            if not line or line[0] != "l":
                continue
            p1, p2 = line[1], line[2]
            if abs(p1.y - p2.y) <= 1.0:
                ys.append(min(p1.y, p2.y))
            elif abs(p1.x - p2.x) <= 1.0:
                xs.append(min(p1.x, p2.x))
    return ys, xs


def _cluster_positions(values, tolerance):
    """Collapse near-identical coordinates into one line position each.

    A ruled table re-strokes the same separator once per row, so the raw list
    holds dozens of copies a fraction of a point apart. Clustering gives the
    columns the eye sees.
    """
    clusters = []
    for value in sorted(values):
        if clusters and value - clusters[-1][-1] <= tolerance:
            clusters[-1].append(value)
        else:
            clusters.append([value])
    return [sum(cluster) / len(cluster) for cluster in clusters]


def _dense_band(values, max_gap):
    """Longest run of positions whose consecutive gaps stay under max_gap."""
    best = None
    start = previous = values[0]
    for value in values[1:]:
        if value - previous > max_gap:
            if best is None or (previous - start) > (best[1] - best[0]):
                best = (start, previous)
            start = value
        previous = value
    if best is None or (previous - start) > (best[1] - best[0]):
        best = (start, previous)
    return best


def looks_like_table_grid(metrics, policy):
    """True when the page shows a ruled grid the text layer cannot serve.

    Requires BOTH conditions on purpose. Rules alone are everywhere (drawing
    frames, title-block boxes); a page that still yields row tokens does not
    need the table prompt, and sending it there would trade a reliable vector
    answer for a model guess.
    """
    return (metrics["hlines"] >= policy.table_rule_lines
            and metrics["vlines"] >= policy.table_rule_lines
            and metrics.get("row_tokens", 0) == 0)


# A header names the column it controls. The mapping is the only place that
# knows these words, so a new document family adds a synonym, not a branch.
COLUMN_SYNONYMS = (
    ("position", ("position", "pos", "pos.", "designation", "ref", "reference",
                  "item", "位号")),
    ("part_number", ("part number", "part no", "partno", "part", "material",
                     "料号", "件号")),
    ("quantity", ("qty", "quantity", "amount", "数量")),
    ("unit", ("unit", "uom", "un", "单位")),
    ("description", ("description", "designation text", "name", "描述", "名称")),
    ("page_no", ("page", "page no", "sheet", "页码", "页")),
)


def _column_roles(columns):
    """Map column index -> ROW_FIELD name, honouring the printed headers."""
    roles = {}
    for index, header in enumerate(columns):
        text = str(header or "").strip().lower()
        if not text:
            continue
        for field, synonyms in COLUMN_SYNONYMS:
            if field in roles.values():
                continue
            if text in synonyms or any(text.startswith(s) for s in synonyms if len(s) > 2):
                roles[index] = field
                break
    return roles


def normalize_table_rows(payload, max_rows):
    """Turn {columns, rows[[]]} into the same row dicts the BOM path returns.

    A table whose headers match no known field (a POSITION SUMMARY prints three
    columns called Sheet/Position/Sheet) still has to be reportable, so every
    row keeps its raw cells in "cells" and a readable join in "text". Dropping
    those rows because they lack a part number would hide exactly the content
    the fallback was invoked to recover.
    """
    columns = [str(column or "").strip() for column in (payload.get("columns") or [])]
    raw_rows = payload.get("rows") or []
    roles = _column_roles(columns)

    rows = []
    for item in list(raw_rows)[:max_rows]:
        if isinstance(item, dict):
            cells = [str(item.get(column) or "").strip() for column in columns]
            if not any(cells):
                cells = [str(value or "").strip() for value in item.values()]
        elif isinstance(item, (list, tuple)):
            cells = [str(cell or "").strip() for cell in item]
        else:
            continue
        if not any(cells):
            continue
        row = dict.fromkeys(ROW_FIELDS, "")
        for index, field in roles.items():
            if index < len(cells):
                row[field] = cells[index]
        row["cells"] = cells
        row["text"] = " | ".join(cell for cell in cells if cell)
        if row["text"] or any(row[field] for field in ROW_FIELDS):
            rows.append(row)
    return rows


def _clamp_confidence(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, number))


def _data_url(image_png):
    return "data:image/png;base64," + base64.b64encode(image_png).decode("ascii")


# ---------------------------------------------------------------------------
# Runtime observation
# ---------------------------------------------------------------------------
def _observability():
    """Import lazily so this module stays usable outside the backend package."""
    try:
        from runtime import observability
    except ImportError:
        return None
    return observability


def render_page_png(page, dpi, clip=None):
    """Rasterise one page, or one clip of it, for the visual engine.

    The clip keyword is passed only when a crop exists: a duck-typed page
    double (and any older adapter that mirrors PyMuPDF partially) exposes
    get_pixmap(dpi) alone, and adding an unused keyword broke that contract
    once already.
    """
    observability = _observability()
    if observability is not None:
        with observability.stage("render_ms"):
            return _pixmap_bytes(page, dpi, clip)
    return _pixmap_bytes(page, dpi, clip)


def _pixmap_bytes(page, dpi, clip):
    if clip is None:
        return page.get_pixmap(dpi=dpi).tobytes("png")
    return page.get_pixmap(dpi=dpi, clip=clip).tobytes("png")


# The registry the whole authorisation model rests on. This module reads only
# the one permission that governs model egress; nothing else here is quoted.
SOURCE_REGISTRY_FILENAME = "source_registry.synthetic.json"
# The status that means "nobody told me". The gate already refuses it, so a
# lookup that cannot prove authorisation degrades into a refusal instead of
# raising into a caller that would have swallowed the error.
UNKNOWN_SOURCE_STATUS = "unknown"


def _default_registry_path():
    return config.FIXTURES / SOURCE_REGISTRY_FILENAME


def _load_registry_entries(registry_path=None):
    """Read the registry entries, or [] for every way that read can fail.

    A missing file, unreadable bytes, broken JSON and a payload of the wrong
    shape all mean the same thing to an outbound gate: nothing is proven. They
    are folded here so no caller has to remember to catch four exceptions.
    """
    path = Path(registry_path) if registry_path else _default_registry_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(payload, dict):
        return []
    entries = payload.get("entries")
    return entries if isinstance(entries, list) else []


def _model_processing_status(item):
    """The model_processing permission of one registry entry, or "unknown"."""
    if not isinstance(item, dict):
        return UNKNOWN_SOURCE_STATUS
    permissions = item.get("permissions")
    if not isinstance(permissions, dict):
        return UNKNOWN_SOURCE_STATUS
    status = permissions.get("model_processing")
    if isinstance(status, str) and status:
        return status
    return UNKNOWN_SOURCE_STATUS


def resolve_source_status(source_id, registry_path=None):
    """Resolve one source's model_processing permission from the registry.

    Returns a status string, never raises: a missing registry file, corrupt
    JSON, an absent entry and an absent permission field all answer "unknown",
    which the egress gate refuses. Handing the gate an exception would push each
    caller to wrap this in try/except, and that is how a fail-closed lookup
    quietly becomes fail-open.
    """
    if not isinstance(source_id, str) or not source_id:
        return UNKNOWN_SOURCE_STATUS
    for item in _load_registry_entries(registry_path):
        if isinstance(item, dict) and item.get("source_id") == source_id:
            return _model_processing_status(item)
    return UNKNOWN_SOURCE_STATUS


def resolve_source_status_for_path(pdf_path, registry_path=None):
    """Resolve by file name, for callers that only hold a document path.

    The registry stores repository-relative paths while an evaluation script
    holds an absolute one, so the match is on the basename. Two distinct
    documents sharing a file name would collide; the registry ships no such
    pair, and a path-qualified match is impossible when only a basename of the
    real location is available. An unmatched path answers "unknown".
    """
    if pdf_path is None:
        return UNKNOWN_SOURCE_STATUS
    try:
        name = Path(str(pdf_path)).name
    except (TypeError, ValueError):
        return UNKNOWN_SOURCE_STATUS
    if not name:
        return UNKNOWN_SOURCE_STATUS
    for item in _load_registry_entries(registry_path):
        if not isinstance(item, dict):
            continue
        entry_path = item.get("path")
        if not isinstance(entry_path, str) or not entry_path:
            continue
        try:
            if Path(entry_path).name != name:
                continue
        except (TypeError, ValueError):
            continue
        return _model_processing_status(item)
    return UNKNOWN_SOURCE_STATUS


def check_egress_allowed(channel, source_status=None):
    """Delegate to the one outbound gate shared with text and ChatBI.

    Imported lazily, like the observability helper, so this module still imports
    on its own.

    Public hardening: this used to answer ``(True, "runtime_unavailable")`` when
    the runtime package could not be imported, which made the one condition under
    which the safety module is missing also the one condition under which
    everything is allowed. An unreachable gate now refuses, and so does any
    unexpected error raised while loading it -- a gate that cannot be consulted
    is not a gate that passed.
    """
    try:
        from runtime.model_routing import check_egress_allowed as gate
    except Exception:  # ImportError, or any import-time failure: refuse.
        return False, "runtime_unavailable"
    try:
        return gate(channel, source_status)
    except Exception:  # the gate itself failed; never turn that into consent
        return False, "runtime_unavailable"


def _record_model_call(engine_name, outcome, tokens, cost):
    observability = _observability()
    if observability is None:
        return
    usage = None
    if outcome == "ok" and tokens.get("total"):
        usage = {"prompt_tokens": tokens.get("prompt", 0),
                 "completion_tokens": tokens.get("completion", 0),
                 "estimated_cost_usd": cost,
                 "pricing_status": "known"}
    observability.record_model_call(engine_name, outcome, usage)


# ---------------------------------------------------------------------------
# Vector baseline used for vector_fast pages and for the A/B comparison
# ---------------------------------------------------------------------------
POSITION_RE = re.compile(r"^(?:\d{3}|[A-Z]\d{3}(?:\.\d+)?)$")
PART_NUMBER_RE = re.compile(r"^[A-Z]?\d+-\d{4}$")


def vector_rows(page):
    """Rows the vector chain can already read, grouped by text baseline.

    This is deliberately the plain text-layer view -- spans grouped by their
    baseline and inspected for a row token -- so the A/B comparison measures
    the text layer itself rather than a hand-tuned parser. A page without a
    text layer yields [], which is exactly the failure the fallback exists for.
    """
    spans = []
    data = page.get_text("dict") or {}
    for block in data.get("blocks") or ():
        for line in block.get("lines") or ():
            for span in line.get("spans") or ():
                text = (span.get("text") or "").strip()
                if text:
                    spans.append((round(span["bbox"][3], 1), span["bbox"][0], text))

    spans.sort()
    rows = []
    for baseline, x0, text in spans:
        for token in re.split(r"\s{2,}|\t", text):
            token = token.strip()
            if PART_NUMBER_RE.match(token) or POSITION_RE.match(token):
                rows.append({"text": text, "baseline": baseline,
                             "x0": round(x0, 1), "token": token})
                break
    return rows


def vector_bom_rows(page):
    """BOM rows the vector chain can actually serve: one position AND one part number.

    vector_rows() is a looser probe -- it accepts any single row-shaped token -- and
    on the measured pages that produced two false positives a reviewer would call
    wrong: the cover page's document number 630451-0200 and a page-header number 166
    both counted as extracted rows. A BOM line is a POSITION and a PART NUMBER on the
    same baseline, which is the same column structure bom_page.py parses. This is the
    stricter definition the A/B comparison must use, because a row that is not a part
    of a BOM cannot be evidence that the vector chain worked.
    """
    buckets = {}
    for block in (page.get_text("dict") or {}).get("blocks") or ():
        for line in block.get("lines") or ():
            baseline = round(line["bbox"][3], 0)
            bucket = buckets.setdefault(baseline, [])
            for span in line.get("spans") or ():
                text = (span.get("text") or "").strip()
                if text:
                    bucket.append((span["bbox"][0], text))
    rows = []
    for baseline in sorted(buckets):
        tokens = [text for _, text in sorted(buckets[baseline])]
        positions = [token for token in tokens if POSITION_RE.match(token)]
        part_numbers = [token for token in tokens if PART_NUMBER_RE.match(token)]
        if positions and part_numbers:
            rows.append({"baseline": baseline, "position": positions[0],
                         "part_number": part_numbers[0]})
    return rows


def vector_text_chars(page):
    """Non-space characters the vector chain actually recovered."""
    return len("".join((page.get_text("text") or "").split()))


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def analyze_page(page, page_number, policy=None, chain=None, source_status="pending"):
    """Analyze ONE page: measure, route, then run the cheapest valid path.

    A ``vector_fast`` page keeps the untouched PyMuPDF path: no render, no
    network, zero cost. A ``vision_fallback`` page is rendered at the policy
    dpi and handed to the first available engine; unavailable engines are
    recorded with their reason instead of being skipped silently.

    ``source_status`` defaults to the strictest value: a page handed to a model
    is document content, and a caller that did not say what the registry allows
    must not be read as having approved it. ``analyze_document`` resolves the
    real permission for its PDF; a direct page caller states it explicitly.
    """
    policy = policy or policy_from_env()
    chain = chain if chain is not None else default_engine_chain(policy)

    # Resolve to a PAGE once, here. A fitz document is a legal input, but every
    # step below (routing, rendering, the vector baseline) needs a page object;
    # resolving once keeps the document form from breaking halfway through.
    page = _as_page(page, page_number)
    mode = inspect_page_mode(page, policy=policy)
    result = {
        "page": page_number,
        "route_mode": mode["route_mode"],
        "page_kind": mode["page_kind"],
        "route_reason": mode["route_reason"],
        "engine": "pymupdf_vector",
        "outcome": "ok",
        "degraded": False,
        "extracted_rows": [],
        "extracted_text": "",
        "confidence": 1.0,
        "latency_ms": 0.0,
        "tokens": {"prompt": 0, "completion": 0, "total": 0},
        "cost_usd": 0.0,
        "fallback_reason": None,
        "metrics": mode,
        "engine_attempts": [],
        "extraction_mode": "bom",
    }

    if mode["route_mode"] == "vector_fast":
        # The vector chain owns this page; the caller runs PyMuPDF as before.
        # The row count uses the same strict BOM-line definition the visual arm
        # is judged by, so the A/B comparison counts the same thing on both
        # sides of the ledger.
        result["extracted_text"] = page.get_text("text") or ""
        result["extracted_rows"] = vector_bom_rows(page)
        return result

    started = time.perf_counter()
    # A ruled grid the text layer cannot serve is asked as a table. The trigger
    # is page geometry, so this stays a property of the document, not of a path.
    table_mode = looks_like_table_grid(mode, policy)
    result["extraction_mode"] = "table" if table_mode else "bom"
    crop_rect = table_crop_rect(page, mode, policy) if table_mode else None
    result["crop"] = ([round(v, 1) for v in (crop_rect.x0, crop_rect.y0,
                                             crop_rect.x1, crop_rect.y1)]
                      if crop_rect is not None else None)
    image_png = render_page_png(page, policy.render_dpi, clip=crop_rect)
    for engine in chain:
        reason = engine.unavailable_reason()
        if reason:
            result["engine_attempts"].append(
                {"engine": engine.name, "outcome": "unavailable", "reason": reason})
            continue
        try:
            attempt = engine.analyze(image_png, page_number, policy,
                                     table_mode=table_mode, crop_rect=crop_rect,
                                     source_status=source_status)
        except TypeError:
            # Third-party adapters written against the original signatures
            # still get a call -- but the source status must not be dropped on
            # the floor while doing it. A legacy adapter cannot consult the
            # gate, so the gate is applied HERE, before the image reaches it:
            # an unapproved status refuses with zero bytes sent, and an approved
            # one may use the narrowest signature the adapter accepts.
            if source_status not in ("approved", "authorized"):
                attempt = EngineResult(
                    engine.name, "source_not_approved",
                    fallback_reason="egress_refused: source_not_approved")
            else:
                try:
                    attempt = engine.analyze(image_png, page_number, policy,
                                             table_mode=table_mode, crop_rect=crop_rect)
                except TypeError:
                    attempt = engine.analyze(image_png, page_number, policy)
        _record_model_call(attempt.engine, attempt.outcome, attempt.tokens,
                           attempt.cost_usd)
        result["engine_attempts"].append(
            {"engine": attempt.engine, "outcome": attempt.outcome,
             "reason": attempt.fallback_reason})
        result["engine"] = attempt.engine
        result["outcome"] = attempt.outcome
        result["extracted_rows"] = attempt.rows
        result["extracted_text"] = attempt.text
        result["confidence"] = attempt.confidence
        result["tokens"] = attempt.tokens
        result["cost_usd"] = attempt.cost_usd
        if attempt.outcome == "ok":
            result["degraded"] = False
            break
        result["degraded"] = True
        result["fallback_reason"] = attempt.fallback_reason

    if result["engine"] == "pymupdf_vector":
        # No engine ever looked at this page. Leaving outcome at its "ok"
        # default would tell a caller "read fine, found nothing" when the truth
        # is "nothing was read" -- the exact confusion this module exists to
        # prevent. Empty rows plus outcome "ok" is a result; here there is none.
        result["engine"] = "none"
        result["outcome"] = "unavailable"
        result["degraded"] = True
        result["fallback_reason"] = result["fallback_reason"] or "no_engine_available"
    result["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def analyze_document(pdf_path, pages, policy=None, chain=None, source_status=None):
    """Analyze 1-based pages of one PDF, returning per-page records.

    ``source_status`` is resolved, not assumed. An explicit argument wins; a
    caller that passes nothing gets the registry's own model_processing value
    for this document, and an unresolvable document gets "unknown", which the
    egress gate refuses. The old default of "approved" made every document
    read look authorised whether or not anyone had said so.
    """
    import fitz

    policy = policy or policy_from_env()
    chain = chain if chain is not None else default_engine_chain(policy)
    if source_status is None:
        source_status = resolve_source_status_for_path(pdf_path)
    results = []
    document = fitz.open(str(pdf_path))
    try:
        for page_number in pages:
            page = document.load_page(page_number - 1)
            payload = analyze_page(page, page_number, policy=policy, chain=chain,
                                   source_status=source_status)
            payload["pdf_path"] = str(pdf_path)
            results.append(payload)
    finally:
        document.close()
    return results

