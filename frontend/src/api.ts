import { useCallback, useEffect, useState } from "react";

export type Scope = { version: string; configuration: string; principal: string; asset_id?: string };
type Query = Record<string, string | number | undefined>;
export type Identity = { known: boolean; permissions: string[] };
// The evidence locator shared by a BOM row and a request line. These fields are
// what a citation is *made of*: they say which document, which sheet and which
// occurrence a claim points at. Both shapes must therefore carry them, and both
// consumers (drawingUrl, isCitable) rely on them being present.
export type EvidenceRef = {
  document_id: string; document_version_id: string; assembly_number: string;
  bom_position: string; occurrence_id: string; evidence_id: string;
  pdf_page: number; part_number: string; pdf_sha256?: string; version_sha?: string;
};
// A BOM row is a *search result*: the graph resolved it, so on top of the locator
// it carries the drawing's own quantity and its optional description.
export type BomRow = EvidenceRef & {
  quantity: number | null; description?: string;
};
// Row is the historical name for a BOM search row; kept as an alias so the
// existing call sites (drawingUrl, isCitable, assets.tsx, assistant.tsx) keep
// reading as they did.
export type Row = BomRow;
export type Choice = Pick<Row, "assembly_number" | "bom_position">;
export type Search = {
  status: string; candidates: Row[]; position_options?: Choice[];
  clarification?: { ask?: string; message?: string }; verdict_reason?: string;
  tool_calls?: { tool: string; ok: boolean }[];
};
type Point = [number, number];
type Box = [number, number, number, number];
export type Hotspot = { bbox: Box; leader?: Point[]; page_rect?: Box };
export type Drawing = {
  assembly_number: string; found: boolean; verification: string; reason?: string; drawing_pdf_page?: number;
  occurrence_pdf_page?: number; bom_pdf_page?: number; drawing_reference?: string;
  drawing_reference_source?: "bom_page_metadata" | "bom_page_header_recovery" | "absent";
  pdf_sha256?: string; expected_pdf_sha256?: string; hotspots?: Hotspot[]; candidates: number[];
  disambiguation?: { kind: "duplicate_sheets" | "different_sheets" };
};
export type AssemblyLink = {
  assembly_number: string; parent_id: string; node_id: string; position: string;
  pdf_page: number; evidence_id: string; document_version_id: string; document_id: string;
  source: "bom_row_exact_part_number";
};
export type Sheet = {
  page: number; png_base64: string; width: number; height: number; page_rect: Box;
  sha_matches: boolean; pdf_sha256: string; rotation: number;
};
export type Preview = {
  status: string; reason?: string; page_rect?: Box; bbox?: Box; leader?: { path: Point[]; landing: Point };
  drawing_pdf_page?: number; pdf_sha256?: string; occurrence_id?: string; evidence_id?: string;
};
export type Catalogue = {
  document_version_id: string; configurations: string[];
  assemblies: { assembly_number: string; rows: number }[];
};
export type RequestRecord = { request_id: string; status: string };
// A request line is NOT a BOM row. The backend persists part_request_line and
// returns it column-for-column (request.py read_back), so it carries its own
// pair of quantities -- bom_quantity (what the drawing says) and request_quantity
// (what this request asks for) -- and it has no "quantity" column at all.
// Reusing BomRow here asserted a field the API never sends, and left the two real
// quantities with no declared contract. The locator comes from EvidenceRef.
export type RequestLine = EvidenceRef & {
  line_id: string; request_id?: string; line_no?: number;
  bom_quantity: number | null; request_quantity: number | null;
  unit?: string | null;
  // asset_id is NULL whenever the request is not bound to an equipment asset;
  // it is declared nullable because the draft state really does return null.
  asset_id?: string | null;
};
export type RequestDetail = {
  // The terminal metadata is present-or-null by contract (request.read_back
  // projects the columns directly), so a draft returns JSON null for all four.
  // supersedes_request_id links a re-submission back to the request it replaces.
  request: RequestRecord & { requested_by: string; updated_at: string;
    decision_reason?: string | null; decided_by?: string | null;
    decided_at?: string | null; supersedes_request_id?: string | null };
  lines: RequestLine[];
  // Both are absent-or-null by contract: the API sets them to None explicitly
  // (adapters.py product_request), so a draft returns JSON null, not a missing key.
  approval: { approval_id: string; decision: string; approved_by: string; approved_at: string } | null;
  delivery: { work_order_id: string; part_number: string; quantity: number | null; created_at: string;
    receipt_id: string; received_at: string; synthetic: boolean } | null;
};
export type Draft = {
  // readback comes from request.read_back, NOT product_request: it returns
  // {found, request, lines, audit} and has no approval/delivery keys at all.
  // Typing it as RequestDetail would re-introduce the very drift ARC-05 is about.
  status: string; case_id?: string; request?: RequestRecord;
  readback?: Omit<RequestDetail, "approval" | "delivery">;
  reasons?: ({ code: string; message?: string } | string)[];
};
export type Overview = {
  pending_count: number; tasks: (RequestRecord & { updated_at: string })[];
  documents: { document_id: string; document_version_id: string; issue: string }[];
};

