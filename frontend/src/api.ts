import { useCallback, useEffect, useState } from "react";

export type Scope = { version: string; configuration: string; principal: string; asset_id?: string };
type Query = Record<string, string | number | undefined>;
export type Identity = { known: boolean; permissions: string[] };
export type Row = {
  document_id: string; document_version_id: string; assembly_number: string; bom_position: string;
  occurrence_id: string; evidence_id: string; pdf_page: number; part_number: string;
  quantity: number | null; description?: string; pdf_sha256?: string; version_sha?: string;
};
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
export type RequestDetail = {
  request: RequestRecord & { requested_by: string; updated_at: string };
  lines: (Row & { line_id: string; bom_quantity: number; request_quantity: number; unit?: string; asset_id?: string })[];
  approval?: { approval_id: string; decision: string; approved_by: string; approved_at: string };
  delivery?: { work_order_id: string; part_number: string; quantity: number; created_at: string;
    receipt_id: string; received_at: string; synthetic: boolean };
};
export type Draft = {
  status: string; case_id?: string; request?: RequestRecord; readback?: RequestDetail;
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
  const response = await fetch("/api/" + path + "?" + params, {
    signal, ...(post instanceof FormData ? { method: "POST", body: post }
      : post ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(post) } : {}),
  });
  const body = await response.json();
  if (!response.ok || (body.ok !== true && !(acceptBusinessRefusal && body.ok === false && body.result))) {
    throw new ApiError(body.error || "服务未能完成请求", body.code || "api_error", response.status);
  }
  return ("result" in body ? body.result : body) as T;
}
export function useResource<T>(path: string | null, query: Query) {
  const key = path ? JSON.stringify([path, query]) : "";
  const [state, setState] = useState<{ key: string; data?: T; error?: Error }>({ key: "" });
  const [attempt, setAttempt] = useState(0);
  const retry = useCallback(() => setAttempt(value => value + 1), []);
  useEffect(() => {
    if (!key) return;
    const [target, params] = JSON.parse(key) as [string, Query];
    const controller = new AbortController();
    setState({ key });
    api<T>(target, params, controller.signal).then(
      data => { if (!controller.signal.aborted) setState({ key, data }); },
      error => { if (!controller.signal.aborted) setState({ key, error }); },
    );
    return () => controller.abort();
  }, [key, attempt]);
  return {
    ...(state.key === key && key ? state : {}),
    loading: Boolean(key && (state.key !== key || (!state.data && !state.error))),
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