export class ApiError extends Error {
  constructor(message: string, readonly code: string, readonly status: number) { super(message); }
}
export async function api<T>(
  path: string, query: Query, signal?: AbortSignal, post?: object, acceptBusinessRefusal = false,
): Promise<T> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value !== undefined && value !== "") params.set(key, String(value));
  }
  const init: RequestInit = {
    signal, ...(post instanceof FormData ? { method: "POST", body: post }
      : post ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(post) } : {}),
  };
  let response: Response;
  try {
    response = await fetch("/api/" + path + "?" + params, init);
  } catch (failure) {
    if (signal?.aborted || (failure instanceof Error && failure.name === "AbortError")) throw failure;
    throw new ApiError(post ? "连接中断，请核对本次操作结果" : "服务连接失败，请检查后端连接", "network_error", 0);
  }

  const invalidResponse = () => new ApiError(
    `服务返回异常响应（HTTP ${response.status}），请检查后端服务`, "invalid_response", response.status,
  );
  let payload: unknown;
  try {
    payload = await response.json();
  } catch (failure) {
    if (signal?.aborted || (failure instanceof Error && failure.name === "AbortError")) throw failure;
    throw invalidResponse();
  }
  if (payload === null || typeof payload !== "object" || Array.isArray(payload)) throw invalidResponse();
  const body = payload as Record<string, unknown>;
  if (typeof body.ok !== "boolean") throw invalidResponse();
  const businessRefusal = acceptBusinessRefusal && body.ok === false && Boolean(body.result);
  if (!response.ok || (body.ok === false && !businessRefusal)) {
    throw new ApiError(
      typeof body.error === "string" && body.error ? body.error : "服务未能完成请求",
      typeof body.code === "string" && body.code ? body.code : "api_error", response.status,
    );
  }
  return ("result" in body ? body.result : body) as T;
}
export function useResource<T>(path: string | null, query: Query, keepDataOnRefresh = false) {
  const key = path ? JSON.stringify([path, query]) : "";
  const [state, setState] = useState<{ key: string; attempt: number; pending: boolean; data?: T; error?: Error }>(
    { key: "", attempt: -1, pending: false },
  );
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt(value => value + 1), []);
  useEffect(() => {
    if (!key) {
      setState({ key: "", attempt, pending: false });
      return;
    }
    const [target, params] = JSON.parse(key) as [string, Query];
    const controller = new AbortController();
    setState(previous => ({ key, attempt, pending: true,
      data: keepDataOnRefresh && previous.key === key ? previous.data : undefined }));
    api<T>(target, params, controller.signal).then(
      data => { if (!controller.signal.aborted) setState({ key, attempt, pending: false, data }); },
      error => { if (!controller.signal.aborted) setState({ key, attempt, pending: false, error }); },
    );
    return () => controller.abort();
  }, [key, attempt, keepDataOnRefresh]);

  const current = key && state.key === key ? state : undefined;
  const pending = Boolean(key && (!current || current.attempt !== attempt || current.pending));
  const data = current && (!pending || keepDataOnRefresh) ? current.data : undefined;
  return {
    data,
    error: pending ? undefined : current?.error,
    loading: pending && data === undefined,
    refreshing: pending && data !== undefined,
    retry,
  };
}
export function drawingUrl(row: Row, scope: Scope, session?: string, sheet = "drawing") {
  const q = new URLSearchParams({
    version: scope.version, configuration: scope.configuration,
    occurrence: row.occurrence_id, sheet,
  });
  if (session) q.set("sessionId", session);
  if (scope.asset_id) q.set("asset", scope.asset_id);
  return "/drawings/" + encodeURIComponent(row.assembly_number) + "?" + q;
}
export function isCitable(row: Row) {
  return Boolean(row.document_id && row.document_version_id && row.occurrence_id && row.evidence_id
    && row.pdf_page > 0 && row.pdf_sha256 && row.version_sha === row.pdf_sha256);
}

// A valid citation must also belong to the selected row.
export function citesRow(citation: Row, row: Row) {
  return isCitable(citation) && (["occurrence_id", "evidence_id", "document_id",
    "document_version_id", "part_number", "bom_position", "pdf_page"] as const)
    .every(key => citation[key] === row[key]);
}
